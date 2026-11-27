"""Production Alpaca Paper-Trading Runner for D-075 5-Macro Risk-Parity Trend (`M3` / `M1` / `M4`).

Strictly paper-only by default (`paper-api.alpaca.markets`). Designed for 24/7 unattended Linux
VPS execution (via systemd timer or `--daemon`) as well as Windows interactive/scheduled use.

Modes:
  --dry-run   (default) Read-only: fetches Alpaca account, positions, live quotes, and 180+
              trading days of total-return D1 bars; computes D-075 target weights + sell-first
              rebalance plan; prints full blotter. Submits ZERO orders.
  --execute   Submits real PAPER orders on Alpaca (sells first, waits for fills, refreshes cash,
              submits buys), enforces D-010 KillSwitch (10% soft / 15% hard), enforces weekly
              idempotency, and logs every fill + realized slippage to `state/alpaca_macro_rp.sqlite`.
  --snapshot  Records a read-only daily MTM equity snapshot & KillSwitch check (for daily 16:05 NY cron).
  --status    Prints current Alpaca positions, high-water mark, drawdown, recent runs, and slippage.
  --daemon    Long-running 24/7 loop: daily 16:05 NY MTM snapshot + weekly Monday 09:35 NY rebalance.

Examples:
  .venv/Scripts/python.exe scripts/alpaca_macro_runner.py --dry-run --preset m3 --capital-cap-usd 1860
  .venv/Scripts/python.exe scripts/alpaca_macro_runner.py --execute --preset m3 --capital-cap-usd 1860
  .venv/Scripts/python.exe scripts/alpaca_macro_runner.py --status
"""
from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.alpaca_client import (  # noqa: E402
    LIVE_TRADING_HOST,
    PAPER_TRADING_HOST,
    AlpacaAccount,
    AlpacaApiError,
    AlpacaAsset,
    AlpacaClient,
    AlpacaClock,
    AlpacaOrder,
    AlpacaPosition,
    AlpacaQuote,
)
from core.alerts import send_alert  # noqa: E402
from core.env import load_env  # noqa: E402
from risk.alpaca_state import (  # noqa: E402
    DEFAULT_ALPACA_STATE_PATH,
    AlpacaStateStore,
    rebalance_period_key,
)
from strategies.macro_risk_parity import (  # noqa: E402
    PRESETS,
    MacroRiskParityConfig,
    PlannedOrder,
    RebalancePlan,
    build_rebalance_plan,
    compute_target_allocation,
)

NY = ZoneInfo("America/New_York")
TERMINAL_ORDER_STATUSES = frozenset({"filled", "canceled", "expired", "rejected", "suspended"})
DEFAULT_LOG_PATH = Path("logs/alpaca_macro_rp.log")
MAX_SPREAD_RETRIES = 3
SPREAD_RETRY_COOLDOWN_S = 15.0 * 60.0
MAX_ERROR_RETRIES = 3
ERROR_RETRY_COOLDOWN_S = 15.0 * 60.0
DIVIDEND_SYNC_COOLDOWN_S = 60.0 * 60.0

logger = logging.getLogger("alpaca_macro_rp")


def setup_logging(log_file: Path | None = None, *, verbose: bool = False) -> logging.Logger:
    """Configure console + 25 MB-capped rotating file logging (zero unbounded disk growth)."""
    level = logging.DEBUG if verbose else logging.INFO
    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%SZ",
    )
    fmt.converter = time.gmtime

    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(level)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            str(log_file),
            maxBytes=5 * 1024 * 1024,  # 5 MB per file
            backupCount=5,             # max 25 MB total on disk
            encoding="utf-8",
        )
        fh.setLevel(level)
        fh.setFormatter(fmt)
        logger.addHandler(fh)

    return logger


def _emit(msg: str, *, error: bool = False) -> None:
    """Emit to rotating logger when running as daemon, else stdout/stderr cleanly."""
    if any(isinstance(h, RotatingFileHandler) for h in logger.handlers):
        for line in msg.splitlines():
            (logger.error if error else logger.info)("%s", line)
    else:
        print(msg, file=sys.stderr if error else sys.stdout)


def format_heartbeat(
    *,
    mode: str,
    cfg: MacroRiskParityConfig,
    clock: AlpacaClock,
    equity_usd: float,
    peak_usd: float,
    drawdown_pct: float,
    kill_state: str,
    period_key: str,
    period_done: bool,
    positions: Mapping[str, AlpacaPosition],
    uptime_seconds: float,
    verbose: bool = False,
) -> str:
    """Format a compact 1-line heartbeat (plus per-position detail when verbose=True)."""
    hrs, rem = divmod(int(uptime_seconds), 3600)
    mins = rem // 60
    managed = {s: positions[s] for s in cfg.all_symbols if s in positions}
    mkt = "OPEN" if clock.is_open else f"CLOSED(next={clock.next_open.astimezone(NY):%a %H:%M %Z})"
    line = (
        f"HEARTBEAT | mode={mode} preset={cfg.preset} market={mkt} | "
        f"eq=${equity_usd:,.2f} peak=${peak_usd:,.2f} DD={drawdown_pct:.2%} ks={kill_state} | "
        f"period={period_key} done={'yes' if period_done else 'no'} | "
        f"pos={len(managed)} | uptime={hrs}h{mins:02d}m"
    )
    if verbose and managed:
        parts = [
            f"{s}:${p.market_value:,.2f}({(p.market_value / equity_usd * 100.0 if equity_usd > 0 else 0.0):.1f}%)"
            for s, p in sorted(managed.items())
        ]
        line += " | holdings=[" + " ".join(parts) + "]"
    return line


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
    bars_by_sym: Mapping[str, list],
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


def _submit_idempotent(
    client: AlpacaClient,
    planned: PlannedOrder,
    *,
    timeout_s: float = 180.0,
) -> AlpacaOrder:
    existing = client.get_order_by_client_id(planned.client_order_id)
    if existing is not None:
        return _wait_for_order_terminal(client, existing, timeout_s=timeout_s)
    submitted = client.submit_market_order(
        symbol=planned.symbol,
        side=planned.side,
        client_order_id=planned.client_order_id,
        notional_usd=planned.notional_usd,
        qty=planned.qty,
        time_in_force="day",
    )
    return _wait_for_order_terminal(client, submitted, timeout_s=timeout_s)


def reconcile_pending_orders(
    client: AlpacaClient,
    store: AlpacaStateStore,
    capital_cap_usd: float | None,
) -> int:
    """Reconcile any previously timed-out non-terminal orders with Alpaca BEFORE computing equity.

    Prevents virtual sleeve cash + filled positions from ever being double-counted if an order
    timed out during polling and filled asynchronously between daemon ticks.
    """
    pending = store.unreconciled_orders()
    reconciled = 0
    for row in pending:
        cid = str(row["client_order_id"])
        order = client.get_order_by_client_id(cid)
        if order is None or order.status not in TERMINAL_ORDER_STATUSES:
            continue
        slip = store.update_order_fill_terminal(
            row_id=int(row["id"]),
            side=order.side,
            status=order.status,
            filled_qty=order.filled_qty,
            filled_avg_price=order.filled_avg_price,
            quote_mid=row["quote_mid"],
        )
        if order.status == "filled" and capital_cap_usd is not None:
            store.apply_sleeve_fill(
                side=order.side,
                filled_qty=order.filled_qty,
                filled_avg_price=order.filled_avg_price,
                client_order_id=cid,
            )
        slip_s = f"{slip:+.2f} bps" if slip is not None else "n/a"
        _emit(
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
    """Credit Alpaca cash ETF dividends (``DIV``) idempotently to the virtual sleeve cash ledger.

    When ``--capital-cap-usd`` is active (e.g. $1,860 inside a $100k paper account), monthly ETF
    dividends (especially ``BIL``/``SHY``) land in Alpaca's main ``account.cash``. Reconciling
    ``GET /v2/account/activities/DIV`` keeps ``sleeve_cash_usd`` and tracked MTM equity accurate
    across ex-dividend price drops so the virtual sleeve never suffers phantom drawdowns.
    """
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
            _emit(
                f"  DIVIDEND   {div.symbol:<4} id={div.activity_id} date={div.pay_date.isoformat()} "
                f"+${div.net_amount:.2f} -> sleeve_cash=${new_cash:,.2f}"
            )
    return credited


def format_blotter(
    *,
    mode_label: str,
    account: AlpacaAccount,
    peak_equity_usd: float,
    drawdown_pct: float,
    kill_state: str,
    plan: RebalancePlan,
    quotes: Mapping[str, AlpacaQuote],
) -> str:
    lines = [
        "=" * 98,
        f"ALPACA 5-MACRO RISK-PARITY RUNNER — {mode_label} (preset={plan.preset.upper()})",
        f"  rebal_date={plan.rebal_date}  signal_as_of<={plan.as_of_date}  "
        f"equity=${account.equity:,.2f}  cash=${account.cash:,.2f}  budget=${plan.budget_usd:,.2f}",
        f"  KillSwitch: state={kill_state}  peak=${peak_equity_usd:,.2f}  "
        f"drawdown={drawdown_pct:.2%}  halted_to_cash={plan.allocation.halted_to_cash}",
        "=" * 98,
        "  SLEEVE SIGNALS (strictly prior completed D1 closes):",
        f"  {'SYM':<5} {'LAST_BAR':<11} {'CLOSE':>8} {'RET63':>8} {'RET126':>8} "
        f"{'VOL20':>7} {'ACT':>4} {'RAW_W':>7} {'TGT_W':>7} {'SPR_BPS':>8}",
    ]
    for d in plan.allocation.diagnostics:
        q = quotes.get(d.symbol)
        spr_s = f"{q.spread_bps:7.2f}" if q is not None else "    n/a"
        lines.append(
            f"  {d.symbol:<5} {d.last_bar_date.isoformat():<11} {d.last_close:>8.2f} "
            f"{d.ret_fast*100:>+7.2f}% {d.ret_slow*100:>+7.2f}% "
            f"{d.vol_ann*100:>6.1f}% {'YES' if d.active else 'no':>4} "
            f"{d.raw_weight*100:>6.1f}% {d.final_weight*100:>6.1f}% {spr_s}"
        )

    lines.append("-" * 98)
    if not plan.all_orders:
        lines.append("  PLANNED ORDERS: NONE (portfolio already within deadband / min-ticket thresholds)")
    else:
        lines.append(
            f"  PLANNED ORDERS ({len(plan.sells)} sells=${plan.total_sell_usd:,.2f}, "
            f"{len(plan.buys)} buys=${plan.total_buy_usd:,.2f}):"
        )
        lines.append(
            f"  {'SIDE':<5} {'SYM':<5} {'SIZE':>14} {'EST $':>10} {'CUR_W':>7} {'TGT_W':>7} {'REASON':<18} CLIENT_ORDER_ID"
        )
        for o in plan.all_orders:
            sz = f"${o.notional_usd:,.2f}" if o.notional_usd is not None else f"{o.qty:.6g} sh"
            lines.append(
                f"  {o.side.upper():<5} {o.symbol:<5} {sz:>14} ${o.estimated_usd:>9,.2f} "
                f"{o.current_weight*100:>6.1f}% {o.target_weight*100:>6.1f}% "
                f"{o.reason:<18} {o.client_order_id}"
            )

    if plan.skipped:
        lines.append("  SKIPPED / HELD:")
        for note in plan.skipped:
            lines.append(f"    - {note}")
    lines.append("=" * 98)
    return "\n".join(lines)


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

    # Verify all 6 ETFs exist and check tradable/fractionable flags from broker
    assets: dict[str, AlpacaAsset] = {sym: client.get_asset(sym) for sym in cfg.all_symbols}
    untradable = [s for s, a in assets.items() if not a.tradable]
    if untradable:
        print(f"ERROR: Broker reports untradable ETFs: {untradable}", file=sys.stderr)
        return 3, None

    positions = client.list_positions()
    open_orders = [o for o in client.list_open_orders() if o.symbol in cfg.all_symbols]
    if not dry_run and open_orders:
        print(
            f"ERROR: {len(open_orders)} open order(s) already pending on managed symbols "
            f"({[o.symbol for o in open_orders]}); refusing to stack orders.",
            file=sys.stderr,
        )
        return 3, None

    # Settle any previously timed-out orders & cash dividends into the sleeve ledger BEFORE equity calc
    if not dry_run:
        reconcile_pending_orders(client, store, capital_cap_usd)
        reconcile_sleeve_dividends(client, store, cfg, capital_cap_usd)

    # Budget & KillSwitch equity calculation (uses persistent virtual sleeve ledger when capped)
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
    )
    peak_usd = store.record_snapshot(
        ny_date=rebal_date,
        equity_usd=tracked_equity,
        cash_usd=sleeve_cash if sleeve_cash is not None else account.cash,
        drawdown_pct=ks_dd,
        decision=ks_decision,
        positions={s: round(p.market_value, 2) for s, p in positions.items() if s in cfg.all_symbols},
    )

    # Fetch 260 calendar days (~180 trading days > 126d lookback) of total-return D1 bars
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
    # Enforce live NBBO spread guard whenever market is open (and always in --execute, which
    # already requires clock.is_open). On weekend/after-hours --dry-run, skip stale IEX quote
    # filtering so the blotter previews the exact Monday target orders.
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
    _emit(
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
            _emit(f"Rebalance deferred (spread_guard): {'; '.join(spread_deferred)} — will retry in 15m.")
            return 6, plan
        final_st = "completed_partial_spread" if spread_deferred else "completed"
        final_note = "; ".join(spread_deferred) if spread_deferred else "no_orders_needed"
        store.finish_rebalance_run(run_id, final_st, final_note)
        _emit(f"Rebalance complete ({final_st}): zero orders required.")
        return 0, plan

    # Phase 1: Execute ALL sells first and wait for fills
    failed_orders: list[str] = []
    fill_lines: list[str] = []
    for planned in plan.sells:
        q_mid = quotes[planned.symbol].mid if planned.symbol in quotes else planned.reference_price
        try:
            res = _submit_idempotent(client, planned, timeout_s=fill_timeout_s)
            slip = store.record_order_fill(
                run_id=run_id,
                client_order_id=planned.client_order_id,
                broker_order_id=res.order_id,
                symbol=planned.symbol,
                side="sell",
                requested_usd=planned.notional_usd,
                requested_qty=planned.qty,
                status=res.status,
                filled_qty=res.filled_qty,
                filled_avg_price=res.filled_avg_price,
                quote_mid=q_mid,
            )
            if res.status == "filled" and capital_cap_usd is not None:
                sleeve_cash = store.apply_sleeve_fill(
                    side="sell",
                    filled_qty=res.filled_qty,
                    filled_avg_price=res.filled_avg_price,
                    client_order_id=planned.client_order_id,
                )
            slip_s = f"{slip:+.2f} bps" if slip is not None else "n/a"
            line = (
                f"  SELL {planned.symbol:<4} status={res.status} filled={res.filled_qty:.6g} "
                f"@ {res.filled_avg_price or 0.0:.4f} (slip={slip_s})"
            )
            _emit(line)
            fill_lines.append(line.strip())
            if res.status != "filled":
                failed_orders.append(f"SELL {planned.symbol}:{res.status}")
        except AlpacaApiError as exc:
            failed_orders.append(f"SELL {planned.symbol}:ERROR")
            _emit(f"  ERROR submitting SELL {planned.symbol}: {exc}", error=True)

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
        if buy_scale < 0.9999 and planned.notional_usd is not None:
            scaled_usd = round(planned.notional_usd * buy_scale, 2)
            if scaled_usd < cfg.min_order_usd:
                _emit(f"  SKIP BUY {planned.symbol}: scaled notional ${scaled_usd:.2f} < min ${cfg.min_order_usd:.2f}")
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
        q_mid = quotes[adj.symbol].mid if adj.symbol in quotes else adj.reference_price
        try:
            res = _submit_idempotent(client, adj, timeout_s=fill_timeout_s)
            slip = store.record_order_fill(
                run_id=run_id,
                client_order_id=adj.client_order_id,
                broker_order_id=res.order_id,
                symbol=adj.symbol,
                side="buy",
                requested_usd=adj.notional_usd,
                requested_qty=adj.qty,
                status=res.status,
                filled_qty=res.filled_qty,
                filled_avg_price=res.filled_avg_price,
                quote_mid=q_mid,
            )
            if res.status == "filled" and capital_cap_usd is not None:
                sleeve_cash = store.apply_sleeve_fill(
                    side="buy",
                    filled_qty=res.filled_qty,
                    filled_avg_price=res.filled_avg_price,
                    client_order_id=adj.client_order_id,
                )
            slip_s = f"{slip:+.2f} bps" if slip is not None else "n/a"
            line = (
                f"  BUY  {adj.symbol:<4} status={res.status} filled={res.filled_qty:.6g} "
                f"@ {res.filled_avg_price or 0.0:.4f} (slip={slip_s})"
            )
            _emit(line)
            fill_lines.append(line.strip())
            if res.status != "filled":
                failed_orders.append(f"BUY {adj.symbol}:{res.status}")
        except AlpacaApiError as exc:
            failed_orders.append(f"BUY {adj.symbol}:ERROR")
            _emit(f"  ERROR submitting BUY {adj.symbol}: {exc}", error=True)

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
    _emit(f"Rebalance run #{run_id} finished: status={status}")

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


def print_status(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    capital_cap_usd: float | None = None,
) -> int:
    account = client.get_account()
    clock = client.get_clock()
    positions = client.list_positions()
    managed_val = sum(p.market_value for s, p in positions.items() if s in cfg.all_symbols)
    tracked_eq, sleeve_cash = store.compute_tracked_equity(
        account_equity=account.equity,
        managed_pos_val=managed_val,
        capital_cap_usd=capital_cap_usd,
        persist=False,
    )
    _, kd, ks_dd = store.build_kill_switch(tracked_eq)
    pk = max(tracked_eq, store.peak_equity_usd() or tracked_eq)
    slip = store.slippage_summary()

    print("=" * 90)
    print(f"ALPACA 5-MACRO RISK-PARITY STATUS ({'PAPER' if client.is_paper else 'LIVE'}, preset={cfg.preset.upper()})")
    print(f"  market_open={clock.is_open}  next_open={clock.next_open.astimezone(NY):%Y-%m-%d %H:%M %Z}")
    if sleeve_cash is not None:
        div_tot = store.total_sleeve_dividends_usd()
        div_s = f"  div=+${div_tot:,.2f}" if div_tot > 0 else ""
        print(
            f"  sleeve_eq=${tracked_eq:,.2f}  sleeve_cash=${sleeve_cash:,.2f}{div_s}  "
            f"(acct_eq=${account.equity:,.2f})  peak=${pk:,.2f}  DD={ks_dd:.2%}  KillSwitch={kd.state.value}"
        )
    else:
        print(
            f"  equity=${tracked_eq:,.2f}  cash=${account.cash:,.2f}  peak=${pk:,.2f}  "
            f"DD={ks_dd:.2%}  KillSwitch={kd.state.value}"
        )
    print("=" * 90)
    managed = [positions[s] for s in cfg.all_symbols if s in positions]
    if not managed:
        print("  MANAGED POSITIONS: (none)")
    else:
        print(f"  {'SYM':<5} {'QTY':>12} {'MKT_VAL':>11} {'WEIGHT':>8} {'AVG_PX':>9} {'LAST_PX':>9} {'UNREAL_PL':>10}")
        for p in managed:
            w = (p.market_value / tracked_eq) if tracked_eq > 0 else 0.0
            print(
                f"  {p.symbol:<5} {p.qty:>12.5f} ${p.market_value:>10,.2f} {w*100:>7.1f}% "
                f"{p.avg_entry_price:>9.2f} {p.current_price:>9.2f} {p.unrealized_pl:>+10.2f}"
            )
    if slip["fills"]:
        print(f"\n  LIVE SLIPPAGE AUDIT: fills={slip['fills']}  mean={slip['mean_bps']:+.2f} bps  "
              f"max={slip['max_bps']:+.2f} bps  (D-075 budget: <= +2.00 bps/side)")
    runs = store.recent_runs(5)
    if runs:
        print("\n  RECENT RUNS:")
        for r in runs:
            tag = "DRY" if r["dry_run"] else "EXE"
            print(
                f"    #{r['id']} [{tag}] {r['period_key']} ({r['rebal_date']}) {r['preset']} "
                f"status={r['status']} eq=${r['equity_usd']:,.2f} DD={r['drawdown_pct']*100:.2f}%"
            )
    return 0


def run_snapshot(client: AlpacaClient, store: AlpacaStateStore, cfg: MacroRiskParityConfig, capital_cap_usd: float | None) -> int:
    reconcile_pending_orders(client, store, capital_cap_usd)
    reconcile_sleeve_dividends(client, store, cfg, capital_cap_usd)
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
    _emit(f"Snapshot saved ({ny_today}): eq=${tracked_eq:,.2f} peak=${pk:,.2f} DD={ks_dd:.2%} state={kd.state.value}")
    return 0


def run_repair_state(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    capital_cap_usd: float | None,
) -> int:
    """Reconcile any pending orders & dividends, recompute sleeve cash, and repair inflated peak."""
    reconcile_pending_orders(client, store, capital_cap_usd)
    reconcile_sleeve_dividends(client, store, cfg, capital_cap_usd)
    account = client.get_account()
    positions = client.list_positions()
    managed_val = sum(p.market_value for s, p in positions.items() if s in cfg.all_symbols)

    # First recompute sleeve cash from unique fills + dividends so current_equity is exact before clamping peak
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


def run_daemon(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    *,
    execute: bool,
    capital_cap_usd: float | None,
    feed: str,
    heartbeat_minutes: float = 15.0,
    verbose: bool = False,
    poll_seconds: float = 60.0,
    spread_cooldown_s: float = SPREAD_RETRY_COOLDOWN_S,
    error_cooldown_s: float = ERROR_RETRY_COOLDOWN_S,
    max_ticks: int | None = None,
    now_fn: Any = None,
) -> int:
    """24/7 Linux-friendly scheduler loop: daily 16:05 NY snapshot + weekly/biweekly 09:35 NY rebalance.

    Emits a lightweight structured heartbeat on startup and every ``heartbeat_minutes`` (default 15m;
    0 disables). Uses a single 60-second wake cycle with rotating log cap (max 25 MB on disk) so
    CPU, network, and disk overhead are negligible.
    """
    stop_requested = False

    def _handle_stop(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        logger.info("DAEMON SHUTDOWN requested by signal %s; exiting cleanly after current tick.", signum)

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_stop)
            except ValueError:  # non-main thread during tests
                pass

    mode_str = "PAPER_EXEC" if (execute and client.is_paper) else ("LIVE_EXEC" if execute else "DRY_RUN")
    logger.info(
        "DAEMON START | mode=%s preset=%s cadence=%s cap=%s heartbeat=%gm verbose=%s",
        mode_str,
        cfg.preset,
        cfg.rebalance_cadence,
        f"${capital_cap_usd:,.2f}" if capital_cap_usd else "100%_equity",
        heartbeat_minutes,
        verbose,
    )

    started_mono = time.monotonic()
    last_hb_mono = -1e9  # emit first heartbeat immediately on startup
    last_div_sync_mono = -1e9
    next_rebalance_retry_mono = -1e9
    last_err_alert_mono = -1e9
    hb_interval_s = max(0.0, float(heartbeat_minutes) * 60.0)
    last_snapshot_date: date | None = None
    last_kill_state: str | None = None
    ticks = 0

    while not stop_requested:
        try:
            now_utc = now_fn() if now_fn is not None else datetime.now(timezone.utc)
            ny_now = now_utc.astimezone(NY)
            now_mono = time.monotonic()
            clock = client.get_clock()
            pkey = rebalance_period_key(ny_now.date(), cfg.rebalance_cadence)
            period_done = store.has_completed_period(pkey, cfg.preset)
            error_retries = store.failure_retry_count(pkey, cfg.preset)
            error_paused = error_retries >= MAX_ERROR_RETRIES

            # 1. Rebalance window: first open market day of the period, >= 09:35 NY (5m auction settle)
            #    Respects backoff cooldown on spread deferrals (rc=6) AND failures (rc=3/5), and pauses
            #    automatic retries once MAX_ERROR_RETRIES is reached for the period.
            if (
                clock.is_open
                and (9, 35) <= (ny_now.hour, ny_now.minute) < (15, 45)
                and not period_done
                and not error_paused
                and now_mono >= next_rebalance_retry_mono
            ):
                logger.info("REBALANCE TRIGGER | ny=%s period=%s preset=%s", ny_now.strftime("%Y-%m-%d %H:%M %Z"), pkey, cfg.preset)
                rc, _ = execute_rebalance_cycle(
                    client, store, cfg,
                    dry_run=not execute,
                    capital_cap_usd=capital_cap_usd,
                    feed=feed,
                    now_utc=now_utc,
                )
                logger.info("REBALANCE RESULT | period=%s exit_code=%d", pkey, rc)
                if rc == 6:
                    next_rebalance_retry_mono = time.monotonic() + spread_cooldown_s
                elif rc in (3, 5):
                    if rc == 3:
                        store.record_safety_block(pkey, cfg.preset)
                    next_rebalance_retry_mono = time.monotonic() + error_cooldown_s
                    new_err_count = store.failure_retry_count(pkey, cfg.preset)
                    if new_err_count >= MAX_ERROR_RETRIES and not store.period_error_alert_sent(pkey, cfg.preset):
                        logger.error(
                            "REBALANCE PAUSED | period=%s preset=%s hit max error retries (%d); manual --force required.",
                            pkey, cfg.preset, MAX_ERROR_RETRIES,
                        )
                        send_alert(
                            f"[{mode_str}] Rebalance PAUSED ({pkey})",
                            f"Reached {new_err_count}/{MAX_ERROR_RETRIES} failures (last rc={rc}) for {pkey} ({cfg.preset}).\n"
                            "Automatic retries paused for this period; inspect logs and run --force if appropriate.",
                            level="error",
                        )
                        store.mark_period_error_alert_sent(pkey, cfg.preset)
                period_done = store.has_completed_period(pkey, cfg.preset)

            # 2. Daily EOD MTM snapshot at >= 16:05 NY on weekdays
            if ny_now.weekday() < 5 and (ny_now.hour, ny_now.minute) >= (16, 5) and last_snapshot_date != ny_now.date():
                run_snapshot(client, store, cfg, capital_cap_usd)
                last_snapshot_date = ny_now.date()
                logger.info("EOD SNAPSHOT recorded for %s", ny_now.date().isoformat())

            # 3. Lightweight verbose heartbeat (zero overhead: fires every heartbeat_minutes)
            now_mono = time.monotonic()
            if hb_interval_s > 0.0 and (now_mono - last_hb_mono) >= hb_interval_s:
                reconcile_pending_orders(client, store, capital_cap_usd)
                if (now_mono - last_div_sync_mono) >= DIVIDEND_SYNC_COOLDOWN_S:
                    reconcile_sleeve_dividends(client, store, cfg, capital_cap_usd)
                    last_div_sync_mono = now_mono
                account = client.get_account()
                positions = client.list_positions()
                managed_val = sum(p.market_value for s, p in positions.items() if s in cfg.all_symbols)
                tracked_eq, _ = store.compute_tracked_equity(
                    account_equity=account.equity,
                    managed_pos_val=managed_val,
                    capital_cap_usd=capital_cap_usd,
                    persist=False,
                )
                _, kd, ks_dd = store.build_kill_switch(tracked_eq, advance_period=False, persist=False)
                peak = max(tracked_eq, store.peak_equity_usd() or tracked_eq)
                if last_kill_state is not None and kd.state.value != last_kill_state:
                    send_alert(
                        f"[{mode_str}] KillSwitch -> {kd.state.value.upper()}",
                        f"Transition: {last_kill_state} -> {kd.state.value}\n"
                        f"Equity: ${tracked_eq:,.2f} | Peak: ${peak:,.2f} | DD: {ks_dd:.2%}",
                        level="error" if kd.state.value != "normal" else "info",
                    )
                last_kill_state = kd.state.value
                hb = format_heartbeat(
                    mode=mode_str,
                    cfg=cfg,
                    clock=clock,
                    equity_usd=tracked_eq,
                    peak_usd=peak,
                    drawdown_pct=ks_dd,
                    kill_state=kd.state.value,
                    period_key=pkey,
                    period_done=period_done,
                    positions=positions,
                    uptime_seconds=now_mono - started_mono,
                    verbose=verbose,
                )
                logger.info("%s", hb)
                last_hb_mono = now_mono
        except Exception as exc:  # noqa: BLE001 — daemon logs loud error and retries next tick
            logger.error("DAEMON TICK ERROR: %s", exc)
            if (time.monotonic() - last_err_alert_mono) >= 1800.0:
                send_alert(
                    f"[{mode_str}] Daemon Tick Error",
                    f"{type(exc).__name__}: {exc}",
                    level="error",
                )
                last_err_alert_mono = time.monotonic()

        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            break

        # Interruptible sleep so SIGTERM exits within 1 second
        sleep_end = time.monotonic() + poll_seconds
        while not stop_requested and time.monotonic() < sleep_end:
            time.sleep(min(1.0, max(0.05, sleep_end - time.monotonic())))

    logger.info("DAEMON STOPPED cleanly.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="D-075 Alpaca 5-Macro Risk-Parity Trend Paper Runner.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="compute & print rebalance blotter without submitting orders (default)")
    mode.add_argument("--execute", action="store_true", help="submit paper market orders to Alpaca")
    mode.add_argument("--status", action="store_true", help="print portfolio, KillSwitch, and slippage status")
    mode.add_argument("--snapshot", action="store_true", help="record daily MTM equity snapshot only")
    mode.add_argument("--daemon", action="store_true", help="run 24/7 loop (daily 16:05 NY snapshot + weekly 09:35 NY rebalance)")
    mode.add_argument("--test-alert", action="store_true", help="send a test notification to ALERT_WEBHOOK_URL and exit")
    mode.add_argument("--repair-state", action="store_true", help="reconcile pending fills, recompute sleeve cash, and repair inflated peak")

    parser.add_argument("--preset", choices=sorted(PRESETS.keys()), default="m3", help="m3=Weekly BIL 2%db (default), m1=Weekly SHY, m4=Bi-Weekly BIL")
    parser.add_argument("--capital-cap-usd", type=float, default=None, help="optional USD capital cap (e.g. 1860 to mirror 3,400 NZD on a $100k paper account)")
    parser.add_argument("--state", type=Path, default=DEFAULT_ALPACA_STATE_PATH)
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG_PATH, help="rotating log file path (default logs/alpaca_macro_rp.log, max 25 MB)")
    parser.add_argument("--heartbeat-minutes", type=float, default=15.0, help="daemon heartbeat interval in minutes (default 15; 0 disables)")
    parser.add_argument("--verbose", action="store_true", help="include per-position holdings in heartbeats and verbose debug logs")
    parser.add_argument("--feed", choices=("iex", "sip"), default="iex")
    parser.add_argument("--force", action="store_true", help="allow re-running an already-completed rebalance period")
    parser.add_argument("--wait-for-open", action="store_true", help="if --execute called pre-market, wait until market open + 5m settle")
    parser.add_argument("--daemon-execute", action="store_true", help="enable real paper order submission inside --daemon")
    parser.add_argument("--allow-live", action="store_true", help="required (alongside ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND) to use api.alpaca.markets")
    args = parser.parse_args()

    setup_logging(args.log_file if args.daemon else None, verbose=args.verbose)

    load_env()
    if args.test_alert:
        if not os.environ.get("ALERT_WEBHOOK_URL", "").strip():
            print("ERROR: ALERT_WEBHOOK_URL is not set in .env", file=sys.stderr)
            return 2
        ok = send_alert(
            "[PAPER] Alpaca Macro-RP Test Alert",
            f"Webhook delivery verified (preset={args.preset}, cap={args.capital_cap_usd or '100%'}).",
            level="info",
        )
        print("Test alert delivered successfully." if ok else "ERROR: Test alert failed (check webhook URL/network).")
        return 0 if ok else 1

    api_key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret_key = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    if not api_key or not secret_key:
        print("ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY must be set in .env", file=sys.stderr)
        return 2

    trading_host = LIVE_TRADING_HOST if args.allow_live else os.environ.get("ALPACA_TRADING_HOST", PAPER_TRADING_HOST)
    cfg = PRESETS[args.preset]

    with (
        AlpacaClient(api_key, secret_key, trading_host=trading_host, allow_live=args.allow_live) as client,
        AlpacaStateStore(args.state) as store,
    ):
        if args.status:
            return print_status(client, store, cfg, args.capital_cap_usd)
        if args.repair_state:
            return run_repair_state(client, store, cfg, args.capital_cap_usd)
        if args.snapshot:
            return run_snapshot(client, store, cfg, args.capital_cap_usd)
        if args.daemon:
            return run_daemon(
                client, store, cfg,
                execute=args.daemon_execute,
                capital_cap_usd=args.capital_cap_usd,
                feed=args.feed,
                heartbeat_minutes=args.heartbeat_minutes,
                verbose=args.verbose,
            )

        dry_run = not args.execute
        if args.execute and args.wait_for_open:
            clock = client.get_clock()
            if not clock.is_open:
                target = clock.next_open + timedelta(minutes=5)
                wait_s = (target - datetime.now(timezone.utc)).total_seconds()
                if wait_s > 0:
                    print(f"Waiting {wait_s/60:.1f} min for US open + 5m settle ({target.astimezone(NY):%Y-%m-%d %H:%M %Z})...", flush=True)
                    while True:
                        rem = (target - datetime.now(timezone.utc)).total_seconds()
                        if rem <= 0:
                            break
                        time.sleep(min(30.0, rem))

        rc, _ = execute_rebalance_cycle(
            client, store, cfg,
            dry_run=dry_run,
            force=args.force,
            capital_cap_usd=args.capital_cap_usd,
            feed=args.feed,
        )
        return rc


if __name__ == "__main__":
    raise SystemExit(main())
