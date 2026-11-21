"""Diagnostic KPIs for separating signal edge, exit efficiency, cost drag, and true MTM risk.

Why this module exists (gap audit after D-070):
  ``validation/scoring.py`` decides pass/fail across the five acceptance gates, but it only
  reports closed-trade net P&L, closed-trade drawdown, monthly positivity, DSR, and CAGR.
  That left four blind spots that hid *why* strategies failed or flattered their risk:

  1. **Closed-trade DD understates real drawdown by 2–3× on long-hold strategies.**
     Measured on ``Carry(3ATR)`` D1→H4: closed-trade DD read 1.47% while true bar-by-bar
     mark-to-market DD was 4.43% (3.0× higher). Live equity includes open P&L.
  2. **No separation between signal alpha and exit/cost destruction.**
     Without ``E-Ratio`` (avg MFE / avg MAE), Gross vs Net ``E[R]``, Capture Efficiency,
     and Cost-in-R decomposition, a bad exit on a good signal looks identical to a random
     entry signal.
  3. **No activity / kill-switch freeze tracking.**
     A strategy that hits ``KillState.REDUCED`` in month 10 of a 41-month test stops trading
     permanently (``active_window_pct ≈ 24%``), yet ``scoring.py`` annualised its return over
     only the 0.8y active span without flagging that 76% of the sample was frozen in cash.
  4. **No risk-adjusted efficiency or diversification KPIs.**
     Missing: annualised MTM volatility, MTM Sharpe, Sortino, Calmar, Ulcer Index, max
     underwater duration, direction symmetry (long vs short), and Effective Number of Bets.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

from core.contracts import Candle, Direction
from costs.model import CostModel
from costs.symbol_costs import SymbolCosts
from strategies.indicators import atr

__all__ = [
    "TradeDiagnostics",
    "PortfolioDiagnostics",
    "HorizonEdge",
    "compute_trade_diagnostics",
    "compute_portfolio_diagnostics",
    "effective_number_of_bets",
    "signal_edge_profile",
]


@dataclass(frozen=True)
class TradeDiagnostics:
    """Trade-level edge, excursion (MFE/MAE), cost-in-R, and direction-symmetry KPIs."""

    trades: int
    win_rate: float
    avg_win: float
    avg_loss: float
    payoff_ratio: float
    profit_factor: float
    expectancy_gross: float
    expectancy_net: float
    gross_expectancy_r: float
    net_expectancy_r: float
    cost_per_trade_r: float
    spread_per_trade_r: float
    swap_per_trade_r: float
    commission_per_trade_r: float
    cost_pct_of_gross: float
    avg_mfe_r: float
    avg_mae_r: float
    edge_ratio: float                # avg MFE / avg MAE (> 1.0 indicates raw directional edge)
    median_capture_efficiency: float  # median(net / MFE) across trades with MFE > 0
    median_hold_days: float
    long_trades: int
    long_net: float
    short_trades: int
    short_net: float

    def describe(self) -> str:
        if self.trades == 0:
            return "trade KPIs: no trades"
        return (
            f"trade KPIs: n={self.trades}  win={self.win_rate:.1%}  "
            f"payoff={self.payoff_ratio:.2f}  PF={self.profit_factor:.2f}  "
            f"E[R] gross={self.gross_expectancy_r:+.3f} net={self.net_expectancy_r:+.3f} "
            f"(cost={self.cost_per_trade_r:+.3f}R: spr={self.spread_per_trade_r:.3f}, "
            f"swp={self.swap_per_trade_r:+.3f}, com={self.commission_per_trade_r:.3f})\n"
            f"            E-Ratio={self.edge_ratio:.2f} (MFE={self.avg_mfe_r:.2f}R / "
            f"MAE={self.avg_mae_r:.2f}R)  capture={self.median_capture_efficiency:.2f}  "
            f"medHold={self.median_hold_days:.1f}d  "
            f"L:{self.long_trades}t/{self.long_net:+.0f} S:{self.short_trades}t/{self.short_net:+.0f}"
        )


@dataclass(frozen=True)
class PortfolioDiagnostics:
    """True bar-by-bar mark-to-market risk, return, activity, and drawdown-duration KPIs."""

    closed_max_drawdown: float
    mtm_close_max_drawdown: float
    mtm_worst_max_drawdown: float
    mtm_to_closed_dd_ratio: float
    max_underwater_days: float
    full_window_years: float
    active_span_years: float
    active_window_pct: float
    time_in_market_pct: float
    cagr_full_window: float
    annualised_volatility: float
    mtm_sharpe: float
    sortino_ratio: float
    calmar_ratio: float
    ulcer_index: float
    avg_gross_leverage: float
    max_gross_leverage: float

    def describe(self) -> str:
        return (
            f"MTM risk  : closedDD={self.closed_max_drawdown:.2%}  "
            f"mtmCloseDD={self.mtm_close_max_drawdown:.2%}  "
            f"mtmWorstDD={self.mtm_worst_max_drawdown:.2%} "
            f"({self.mtm_to_closed_dd_ratio:.2f}x closed)  "
            f"maxUW={self.max_underwater_days:.0f}d  UI={self.ulcer_index:.2%}\n"
            f"            CAGR(full)={self.cagr_full_window:+.2%}/yr  "
            f"vol={self.annualised_volatility:.2%}  SR={self.mtm_sharpe:.2f}  "
            f"Sortino={self.sortino_ratio:.2f}  Calmar={self.calmar_ratio:.2f}  "
            f"active={self.active_window_pct:.0%}  inMkt={self.time_in_market_pct:.0%}  "
            f"avgLev={self.avg_gross_leverage:.2f}x (max {self.max_gross_leverage:.2f}x)"
        )


@dataclass(frozen=True)
class HorizonEdge:
    """Raw signal forward-return profile at one fixed holding horizon (in ATR units)."""

    horizon_bars: int
    observations: int
    edge_ratio: float        # avg MFE / avg MAE
    gross_atr: float
    spread_atr: float
    swap_atr: float          # signed: negative = cost, positive = credit
    net_atr: float
    t_gross: float
    t_net: float


def compute_trade_diagnostics(
    trades: Sequence,
    bars_by_symbol: Mapping[str, Sequence[Candle]],
    costs: CostModel,
) -> TradeDiagnostics:
    """Compute trade-level R-multiples, MFE/MAE E-Ratio, cost drag, and L/S symmetry."""
    if not trades:
        nan = float("nan")
        return TradeDiagnostics(
            0, nan, 0.0, 0.0, nan, nan, 0.0, 0.0, nan, nan, nan, nan, nan, nan, nan,
            nan, nan, nan, nan, 0.0, 0, 0.0, 0, 0.0,
        )

    bar_lists = {s: list(bs) for s, bs in bars_by_symbol.items()}
    ts_idx = {s: {b.timestamp: i for i, b in enumerate(bs)} for s, bs in bar_lists.items()}

    gross_rs: list[float] = []
    net_rs: list[float] = []
    cost_rs: list[float] = []
    spr_rs: list[float] = []
    swp_rs: list[float] = []
    com_rs: list[float] = []
    mfe_rs: list[float] = []
    mae_rs: list[float] = []
    captures: list[float] = []
    hold_days: list[float] = []
    wins: list[float] = []
    losses: list[float] = []
    long_trades = short_trades = 0
    long_net = short_net = 0.0

    for t in trades:
        if t.direction is Direction.LONG:
            long_trades += 1
            long_net += t.net
        else:
            short_trades += 1
            short_net += t.net

        if t.net > 0:
            wins.append(t.net)
        elif t.net < 0:
            losses.append(abs(t.net))
        hold_days.append(max(0.0, (t.exit_time - t.entry_time).total_seconds() / 86400.0))

        sc = costs.symbols.get(t.symbol)
        if sc is None:
            continue
        units = sc.base_units_per_lot * t.lots
        rate = costs.fx.convert(1.0, sc.quote_currency)
        init_stop = getattr(t, "initial_stop_mid", None)
        ref_stop = init_stop if init_stop is not None else t.stop_mid
        risk_nzd = abs(t.entry_mid - ref_stop) * units * rate

        if risk_nzd > 0:
            gross_rs.append(t.gross / risk_nzd)
            net_rs.append(t.net / risk_nzd)
            cost_rs.append((t.spread + t.commission + t.swap) / risk_nzd)
            spr_rs.append(t.spread / risk_nzd)
            swp_rs.append(t.swap / risk_nzd)
            com_rs.append(t.commission / risk_nzd)

        i0 = ts_idx.get(t.symbol, {}).get(t.entry_time)
        i1 = ts_idx.get(t.symbol, {}).get(t.exit_time)
        if i0 is not None and i1 is not None and i1 >= i0 and risk_nzd > 0:
            seg = bar_lists[t.symbol][i0: i1 + 1]
            if t.direction is Direction.LONG:
                mfe_nzd = max(0.0, max(b.high for b in seg) - t.entry_mid) * units * rate
                mae_nzd = max(0.0, t.entry_mid - min(b.low for b in seg)) * units * rate
            else:
                mfe_nzd = max(0.0, t.entry_mid - min(b.low for b in seg)) * units * rate
                mae_nzd = max(0.0, max(b.high for b in seg) - t.entry_mid) * units * rate
            mfe_rs.append(mfe_nzd / risk_nzd)
            mae_rs.append(mae_nzd / risk_nzd)
            if mfe_nzd > 0:
                captures.append(t.net / mfe_nzd)

    n = len(trades)
    total_gross = sum(t.gross for t in trades)
    total_net = sum(t.net for t in trades)
    total_cost = sum(t.spread + t.commission + t.swap for t in trades)
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    payoff = (avg_win / avg_loss) if avg_loss > 0 else float("inf")
    pf = (sum(wins) / sum(losses)) if losses else float("inf")
    cost_pct = (total_cost / total_gross) if total_gross > 0 else float("nan")

    avg_mfe = (sum(mfe_rs) / len(mfe_rs)) if mfe_rs else float("nan")
    avg_mae = (sum(mae_rs) / len(mae_rs)) if mae_rs else float("nan")
    eratio = (avg_mfe / avg_mae) if (mfe_rs and avg_mae > 0) else float("nan")

    return TradeDiagnostics(
        trades=n,
        win_rate=len(wins) / n,
        avg_win=avg_win,
        avg_loss=avg_loss,
        payoff_ratio=payoff,
        profit_factor=pf,
        expectancy_gross=total_gross / n,
        expectancy_net=total_net / n,
        gross_expectancy_r=(sum(gross_rs) / len(gross_rs)) if gross_rs else float("nan"),
        net_expectancy_r=(sum(net_rs) / len(net_rs)) if net_rs else float("nan"),
        cost_per_trade_r=(sum(cost_rs) / len(cost_rs)) if cost_rs else float("nan"),
        spread_per_trade_r=(sum(spr_rs) / len(spr_rs)) if spr_rs else float("nan"),
        swap_per_trade_r=(sum(swp_rs) / len(swp_rs)) if swp_rs else float("nan"),
        commission_per_trade_r=(sum(com_rs) / len(com_rs)) if com_rs else float("nan"),
        cost_pct_of_gross=cost_pct,
        avg_mfe_r=avg_mfe,
        avg_mae_r=avg_mae,
        edge_ratio=eratio,
        median_capture_efficiency=statistics.median(captures) if captures else float("nan"),
        median_hold_days=statistics.median(hold_days),
        long_trades=long_trades,
        long_net=long_net,
        short_trades=short_trades,
        short_net=short_net,
    )


def compute_portfolio_diagnostics(
    trades: Sequence,
    bars_by_symbol: Mapping[str, Sequence[Candle]],
    costs: CostModel,
    initial_balance: float,
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> PortfolioDiagnostics:
    """Compute true bar-by-bar mark-to-market equity, drawdown, volatility, Sortino, Calmar,
    Ulcer Index, max underwater days, and active/in-market fractions."""
    if initial_balance <= 0:
        raise ValueError("initial_balance must be positive")

    all_ts = sorted({
        b.timestamp for bs in bars_by_symbol.values() for b in bs
        if (window_start is None or b.timestamp >= window_start)
        and (window_end is None or b.timestamp <= window_end)
    })
    if not all_ts:
        nan = float("nan")
        return PortfolioDiagnostics(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, nan, 0.0, nan, nan, nan, 0.0, 0.0, 0.0)

    w_start = window_start or all_ts[0]
    w_end = window_end or all_ts[-1]
    full_years = max((w_end - w_start).total_seconds() / (365.25 * 86400.0), 1.0 / 365.25)

    ordered = sorted(trades, key=lambda t: t.exit_time)
    if not ordered:
        return PortfolioDiagnostics(
            0.0, 0.0, 0.0, 1.0, 0.0, full_years, 0.0, 0.0, 0.0, 0.0, 0.0,
            float("nan"), float("nan"), float("nan"), 0.0, 0.0, 0.0,
        )

    # 1. Closed-trade drawdown (as a fraction of peak, matching max_drawdown convention)
    eq_c = peak_c = initial_balance
    closed_dd = 0.0
    for t in ordered:
        eq_c += t.net
        peak_c = max(peak_c, eq_c)
        if peak_c > 0:
            closed_dd = max(closed_dd, (peak_c - eq_c) / peak_c)

    # 2. Active span vs full window
    active_span = max(
        0.0,
        (max(t.exit_time for t in ordered) - min(t.entry_time for t in ordered)).total_seconds()
        / (365.25 * 86400.0),
    )
    active_pct = min(1.0, active_span / full_years) if full_years > 0 else 0.0

    # 3. Bar-by-bar MTM replay over the full timeline
    bar_maps = {
        s: {b.timestamp: b for b in bs}
        for s, bs in bars_by_symbol.items()
    }
    by_entry = sorted(ordered, key=lambda t: t.entry_time)
    entry_ptr = 0
    exit_ptr = 0
    active_trades: list = []
    realised = initial_balance
    mtm_peak = initial_balance
    peak_time = all_ts[0]
    mtm_close_dd = 0.0
    mtm_worst_dd = 0.0
    max_uw_days = 0.0
    in_mkt_bars = 0
    levs: list[float] = []
    daily_eq: dict = {}

    for ts in all_ts:
        while exit_ptr < len(ordered) and ordered[exit_ptr].exit_time <= ts:
            realised += ordered[exit_ptr].net
            exit_ptr += 1
        while entry_ptr < len(by_entry) and by_entry[entry_ptr].entry_time <= ts:
            active_trades.append(by_entry[entry_ptr])
            entry_ptr += 1
        if active_trades:
            active_trades = [t for t in active_trades if t.exit_time > ts]

        unreal_close = 0.0
        unreal_worst = 0.0
        open_notional = 0.0
        if active_trades:
            in_mkt_bars += 1
            for t in active_trades:
                b = bar_maps.get(t.symbol, {}).get(ts)
                if b is None:
                    continue
                sc = costs.symbols.get(t.symbol)
                if sc is None:
                    continue
                units = sc.base_units_per_lot * t.lots
                rate = costs.fx.convert(1.0, sc.quote_currency)
                if t.direction is Direction.LONG:
                    unreal_close += (b.close - t.entry_mid) * units * rate
                    unreal_worst += (b.low - t.entry_mid) * units * rate
                else:
                    unreal_close += (t.entry_mid - b.close) * units * rate
                    unreal_worst += (t.entry_mid - b.high) * units * rate
                open_notional += b.close * units * rate

        eq_close = realised + unreal_close
        eq_worst = realised + unreal_worst
        if eq_close >= mtm_peak:
            mtm_peak = eq_close
            peak_time = ts
        else:
            uw = (ts - peak_time).total_seconds() / 86400.0
            max_uw_days = max(max_uw_days, uw)
        if mtm_peak > 0:
            mtm_close_dd = max(mtm_close_dd, (mtm_peak - eq_close) / mtm_peak)
            mtm_worst_dd = max(mtm_worst_dd, (mtm_peak - eq_worst) / mtm_peak)
        levs.append(open_notional / max(1.0, eq_close))
        daily_eq[ts.date()] = eq_close

    # 4. Daily MTM return metrics
    dates = sorted(daily_eq)
    daily_rets: list[float] = []
    dd_sq: list[float] = []
    d_peak = initial_balance
    for i, d in enumerate(dates):
        val = daily_eq[d]
        d_peak = max(d_peak, val)
        if d_peak > 0:
            dd_pct = (d_peak - val) / d_peak
            dd_sq.append(dd_pct * dd_pct)
        if i > 0 and daily_eq[dates[i - 1]] > 0:
            daily_rets.append(val / daily_eq[dates[i - 1]] - 1.0)

    ulcer = math.sqrt(sum(dd_sq) / len(dd_sq)) if dd_sq else 0.0
    final_eq = daily_eq[dates[-1]] if dates else initial_balance
    cagr = (final_eq / initial_balance) ** (1.0 / full_years) - 1.0 if final_eq > 0 else -1.0

    if len(daily_rets) > 2:
        mean_d = sum(daily_rets) / len(daily_rets)
        sd_d = statistics.stdev(daily_rets)
        ann_vol = sd_d * math.sqrt(252.0)
        mtm_sr = (mean_d / sd_d) * math.sqrt(252.0) if sd_d > 0 else float("nan")
        downside_sq = [min(0.0, r) ** 2 for r in daily_rets]
        down_dev = math.sqrt(sum(downside_sq) / len(downside_sq))
        sortino = (mean_d / down_dev) * math.sqrt(252.0) if down_dev > 0 else float("nan")
    else:
        ann_vol = 0.0
        mtm_sr = float("nan")
        sortino = float("nan")

    calmar = (cagr / mtm_close_dd) if mtm_close_dd > 0 else float("inf")
    ratio = (mtm_close_dd / closed_dd) if closed_dd > 0 else (1.0 if mtm_close_dd == 0 else float("inf"))

    return PortfolioDiagnostics(
        closed_max_drawdown=closed_dd,
        mtm_close_max_drawdown=mtm_close_dd,
        mtm_worst_max_drawdown=mtm_worst_dd,
        mtm_to_closed_dd_ratio=ratio,
        max_underwater_days=max_uw_days,
        full_window_years=full_years,
        active_span_years=active_span,
        active_window_pct=active_pct,
        time_in_market_pct=in_mkt_bars / len(all_ts),
        cagr_full_window=cagr,
        annualised_volatility=ann_vol,
        mtm_sharpe=mtm_sr,
        sortino_ratio=sortino,
        calmar_ratio=calmar,
        ulcer_index=ulcer,
        avg_gross_leverage=sum(levs) / len(levs) if levs else 0.0,
        max_gross_leverage=max(levs) if levs else 0.0,
    )


def effective_number_of_bets(
    symbols: Sequence[str],
    correlations: Mapping[tuple[str, str], float],
) -> float:
    """Equal-weight Effective Number of Bets: ``N^2 / sum_{i,j} corr(i, j)``.

    Returns ``N`` for ``N`` completely uncorrelated assets and ``1.0`` when every pair has
    correlation ``+1.0``. Uses ``abs(corr)`` for off-diagonals so high anti-correlation
    (e.g. EURUSD/USDCHF = -0.79) is not counted as free diversification unless hedged.
    """
    n = len(symbols)
    if n <= 1:
        return float(n)
    total = float(n)  # diagonal ones
    for i in range(n):
        for j in range(i + 1, n):
            a, b = symbols[i], symbols[j]
            c = correlations.get((a, b), correlations.get((b, a), 0.0))
            total += 2.0 * abs(float(c))
    return (n * n) / total if total > 0 else float(n)


def signal_edge_profile(
    bars: Sequence[Candle],
    entries: Sequence[tuple[int, int]],
    symbol_costs: SymbolCosts,
    spread_pips: float,
    horizons: Sequence[int],
    *,
    atr_period: int = 20,
    include_swap: bool = True,
) -> list[HorizonEdge]:
    """Evaluate raw entry signal quality across fixed forward horizons (in ATR units).

    Screens a signal for genuine directional edge (``edge_ratio > 1.0`` and positive
    ``net_atr``) BEFORE wrapping it in stops/targets/sizing and spending a trial in the
    deflated-Sharpe budget.
    """
    bar_list = list(bars)
    closes = [b.close for b in bar_list]
    highs = [b.high for b in bar_list]
    lows = [b.low for b in bar_list]
    atrs = atr(highs, lows, closes, atr_period)

    results: list[HorizonEdge] = []
    for h in horizons:
        mfes, maes, gross_r, spr_r, swp_r, net_r = [], [], [], [], [], []
        for idx, direction in entries:
            if idx < 0 or idx + h >= len(bar_list) or direction == 0:
                continue
            a = atrs[idx]
            if a is None or a <= 0:
                continue
            ep = bar_list[idx].close
            fut = bar_list[idx + 1: idx + h + 1]
            if direction > 0:
                mfe = max(0.0, max(b.high for b in fut) - ep) / a
                mae = max(0.0, ep - min(b.low for b in fut)) / a
                gr = (bar_list[idx + h].close - ep) / a
            else:
                mfe = max(0.0, ep - min(b.low for b in fut)) / a
                mae = max(0.0, max(b.high for b in fut) - ep) / a
                gr = (ep - bar_list[idx + h].close) / a

            sp = (spread_pips * symbol_costs.pip_size) / a
            if include_swap:
                cal_days = max(
                    0.0,
                    (bar_list[idx + h].timestamp - bar_list[idx].timestamp).total_seconds() / 86400.0,
                )
                sw = (
                    symbol_costs.swap_equivalent_pips(is_long=(direction > 0), price=ep)
                    * symbol_costs.pip_size
                    * cal_days
                ) / a
            else:
                sw = 0.0

            mfes.append(mfe)
            maes.append(mae)
            gross_r.append(gr)
            spr_r.append(sp)
            swp_r.append(sw)
            net_r.append(gr - sp + sw)

        n = len(gross_r)
        if n == 0:
            nan = float("nan")
            results.append(HorizonEdge(h, 0, nan, nan, nan, nan, nan, nan, nan))
            continue
        mfe_m = sum(mfes) / n
        mae_m = sum(maes) / n
        er = mfe_m / mae_m if mae_m > 0 else float("inf")
        gm = sum(gross_r) / n
        nm = sum(net_r) / n
        sd_g = statistics.stdev(gross_r) if n > 1 else 0.0
        sd_n = statistics.stdev(net_r) if n > 1 else 0.0
        results.append(HorizonEdge(
            horizon_bars=h,
            observations=n,
            edge_ratio=er,
            gross_atr=gm,
            spread_atr=sum(spr_r) / n,
            swap_atr=sum(swp_r) / n,
            net_atr=nm,
            t_gross=(gm / (sd_g / math.sqrt(n))) if sd_g > 0 else 0.0,
            t_net=(nm / (sd_n / math.sqrt(n))) if sd_n > 0 else 0.0,
        ))
    return results
