"""Logging, heartbeat formatting, rebalance blotter, and status reporting."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import sys
import time
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo

from broker.alpaca_client import (
    AlpacaAccount,
    AlpacaClient,
    AlpacaClock,
    AlpacaPosition,
    AlpacaQuote,
)
from risk.alpaca_state import AlpacaStateStore
from strategies.macro_risk_parity import MacroRiskParityConfig, RebalancePlan

NY = ZoneInfo("America/New_York")
DEFAULT_LOG_PATH = Path("logs/alpaca_macro_rp.log")

logger = logging.getLogger("alpaca_macro_rp")

__all__ = [
    "NY",
    "DEFAULT_LOG_PATH",
    "logger",
    "setup_logging",
    "emit",
    "format_heartbeat",
    "format_blotter",
    "print_status",
]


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
            maxBytes=5 * 1024 * 1024,  # 5 MiB per file
            backupCount=4,             # active + 4 backups = 25 MiB cap on disk
            encoding="utf-8",
        )
        fh.setLevel(level)
        fh.setFormatter(fmt)
        logger.addHandler(fh)

    return logger


def emit(msg: str, *, error: bool = False) -> None:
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
        f"ALPACA 5-MACRO RISK-PARITY RUNNER - {mode_label} (preset={plan.preset.upper()})",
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
              f"max={slip['max_bps']:+.2f} bps  (backtest budget: <= +2.00 bps/side)")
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
