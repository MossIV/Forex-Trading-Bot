"""Backtest trade records, performance metrics computation, and tear-sheet formatting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import math
from typing import Any

from .models import OptionSideType, to_et


@dataclass(frozen=True)
class BacktestTrade:
    """Completed simulated option trade with MFE/MAE and telemetry."""

    session_date: date
    symbol: str
    contract_type: OptionSideType
    qty: int
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    realized_pnl_usd: float
    exit_reason: str
    mfe_pct: float
    mae_pct: float
    dte: int = 0
    rvol: float | None = None
    vwap_dist_sigma: float | None = None


@dataclass(frozen=True)
class BacktestMetrics:
    """Quantitative performance and execution telemetry for a backtest run."""

    total_trades: int
    win_rate: float
    net_pnl_usd: float
    sharpe: float
    sortino: float
    profit_factor: float
    max_drawdown_usd: float
    max_drawdown_pct: float
    avg_win_usd: float
    avg_loss_usd: float
    avg_mfe_pct: float
    avg_mae_pct: float
    trades_per_month: float
    exit_reason_breakdown: dict[str, int]
    pnl_by_hour_et: dict[int, float]

    def to_dict(self) -> dict[str, Any]:
        """Return a strict JSON-serializable dictionary representation."""
        return {
            "total_trades": self.total_trades,
            "win_rate": round(self.win_rate, 6),
            "net_pnl_usd": round(self.net_pnl_usd, 2),
            "sharpe": round(self.sharpe, 4),
            "sortino": round(self.sortino, 4),
            "profit_factor": round(self.profit_factor, 4) if math.isfinite(self.profit_factor) else None,
            "max_drawdown_usd": round(self.max_drawdown_usd, 2),
            "max_drawdown_pct": round(self.max_drawdown_pct, 6),
            "avg_win_usd": round(self.avg_win_usd, 2),
            "avg_loss_usd": round(self.avg_loss_usd, 2),
            "avg_mfe_pct": round(self.avg_mfe_pct, 6),
            "avg_mae_pct": round(self.avg_mae_pct, 6),
            "trades_per_month": round(self.trades_per_month, 2),
            "exit_reason_breakdown": dict(self.exit_reason_breakdown),
            "pnl_by_hour_et": {str(k): round(v, 2) for k, v in sorted(self.pnl_by_hour_et.items())},
        }


def compute_metrics(
    trades: list[BacktestTrade],
    equity_curve: list[tuple[datetime, float]],
    *,
    initial_equity_usd: float = 10_000.0,
) -> BacktestMetrics:
    """Compute tear-sheet metrics from completed trades and mark-to-market equity curve."""
    total = len(trades)
    wins = [t for t in trades if t.realized_pnl_usd > 0.0]
    losses = [t for t in trades if t.realized_pnl_usd < 0.0]
    gross_win = sum(t.realized_pnl_usd for t in wins)
    gross_loss = abs(sum(t.realized_pnl_usd for t in losses))

    net_pnl = sum(t.realized_pnl_usd for t in trades)
    win_rate = (len(wins) / total) if total > 0 else 0.0
    if gross_loss > 0.0:
        profit_factor = gross_win / gross_loss
    elif gross_win > 0.0:
        profit_factor = float("inf")
    else:
        profit_factor = 0.0

    avg_win = (gross_win / len(wins)) if wins else 0.0
    avg_loss = (sum(t.realized_pnl_usd for t in losses) / len(losses)) if losses else 0.0
    avg_mfe = (sum(t.mfe_pct for t in trades) / total) if total > 0 else 0.0
    avg_mae = (sum(t.mae_pct for t in trades) / total) if total > 0 else 0.0

    exit_breakdown: dict[str, int] = {
        "stop_loss": 0,
        "take_profit": 0,
        "band_target": 0,
        "time_stop": 0,
        "flatten": 0,
    }
    pnl_by_hour: dict[int, float] = {}
    for t in trades:
        exit_breakdown[t.exit_reason] = exit_breakdown.get(t.exit_reason, 0) + 1
        hr = to_et(t.entry_time).hour
        pnl_by_hour[hr] = pnl_by_hour.get(hr, 0.0) + t.realized_pnl_usd

    # Peak-to-trough max drawdown across equity curve.
    peak = initial_equity_usd
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    daily_close_eq: dict[date, float] = {}
    for ts, eq in equity_curve:
        ts_et = to_et(ts)
        daily_close_eq[ts_et.date()] = eq
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd_usd:
            max_dd_usd = dd
        if peak > 0.0:
            dd_pct = dd / peak
            if dd_pct > max_dd_pct:
                max_dd_pct = dd_pct

    # Daily returns for annualized Sharpe & Sortino (252 trading days).
    ordered_days = sorted(daily_close_eq.keys())
    daily_returns: list[float] = []
    prev_eq = initial_equity_usd
    for d in ordered_days:
        eq = daily_close_eq[d]
        ret = (eq - prev_eq) / prev_eq if prev_eq > 0.0 else 0.0
        daily_returns.append(ret)
        prev_eq = eq

    sharpe = 0.0
    sortino = 0.0
    if len(daily_returns) >= 2:
        mean_r = sum(daily_returns) / len(daily_returns)
        var_r = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
        std_r = math.sqrt(max(0.0, var_r))
        if std_r > 0.0:
            sharpe = (mean_r / std_r) * math.sqrt(252.0)
        downside = [min(0.0, r) for r in daily_returns]
        down_var = sum(d * d for d in downside) / len(daily_returns)
        down_std = math.sqrt(max(0.0, down_var))
        if down_std > 0.0:
            sortino = (mean_r / down_std) * math.sqrt(252.0)

    trading_days = len(ordered_days) if ordered_days else len({t.session_date for t in trades})
    months = max(1.0 / 21.0, trading_days / 21.0) if trading_days > 0 else 0.0
    trades_per_month = (total / months) if months > 0.0 else 0.0

    return BacktestMetrics(
        total_trades=total,
        win_rate=win_rate,
        net_pnl_usd=net_pnl,
        sharpe=sharpe,
        sortino=sortino,
        profit_factor=profit_factor,
        max_drawdown_usd=max_dd_usd,
        max_drawdown_pct=max_dd_pct,
        avg_win_usd=avg_win,
        avg_loss_usd=avg_loss,
        avg_mfe_pct=avg_mfe,
        avg_mae_pct=avg_mae,
        trades_per_month=trades_per_month,
        exit_reason_breakdown=exit_breakdown,
        pnl_by_hour_et=pnl_by_hour,
    )


def format_tearsheet(metrics: BacktestMetrics) -> str:
    """Format BacktestMetrics into a concise human-readable terminal tear-sheet."""
    pf_str = f"{metrics.profit_factor:.2f}" if math.isfinite(metrics.profit_factor) else "inf"
    lines = [
        "=== trading_1m Backtest Tear-Sheet ===",
        f"Total Trades      : {metrics.total_trades} ({metrics.trades_per_month:.1f}/mo)",
        f"Win Rate          : {metrics.win_rate * 100.0:.1f}%",
        f"Net PnL           : ${metrics.net_pnl_usd:,.2f}",
        f"Profit Factor     : {pf_str}",
        f"Sharpe / Sortino  : {metrics.sharpe:.2f} / {metrics.sortino:.2f}",
        f"Max Drawdown      : ${metrics.max_drawdown_usd:,.2f} ({metrics.max_drawdown_pct * 100.0:.2f}%)",
        f"Avg Win / Loss    : ${metrics.avg_win_usd:,.2f} / ${metrics.avg_loss_usd:,.2f}",
        f"Avg MFE / MAE     : {metrics.avg_mfe_pct * 100.0:.2f}% / {metrics.avg_mae_pct * 100.0:.2f}%",
        "Exit Reasons      : " + ", ".join(f"{k}={v}" for k, v in metrics.exit_reason_breakdown.items()),
        "PnL by Hour (ET)  : " + (
            ", ".join(f"{hr:02d}:00=${pnl:,.2f}" for hr, pnl in sorted(metrics.pnl_by_hour_et.items()))
            or "none"
        ),
    ]
    return "\n".join(lines)
