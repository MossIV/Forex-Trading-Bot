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
import os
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
    AlpacaOrder,
    AlpacaPosition,
    AlpacaQuote,
)
from risk.alpaca_state import (  # noqa: E402
    DEFAULT_ALPACA_STATE_PATH,
    AlpacaStateStore,
    rebalance_period_key,
)
from scripts.fix_probe import load_env  # noqa: E402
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
    timeout_s: float = 60.0,
    poll_s: float = 1.5,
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
    timeout_s: float = 60.0,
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
    fill_timeout_s: float = 60.0,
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

    # Budget & KillSwitch equity calculation
    managed_pos_val = sum(
        p.market_value for s, p in positions.items() if s in cfg.all_symbols
    )
    if capital_cap_usd is not None:
        if capital_cap_usd <= 0:
            raise ValueError(f"capital_cap_usd must be positive, got {capital_cap_usd}")
        budget_usd = min(account.equity, float(capital_cap_usd))
        tracked_equity = budget_usd if managed_pos_val == 0.0 else min(account.equity, max(managed_pos_val, budget_usd))
    else:
        budget_usd = account.equity
        tracked_equity = account.equity

    _, ks_decision, ks_dd = store.build_kill_switch(tracked_equity)
    peak_usd = store.record_snapshot(
        ny_date=rebal_date,
        equity_usd=tracked_equity,
        cash_usd=account.cash,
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

    current_weights = {
        s: (positions[s].market_value / budget_usd)
        for s in cfg.all_symbols
        if s in positions and budget_usd > 0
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
    plan = build_rebalance_plan(
        rebal_date=rebal_date,
        budget_usd=budget_usd,
        allocation=allocation,
        positions=positions,
        prices=prices,
        cfg=cfg,
        quotes=active_quotes_for_plan,
        assets=assets,
    )

    mode_label = "DRY RUN (NO ORDERS)" if dry_run else ("LIVE" if not client.is_paper else "PAPER EXECUTE")
    print(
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

    if not plan.all_orders:
        store.finish_rebalance_run(run_id, "completed", "no_orders_needed")
        print("Rebalance complete: zero orders required.")
        return 0, plan

    # Phase 1: Execute ALL sells first and wait for fills
    failed_orders: list[str] = []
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
            slip_s = f"{slip:+.2f} bps" if slip is not None else "n/a"
            print(
                f"  SELL {planned.symbol:<4} status={res.status} filled={res.filled_qty:.6g} "
                f"@ {res.filled_avg_price or 0.0:.4f} (slip={slip_s})"
            )
            if res.status != "filled":
                failed_orders.append(f"SELL {planned.symbol}:{res.status}")
        except AlpacaApiError as exc:
            failed_orders.append(f"SELL {planned.symbol}:ERROR")
            print(f"  ERROR submitting SELL {planned.symbol}: {exc}", file=sys.stderr)

    # Refresh cash & positions before buys so 1x cash account never exceeds settled buying power
    acct_post_sell = client.get_account()
    pos_post_sell = client.list_positions()
    managed_after_sell = sum(
        p.market_value for s, p in pos_post_sell.items() if s in cfg.all_symbols
    )
    if capital_cap_usd is not None:
        available_buy_cash = min(acct_post_sell.cash, max(0.0, budget_usd - managed_after_sell))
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
                print(f"  SKIP BUY {planned.symbol}: scaled notional ${scaled_usd:.2f} < min ${cfg.min_order_usd:.2f}")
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
            slip_s = f"{slip:+.2f} bps" if slip is not None else "n/a"
            print(
                f"  BUY  {adj.symbol:<4} status={res.status} filled={res.filled_qty:.6g} "
                f"@ {res.filled_avg_price or 0.0:.4f} (slip={slip_s})"
            )
            if res.status != "filled":
                failed_orders.append(f"BUY {adj.symbol}:{res.status}")
        except AlpacaApiError as exc:
            failed_orders.append(f"BUY {adj.symbol}:ERROR")
            print(f"  ERROR submitting BUY {adj.symbol}: {exc}", file=sys.stderr)

    status = "completed" if not failed_orders else "partial_failure"
    store.finish_rebalance_run(run_id, status, "; ".join(failed_orders))
    print(f"Rebalance run #{run_id} finished: status={status}")
    return (0 if not failed_orders else 5), plan


def print_status(client: AlpacaClient, store: AlpacaStateStore, cfg: MacroRiskParityConfig) -> int:
    account = client.get_account()
    clock = client.get_clock()
    positions = client.list_positions()
    _, kd, ks_dd = store.build_kill_switch(account.equity)
    pk = store.peak_equity_usd() or account.equity
    slip = store.slippage_summary()

    print("=" * 90)
    print(f"ALPACA 5-MACRO RISK-PARITY STATUS ({'PAPER' if client.is_paper else 'LIVE'}, preset={cfg.preset.upper()})")
    print(f"  market_open={clock.is_open}  next_open={clock.next_open.astimezone(NY):%Y-%m-%d %H:%M %Z}")
    print(f"  equity=${account.equity:,.2f}  cash=${account.cash:,.2f}  peak=${pk:,.2f}  "
          f"DD={ks_dd:.2%}  KillSwitch={kd.state.value}")
    print("=" * 90)
    managed = [positions[s] for s in cfg.all_symbols if s in positions]
    if not managed:
        print("  MANAGED POSITIONS: (none)")
    else:
        print(f"  {'SYM':<5} {'QTY':>12} {'MKT_VAL':>11} {'WEIGHT':>8} {'AVG_PX':>9} {'LAST_PX':>9} {'UNREAL_PL':>10}")
        for p in managed:
            w = (p.market_value / account.equity) if account.equity > 0 else 0.0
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
    account = client.get_account()
    positions = client.list_positions()
    managed_val = sum(p.market_value for s, p in positions.items() if s in cfg.all_symbols)
    tracked_eq = min(account.equity, max(managed_val, capital_cap_usd)) if capital_cap_usd else account.equity
    _, kd, ks_dd = store.build_kill_switch(tracked_eq)
    ny_today = datetime.now(NY).date()
    pk = store.record_snapshot(
        ny_date=ny_today,
        equity_usd=tracked_eq,
        cash_usd=account.cash,
        drawdown_pct=ks_dd,
        decision=kd,
        positions={s: round(p.market_value, 2) for s, p in positions.items() if s in cfg.all_symbols},
    )
    print(f"Snapshot saved ({ny_today}): eq=${tracked_eq:,.2f} peak=${pk:,.2f} DD={ks_dd:.2%} state={kd.state.value}")
    return 0


def run_daemon(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    *,
    execute: bool,
    capital_cap_usd: float | None,
    feed: str,
) -> int:
    """24/7 Linux-friendly scheduler loop: daily 16:05 NY snapshot + weekly/biweekly 09:35 NY rebalance."""
    print(
        f"Starting 24/7 Alpaca Macro Risk-Parity daemon (preset={cfg.preset}, "
        f"mode={'EXECUTE' if execute else 'DRY-RUN'}, cadence={cfg.rebalance_cadence})...",
        flush=True,
    )
    last_snapshot_date: date | None = None
    while True:
        try:
            now_utc = datetime.now(timezone.utc)
            ny_now = now_utc.astimezone(NY)
            clock = client.get_clock()

            # 1. Rebalance window: first open market day of the period, >= 09:35 NY (5m auction settle)
            if clock.is_open and (ny_now.hour, ny_now.minute) >= (9, 35) and (ny_now.hour, ny_now.minute) < (15, 45):
                pkey = rebalance_period_key(ny_now.date(), cfg.rebalance_cadence)
                if not store.has_completed_period(pkey, cfg.preset):
                    print(f"[{ny_now:%Y-%m-%d %H:%M %Z}] Triggering rebalance for {pkey}...", flush=True)
                    execute_rebalance_cycle(
                        client, store, cfg,
                        dry_run=not execute,
                        capital_cap_usd=capital_cap_usd,
                        feed=feed,
                    )

            # 2. Daily EOD MTM snapshot at >= 16:05 NY on weekdays
            if ny_now.weekday() < 5 and (ny_now.hour, ny_now.minute) >= (16, 5) and last_snapshot_date != ny_now.date():
                run_snapshot(client, store, cfg, capital_cap_usd)
                last_snapshot_date = ny_now.date()
        except Exception as exc:  # noqa: BLE001 — daemon logs loud error and retries next tick
            print(f"[DAEMON ERROR {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z] {exc}", file=sys.stderr, flush=True)

        time.sleep(60.0)


def main() -> int:
    parser = argparse.ArgumentParser(description="D-075 Alpaca 5-Macro Risk-Parity Trend Paper Runner.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="compute & print rebalance blotter without submitting orders (default)")
    mode.add_argument("--execute", action="store_true", help="submit paper market orders to Alpaca")
    mode.add_argument("--status", action="store_true", help="print portfolio, KillSwitch, and slippage status")
    mode.add_argument("--snapshot", action="store_true", help="record daily MTM equity snapshot only")
    mode.add_argument("--daemon", action="store_true", help="run 24/7 loop (daily 16:05 NY snapshot + weekly 09:35 NY rebalance)")

    parser.add_argument("--preset", choices=sorted(PRESETS.keys()), default="m3", help="m3=Weekly BIL 2%db (default), m1=Weekly SHY, m4=Bi-Weekly BIL")
    parser.add_argument("--capital-cap-usd", type=float, default=None, help="optional USD capital cap (e.g. 1860 to mirror 3,400 NZD on a $100k paper account)")
    parser.add_argument("--state", type=Path, default=DEFAULT_ALPACA_STATE_PATH)
    parser.add_argument("--feed", choices=("iex", "sip"), default="iex")
    parser.add_argument("--force", action="store_true", help="allow re-running an already-completed rebalance period")
    parser.add_argument("--wait-for-open", action="store_true", help="if --execute called pre-market, wait until market open + 5m settle")
    parser.add_argument("--daemon-execute", action="store_true", help="enable real paper order submission inside --daemon")
    parser.add_argument("--allow-live", action="store_true", help="required (alongside ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND) to use api.alpaca.markets")
    args = parser.parse_args()

    load_env()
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
            return print_status(client, store, cfg)
        if args.snapshot:
            return run_snapshot(client, store, cfg, args.capital_cap_usd)
        if args.daemon:
            return run_daemon(
                client, store, cfg,
                execute=args.daemon_execute,
                capital_cap_usd=args.capital_cap_usd,
                feed=args.feed,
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
