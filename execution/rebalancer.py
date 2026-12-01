"""Core Alpaca rebalance execution, fill/dividend reconciliation, and state snapshots."""
from __future__ import annotations

import math
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Mapping, Sequence

from broker.alpaca_client import (
    AlpacaApiError,
    AlpacaAsset,
    AlpacaClient,
    AlpacaOrder,
    AlpacaQuote,
)
from core.alerts import send_alert
from core.contracts import Candle
from execution.reporting import NY, emit, format_blotter
from risk.alpaca_state import AlpacaStateStore, rebalance_period_key
from strategies.macro_risk_parity import (
    MacroRiskParityConfig,
    PlannedOrder,
    RebalancePlan,
    build_rebalance_plan,
    compute_target_allocation,
)

TERMINAL_ORDER_STATUSES = frozenset({"filled", "canceled", "expired", "rejected", "suspended"})
MAX_SPREAD_RETRIES = 3

__all__ = [
    "TERMINAL_ORDER_STATUSES",
    "MAX_SPREAD_RETRIES",
    "last_completed_trading_day",
    "reconcile_pending_orders",
    "reconcile_sleeve_dividends",
    "execute_rebalance_cycle",
    "run_snapshot",
    "run_repair_state",
]


def last_completed_trading_day(now_utc: datetime) -> date:
    """Return the latest strictly completed US market trading date before today's session.

    If called before 16:05 NY on a weekday, uses the prior calendar day (D-1) so today's
    incomplete intraday daily bar is NEVER used as a signal close (zero look-ahead).
    """
    lt = now_utc.astimezone(NY)
    if lt.weekday() < 5 and (lt.hour, lt.minute) < (16, 5):
        return lt.date() - timedelta(days=1)
    return lt.date()


def _resolve_reference_prices(
    symbols: tuple[str, ...],
    quotes: Mapping[str, AlpacaQuote],
    latest_trades: Mapping[str, float],
    bars_by_sym: Mapping[str, Sequence[Candle]],
) -> dict[str, float]:
    prices: dict[str, float] = {}
    for sym in symbols:
        if sym in quotes and quotes[sym].mid > 0:
            prices[sym] = quotes[sym].mid
        elif sym in latest_trades and latest_trades[sym] > 0:
            prices[sym] = latest_trades[sym]
        elif sym in bars_by_sym and bars_by_sym[sym]:
            prices[sym] = bars_by_sym[sym][-1].close
    return prices


def _wait_for_order_terminal(
    client: AlpacaClient,
    order: AlpacaOrder,
    *,
    timeout_s: float = 180.0,
    poll_s: float = 2.0,
) -> AlpacaOrder:
    cur = order
    deadline = time.monotonic() + timeout_s
    while cur.status not in TERMINAL_ORDER_STATUSES and time.monotonic() < deadline:
        time.sleep(min(poll_s, max(0.2, deadline - time.monotonic())))
        cur = client.get_order(cur.order_id)
    return cur


def _submit_or_fetch_idempotent(
    client: AlpacaClient,
    planned: PlannedOrder,
) -> AlpacaOrder:
    existing = client.get_order_by_client_id(planned.client_order_id)
    if existing is not None:
        return existing
    return client.submit_market_order(
        symbol=planned.symbol,
        side=planned.side,
        client_order_id=planned.client_order_id,
        notional_usd=planned.notional_usd,
        qty=planned.qty,
        time_in_force="day",
    )


def _execute_and_persist_order(
    client: AlpacaClient,
    store: AlpacaStateStore,
    *,
    run_id: int,
    planned: PlannedOrder,
    quote_mid: float | None,
    capital_cap_usd: float | None,
    timeout_s: float = 180.0,
) -> tuple[AlpacaOrder, float | None, float | None]:
    """Submit/fetch an idempotent order, persist identity BEFORE polling, then atomically commit terminal + sleeve."""
    ack = _submit_or_fetch_idempotent(client, planned)
    # Persist as non-terminal 'submitted' before polling/ledger posting so even an instant-fill
    # ack stays discoverable by unreconciled_orders() if a crash occurs before atomic finalization.
    row_id = store.record_order_submitted(
        run_id=run_id,
        client_order_id=planned.client_order_id,
        broker_order_id=ack.order_id,
        symbol=planned.symbol,
        side=planned.side,
        requested_usd=planned.notional_usd,
        requested_qty=planned.qty,
        status="submitted",
        filled_qty=0.0,
        filled_avg_price=None,
        quote_mid=quote_mid,
    )
    res = _wait_for_order_terminal(client, ack, timeout_s=timeout_s)
    is_terminal = res.status in TERMINAL_ORDER_STATUSES
    slip, new_cash = store.commit_terminal_order_fill(
        row_id=row_id,
        client_order_id=planned.client_order_id,
        side=planned.side,
        status=res.status,
        filled_qty=res.filled_qty,
        filled_avg_price=res.filled_avg_price,
        quote_mid=quote_mid,
        post_to_sleeve=is_terminal and capital_cap_usd is not None,
    )
    return res, slip, new_cash


def reconcile_pending_orders(
    client: AlpacaClient,
    store: AlpacaStateStore,
    capital_cap_usd: float | None,
    *,
    symbols: Iterable[str] | None = None,
) -> int:
    """Reconcile any previously timed-out non-terminal orders with Alpaca BEFORE computing equity.

    Prevents virtual sleeve cash + filled positions from ever being double-counted if an order
    timed out during polling and filled asynchronously between daemon ticks.
    """
    pending = store.unreconciled_orders(
        include_sleeve=(capital_cap_usd is not None),
        symbols=symbols,
    )
    reconciled = 0
    for row in pending:
        cid = str(row["client_order_id"])
        order = client.get_order_by_client_id(cid)
        if order is None or order.status not in TERMINAL_ORDER_STATUSES:
            continue
        slip, _ = store.commit_terminal_order_fill(
            row_id=int(row["id"]),
            client_order_id=cid,
            side=order.side,
            status=order.status,
            filled_qty=order.filled_qty,
            filled_avg_price=order.filled_avg_price,
            quote_mid=row["quote_mid"],
            post_to_sleeve=capital_cap_usd is not None,
        )
        slip_s = f"{slip:+.2f} bps" if slip is not None else "n/a"
        emit(
            f"  RECONCILED {order.side.upper():<4} {order.symbol:<4} cid={cid} "
            f"status={order.status} filled={order.filled_qty:.6g} "
            f"@ {order.filled_avg_price or 0.0:.4f} (slip={slip_s})"
        )
        reconciled += 1
    return reconciled


def reconcile_sleeve_dividends(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    capital_cap_usd: float | None,
) -> float:
    """Credit Alpaca cash ETF dividends (``DIV``) idempotently to the virtual sleeve cash ledger."""
    if capital_cap_usd is None:
        return 0.0
    start_date = store.sleeve_start_date()
    if start_date is None:
        return 0.0

    managed = set(cfg.all_symbols)
    credited = 0.0
    for div in client.list_dividend_activities(after_date=start_date):
        if div.symbol not in managed or div.pay_date < start_date or div.net_amount <= 0:
            continue
        new_cash = store.apply_sleeve_dividend(
            activity_id=div.activity_id,
            symbol=div.symbol,
            pay_date=div.pay_date,
            net_amount_usd=div.net_amount,
        )
        if new_cash is not None:
            credited += div.net_amount
            emit(
                f"  DIVIDEND   {div.symbol:<4} id={div.activity_id} date={div.pay_date.isoformat()} "
                f"+${div.net_amount:.2f} -> sleeve_cash=${new_cash:,.2f}"
            )
    return credited


def execute_rebalance_cycle(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    *,
    dry_run: bool = True,
    force: bool = False,
    capital_cap_usd: float | None = None,
    feed: str = "iex",
    fill_timeout_s: float = 180.0,
    now_utc: datetime | None = None,
) -> tuple[int, RebalancePlan | None]:
    """Run one complete causal rebalance cycle (dry-run or live paper execution).

    Returns ``(exit_code, plan)``. Exit codes:
      0 = success (or already completed this period without --force)
      3 = broker/account/asset/open-order safety block
      4 = US market closed during --execute
      5 = partial order failure
      6 = deferred by live spread guard
    """
    now = now_utc or datetime.now(timezone.utc)
    rebal_date = now.astimezone(NY).date()
    as_of = last_completed_trading_day(now)
    period_key = rebalance_period_key(rebal_date, cfg.rebalance_cadence)

    account = client.get_account()
    if account.status.upper() != "ACTIVE" or account.trading_blocked or account.account_blocked:
        print(
            f"ERROR: Alpaca account not tradable (status={account.status}, "
            f"trading_blocked={account.trading_blocked}, account_blocked={account.account_blocked}).",
            file=sys.stderr,
        )
        return 3, None

    clock = client.get_clock()
    if not dry_run and not clock.is_open:
        print(
            f"ERROR: US equity market is CLOSED (next_open={clock.next_open.astimezone(NY):%Y-%m-%d %H:%M %Z}). "
            "Refusing --execute outside regular market hours (use --dry-run or --wait-for-open).",
            file=sys.stderr,
        )
        return 4, None

    if not dry_run and not force and store.has_completed_period(period_key, cfg.preset):
        print(f"SKIP: Rebalance period {period_key} ({cfg.preset}) already completed. Pass --force to override.")
        return 0, None

    assets: dict[str, AlpacaAsset] = {sym: client.get_asset(sym) for sym in cfg.all_symbols}
    untradable = [s for s, a in assets.items() if not a.tradable]
    if untradable:
        print(f"ERROR: Broker reports untradable ETFs: {untradable}", file=sys.stderr)
        return 3, None

    if not dry_run and capital_cap_usd is None and store.get_kv("sleeve_cash_usd") is not None:
        print(
            "ERROR: State file is initialized for a capped virtual sleeve (--capital-cap-usd), "
            "refusing uncapped live execution against it. Pass --capital-cap-usd or use a separate --state file.",
            file=sys.stderr,
        )
        return 3, None

    open_orders = [o for o in client.list_open_orders() if o.symbol in cfg.all_symbols]
    if not dry_run and open_orders:
        print(
            f"ERROR: {len(open_orders)} open order(s) already pending on managed symbols "
            f"({[o.symbol for o in open_orders]}); refusing to stack orders.",
            file=sys.stderr,
        )
        return 3, None

    if not dry_run:
        reconcile_pending_orders(client, store, capital_cap_usd, symbols=cfg.all_symbols)
        reconcile_sleeve_dividends(client, store, cfg, capital_cap_usd)
        still_pending = store.unreconciled_orders(
            include_sleeve=(capital_cap_usd is not None),
            symbols=cfg.all_symbols,
        )
        if still_pending:
            print(
                f"ERROR: {len(still_pending)} managed order(s) still unresolved in state store; "
                "deferring valuation until broker confirms terminal status.",
                file=sys.stderr,
            )
            return 3, None

    # Fetch positions & account AFTER open-order guard and fill/dividend reconciliation so
    # sleeve_cash_usd and broker positions are guaranteed to come from a consistent state.
    positions = client.list_positions()
    managed_pos_val = sum(
        p.market_value for s, p in positions.items() if s in cfg.all_symbols
    )
    tracked_equity, sleeve_cash = store.compute_tracked_equity(
        account_equity=account.equity,
        managed_pos_val=managed_pos_val,
        capital_cap_usd=capital_cap_usd,
        persist=not dry_run,
    )
    budget_usd = tracked_equity

    _, ks_decision, ks_dd = store.build_kill_switch(
        tracked_equity,
        advance_period=not dry_run,
        persist=not dry_run,
        period_key=period_key,
    )
    if dry_run:
        peak_usd = max(tracked_equity, store.peak_equity_usd() or tracked_equity)
    else:
        peak_usd = store.record_snapshot(
            ny_date=rebal_date,
            equity_usd=tracked_equity,
            cash_usd=sleeve_cash if sleeve_cash is not None else account.cash,
            drawdown_pct=ks_dd,
            decision=ks_decision,
            positions={s: round(p.market_value, 2) for s, p in positions.items() if s in cfg.all_symbols},
        )

    start_iso = f"{(as_of - timedelta(days=260)).isoformat()}T00:00:00Z"
    end_iso = f"{as_of.isoformat()}T23:59:59Z"
    bars_by_sym = client.get_daily_bars(
        list(cfg.all_symbols), start_iso=start_iso, end_iso=end_iso, feed=feed, adjustment="all"
    )
    quotes = client.get_latest_quotes(list(cfg.all_symbols), feed=feed)
    latest_trades = client.get_latest_trades(list(cfg.all_symbols), feed=feed)
    prices = _resolve_reference_prices(cfg.all_symbols, quotes, latest_trades, bars_by_sym)

    investable_usd = budget_usd * (1.0 - cfg.buy_cash_buffer_fraction)
    current_weights = {
        s: (positions[s].market_value / investable_usd)
        for s in cfg.all_symbols
        if s in positions and investable_usd > 0
    }
    allocation = compute_target_allocation(
        bars_by_sym,
        as_of,
        cfg,
        current_weights=current_weights,
        kill_decision=ks_decision,
    )
    active_quotes_for_plan = quotes if (clock.is_open or not dry_run) else None
    order_tag = store.next_order_tag(period_key, cfg.preset)
    plan = build_rebalance_plan(
        rebal_date=rebal_date,
        budget_usd=budget_usd,
        allocation=allocation,
        positions=positions,
        prices=prices,
        cfg=cfg,
        quotes=active_quotes_for_plan,
        assets=assets,
        order_tag=order_tag,
    )

    mode_label = "DRY RUN (NO ORDERS)" if dry_run else ("LIVE" if not client.is_paper else "PAPER EXECUTE")
    emit(
        format_blotter(
            mode_label=mode_label,
            account=account,
            peak_equity_usd=peak_usd,
            drawdown_pct=ks_dd,
            kill_state=ks_decision.state.value,
            plan=plan,
            quotes=quotes,
        )
    )

    run_id = store.start_rebalance_run(
        period_key=period_key,
        rebal_date=rebal_date,
        as_of_date=as_of,
        preset=cfg.preset,
        dry_run=dry_run,
        equity_usd=tracked_equity,
        peak_equity_usd=peak_usd,
        drawdown_pct=ks_dd,
        decision=ks_decision,
        target_weights=allocation.weights,
    )

    if dry_run:
        return 0, plan

    spread_deferred = [s for s in plan.skipped if "live spread" in s and "(deferred)" in s]

    if not plan.all_orders:
        if spread_deferred and store.spread_retry_count(period_key, cfg.preset) < MAX_SPREAD_RETRIES:
            store.finish_rebalance_run(run_id, "deferred_spread", "; ".join(spread_deferred))
            emit(f"Rebalance deferred (spread_guard): {'; '.join(spread_deferred)} - will retry in 15m.")
            return 6, plan
        final_st = "completed_partial_spread" if spread_deferred else "completed"
        final_note = "; ".join(spread_deferred) if spread_deferred else "no_orders_needed"
        store.finish_rebalance_run(run_id, final_st, final_note)
        emit(f"Rebalance complete ({final_st}): zero orders required.")
        return 0, plan

    # Phase 1: Execute ALL sells first and wait for fills
    failed_orders: list[str] = []
    fill_lines: list[str] = []
    for planned in plan.sells:
        q_mid = quotes[planned.symbol].mid if planned.symbol in quotes else planned.reference_price
        try:
            res, slip, updated_cash = _execute_and_persist_order(
                client,
                store,
                run_id=run_id,
                planned=planned,
                quote_mid=q_mid,
                capital_cap_usd=capital_cap_usd,
                timeout_s=fill_timeout_s,
            )
            if updated_cash is not None:
                sleeve_cash = updated_cash
            slip_s = f"{slip:+.2f} bps" if slip is not None else "n/a"
            line = (
                f"  SELL {planned.symbol:<4} status={res.status} filled={res.filled_qty:.6g} "
                f"@ {res.filled_avg_price or 0.0:.4f} (slip={slip_s})"
            )
            emit(line)
            fill_lines.append(line.strip())
            if res.status != "filled":
                failed_orders.append(f"SELL {planned.symbol}:{res.status}")
        except AlpacaApiError as exc:
            failed_orders.append(f"SELL {planned.symbol}:ERROR")
            emit(f"  ERROR submitting SELL {planned.symbol}: {exc}", error=True)

    # Refresh cash & positions before buys so 1x cash account never exceeds settled buying power
    acct_post_sell = client.get_account()
    if capital_cap_usd is not None and sleeve_cash is not None:
        available_buy_cash = min(acct_post_sell.cash, max(0.0, sleeve_cash))
    else:
        available_buy_cash = acct_post_sell.cash
    buy_cap = available_buy_cash * (1.0 - cfg.buy_cash_buffer_fraction)

    # Phase 2: Execute buys (scale down proportionally if buy sum exceeds live available cash)
    total_buy_req = sum(o.estimated_usd for o in plan.buys)
    buy_scale = min(1.0, buy_cap / total_buy_req) if total_buy_req > 0 else 1.0

    for planned in plan.buys:
        adj = planned
        if buy_scale < 0.9999:
            if planned.notional_usd is not None:
                scaled_usd = round(planned.notional_usd * buy_scale, 2)
                if scaled_usd < cfg.min_order_usd:
                    emit(f"  SKIP BUY {planned.symbol}: scaled notional ${scaled_usd:.2f} < min ${cfg.min_order_usd:.2f}")
                    continue
                adj = PlannedOrder(
                    symbol=planned.symbol,
                    side="buy",
                    client_order_id=planned.client_order_id,
                    notional_usd=scaled_usd,
                    qty=None,
                    estimated_usd=scaled_usd,
                    current_weight=planned.current_weight,
                    target_weight=planned.target_weight,
                    reference_price=planned.reference_price,
                    spread_bps=planned.spread_bps,
                    reason=f"{planned.reason}_cash_scaled",
                )
            elif planned.qty is not None:
                scaled_qty = float(math.floor(planned.qty * buy_scale))
                if scaled_qty < 1.0:
                    emit(f"  SKIP BUY {planned.symbol}: scaled whole shares {scaled_qty:.0f} < 1")
                    continue
                adj = PlannedOrder(
                    symbol=planned.symbol,
                    side="buy",
                    client_order_id=planned.client_order_id,
                    notional_usd=None,
                    qty=scaled_qty,
                    estimated_usd=round(scaled_qty * planned.reference_price, 2),
                    current_weight=planned.current_weight,
                    target_weight=planned.target_weight,
                    reference_price=planned.reference_price,
                    spread_bps=planned.spread_bps,
                    reason=f"{planned.reason}_cash_scaled",
                )
        q_mid = quotes[adj.symbol].mid if adj.symbol in quotes else adj.reference_price
        try:
            res, slip, updated_cash = _execute_and_persist_order(
                client,
                store,
                run_id=run_id,
                planned=adj,
                quote_mid=q_mid,
                capital_cap_usd=capital_cap_usd,
                timeout_s=fill_timeout_s,
            )
            if updated_cash is not None:
                sleeve_cash = updated_cash
            slip_s = f"{slip:+.2f} bps" if slip is not None else "n/a"
            line = (
                f"  BUY  {adj.symbol:<4} status={res.status} filled={res.filled_qty:.6g} "
                f"@ {res.filled_avg_price or 0.0:.4f} (slip={slip_s})"
            )
            emit(line)
            fill_lines.append(line.strip())
            if res.status != "filled":
                failed_orders.append(f"BUY {adj.symbol}:{res.status}")
        except AlpacaApiError as exc:
            failed_orders.append(f"BUY {adj.symbol}:ERROR")
            emit(f"  ERROR submitting BUY {adj.symbol}: {exc}", error=True)

    if failed_orders:
        status = "partial_failure"
        notes = "; ".join(failed_orders)
        rc = 5
    elif spread_deferred and store.spread_retry_count(period_key, cfg.preset) < MAX_SPREAD_RETRIES:
        status = "deferred_spread"
        notes = "; ".join(spread_deferred)
        rc = 6
    elif spread_deferred:
        status = "completed_partial_spread"
        notes = "; ".join(spread_deferred)
        rc = 0
    else:
        status = "completed"
        notes = ""
        rc = 0

    store.finish_rebalance_run(run_id, status, notes)
    emit(f"Rebalance run #{run_id} finished: status={status}")

    env_tag = "PAPER" if client.is_paper else "LIVE"
    wt_str = " ".join(f"{s}:{w*100:.0f}%" for s, w in sorted(allocation.weights.items()) if w > 0)
    alert_body = (
        f"Period: {period_key} ({cfg.preset.upper()}) | Status: {status}\n"
        f"Equity: ${tracked_equity:,.2f} (Peak: ${peak_usd:,.2f}, DD: {ks_dd:.2%}, KS: {ks_decision.state.value})\n"
        f"Targets: {wt_str}\n"
        + ("\n".join(fill_lines) if fill_lines else "No fills.")
    )
    if notes:
        alert_body += f"\nNotes: {notes}"
    send_alert(
        f"[{env_tag}] Macro-RP Rebalance {status.upper()}",
        alert_body,
        level="error" if failed_orders else ("warning" if spread_deferred else "info"),
    )
    return rc, plan


def run_snapshot(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    capital_cap_usd: float | None,
) -> int:
    if capital_cap_usd is None and store.get_kv("sleeve_cash_usd") is not None:
        emit(
            "ERROR: State file is initialized for a capped virtual sleeve (--capital-cap-usd); "
            "refusing uncapped snapshot against it.",
            error=True,
        )
        return 3
    reconcile_pending_orders(client, store, capital_cap_usd, symbols=cfg.all_symbols)
    reconcile_sleeve_dividends(client, store, cfg, capital_cap_usd)
    open_orders = [o for o in client.list_open_orders() if o.symbol in cfg.all_symbols]
    still_pending = store.unreconciled_orders(
        include_sleeve=(capital_cap_usd is not None),
        symbols=cfg.all_symbols,
    )
    if open_orders or still_pending:
        emit(
            f"Snapshot deferred: {len(open_orders)} open broker order(s), "
            f"{len(still_pending)} unresolved state order(s) on managed symbols.",
            error=True,
        )
        return 3
    account = client.get_account()
    positions = client.list_positions()
    managed_val = sum(p.market_value for s, p in positions.items() if s in cfg.all_symbols)
    tracked_eq, sleeve_cash = store.compute_tracked_equity(
        account_equity=account.equity,
        managed_pos_val=managed_val,
        capital_cap_usd=capital_cap_usd,
        persist=True,
    )
    _, kd, ks_dd = store.build_kill_switch(tracked_eq, advance_period=False, persist=True)
    ny_today = datetime.now(NY).date()
    pk = store.record_snapshot(
        ny_date=ny_today,
        equity_usd=tracked_eq,
        cash_usd=sleeve_cash if sleeve_cash is not None else account.cash,
        drawdown_pct=ks_dd,
        decision=kd,
        positions={s: round(p.market_value, 2) for s, p in positions.items() if s in cfg.all_symbols},
    )
    emit(f"Snapshot saved ({ny_today}): eq=${tracked_eq:,.2f} peak=${pk:,.2f} DD={ks_dd:.2%} state={kd.state.value}")
    return 0


def run_repair_state(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    capital_cap_usd: float | None,
) -> int:
    """Reconcile any pending orders & dividends, recompute sleeve cash, and repair inflated peak."""
    reconcile_pending_orders(client, store, capital_cap_usd, symbols=cfg.all_symbols)
    reconcile_sleeve_dividends(client, store, cfg, capital_cap_usd)
    account = client.get_account()
    positions = client.list_positions()
    managed_val = sum(p.market_value for s, p in positions.items() if s in cfg.all_symbols)

    if capital_cap_usd is not None:
        store.repair_state(current_equity_usd=account.equity, capital_cap_usd=capital_cap_usd)
    tracked_eq, sleeve_cash = store.compute_tracked_equity(
        account_equity=account.equity,
        managed_pos_val=managed_val,
        capital_cap_usd=capital_cap_usd,
        persist=True,
    )
    res = store.repair_state(current_equity_usd=tracked_eq, capital_cap_usd=capital_cap_usd)
    _, kd, ks_dd = store.build_kill_switch(tracked_eq)
    print(
        f"STATE REPAIRED | eq=${tracked_eq:,.2f}  sleeve_cash=${(sleeve_cash if sleeve_cash is not None else account.cash):,.2f}  "
        f"old_peak=${(res['old_peak'] or 0.0):,.2f} -> new_peak=${res['new_peak']:,.2f}  "
        f"DD={ks_dd:.2%}  KillSwitch={kd.state.value}"
    )
    return 0
