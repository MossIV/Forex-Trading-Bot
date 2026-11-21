"""D-074 Head-to-Head Venue & Strategy Study:
  Option 1: Alpaca Cash ($0 comm, $0 overnight swap, fractional shares, 24/7 Linux REST API)
            — Cross-Asset Macro ETF Trend/Momentum (A1–A4) + 2–5 Day Equity Mean-Reversion (B1, B3)
  Option 2: BlackBull cTrader US Equity CFDs ($0.01/sh/side, 1-share floor, -6.68%/yr overnight swap)
            — Exact Apples-to-Apples 2–5 Day Equity Mean-Reversion (B2, B4)

Strict methodology (zero look-ahead, zero cherry-picking):
  - All signals use ONLY prior closes (<= day t); all fills execute at day t+1 OPEN.
  - Common evaluation window: 2021-08-02 .. 2026-11-20 (~5.3 years, 64 calendar months —
    covers the 2022 stocks+bonds bear market, 2023 regional bank crisis, 2024 bull, 2025-2026).
  - True daily mark-to-market (MTM) equity curve + D-010 KillSwitch (10%/15%) on daily MTM equity.
  - All 5 acceptance gates (`validation/scoring.py`, live two-pass DSR with n_trials=8, D-070
    5.07%/yr DD-matched hurdle, 10% halt, worst-case gate, majority-positive months) PLUS
    true daily MTM DD, MTM Sharpe, Calmar, and year-by-year returns (2021..2026).
  - Both realistic base costs (Suite 1) and 2x execution-cost stress (Suite 2).

    .venv/Scripts/python.exe scripts/swing_head_to_head_study.py
"""
from __future__ import annotations

import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import Trade  # noqa: E402
from core.contracts import Candle, Direction, Timeframe  # noqa: E402
from costs.model import FxRates  # noqa: E402
from data.cache import OHLCVCache  # noqa: E402
from risk.killswitch import KillSwitch, KillSwitchConfig  # noqa: E402
from scripts.fetch_alpaca_d1_total_return import D1_TR_CACHE_PATH, MACRO_ETFS  # noqa: E402
from scripts.fetch_us_equities_m5 import US_BASKET, US_RECORDS_PATH  # noqa: E402
from validation.scoring import score_candidate, variance_of_trial_sharpes  # noqa: E402


# --------------------------------------------------------------------------- #
# Causal indicator helpers (pure price, strictly <= index i)
# --------------------------------------------------------------------------- #

def sma(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    running = sum(values[:period])
    out[period - 1] = running / period
    for i in range(period, len(values)):
        running += values[i] - values[i - period]
        out[i] = running / period
    return out


def rsi_wilder(closes: list[float], period: int) -> list[float | None]:
    """Wilder's RSI (exact Connors RSI(2) definition)."""
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains[i] = diff
        else:
            losses[i] = -diff
    avg_g = sum(gains[1 : period + 1]) / period
    avg_l = sum(losses[1 : period + 1]) / period
    out[period] = 100.0 if avg_l == 0 else (100.0 - 100.0 / (1.0 + avg_g / avg_l))
    for i in range(period + 1, n):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        out[i] = 100.0 if avg_l == 0 else (100.0 - 100.0 / (1.0 + avg_g / avg_l))
    return out


def realized_vol_ann(closes: list[float], period: int = 20) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    rets: list[float] = [0.0] * n
    for i in range(1, n):
        rets[i] = (closes[i] / closes[i - 1] - 1.0) if closes[i - 1] > 0 else 0.0
    for i in range(period, n):
        window = rets[i - period + 1 : i + 1]
        sd = statistics.stdev(window) if len(window) >= 2 else 0.0
        out[i] = sd * math.sqrt(252.0)
    return out


def trailing_return(closes: list[float], period: int) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    for i in range(period, n):
        if closes[i - period] > 0:
            out[i] = closes[i] / closes[i - period] - 1.0
    return out


@dataclass
class SimResult:
    label: str
    venue: str
    trades: list[Trade]
    daily_dates: list[date]
    daily_equity: list[float]
    mtm_max_dd: float
    mtm_sharpe: float
    cagr: float
    yearly_returns: dict[int, float]
    total_spread: float
    total_comm: float
    total_swap: float
    vetoes: Counter


def compute_mtm_stats(dates: list[date], eq: list[float], initial_balance: float) -> tuple[float, float, float, dict[int, float]]:
    peak = initial_balance
    max_dd = 0.0
    for e in eq:
        if e > peak:
            peak = e
        if peak > 0:
            max_dd = max(max_dd, (peak - e) / peak)
    rets = [(eq[i] / eq[i - 1] - 1.0) for i in range(1, len(eq)) if eq[i - 1] > 0]
    sr = (statistics.mean(rets) / statistics.stdev(rets) * math.sqrt(252.0)) if (len(rets) >= 20 and statistics.stdev(rets) > 0) else 0.0
    years = max(1e-6, (dates[-1] - dates[0]).days / 365.25) if len(dates) >= 2 else 1.0
    cagr = (eq[-1] / initial_balance) ** (1.0 / years) - 1.0 if eq and eq[-1] > 0 else -1.0

    # Yearly MTM returns
    by_yr: dict[int, list[float]] = defaultdict(list)
    for d, e in zip(dates, eq):
        by_yr[d.year].append(e)
    yr_rets: dict[int, float] = {}
    prev_end = initial_balance
    for yr in sorted(by_yr):
        end_e = by_yr[yr][-1]
        yr_rets[yr] = (end_e / prev_end - 1.0) if prev_end > 0 else 0.0
        prev_end = end_e
    return max_dd, sr, cagr, yr_rets


# --------------------------------------------------------------------------- #
# Engine 1: Alpaca Fractional-Share Cash ETF Portfolio (A1–A4)
# --------------------------------------------------------------------------- #

def simulate_alpaca_etf_rotation(
    label: str,
    bars_by_sym: dict[str, list[Candle]],
    common_dates: list[date],
    eval_start: date,
    target_weights_fn: Callable[[date, dict[str, dict[date, dict]]], dict[str, float]],
    rebalance_mode: str,  # 'monthly' | 'weekly'
    *,
    initial_balance_nzd: float,
    nzd_per_usd: float,
    cost_bps_per_side: float,
    use_kill_switch: bool = True,
) -> SimResult:
    """Strictly causal ETF rotation on Alpaca Cash (fractional shares, $0 comm, $0 swap).

    Charges spread/slippage ONLY on actual rebalance turnover (|target_shares - current_shares|),
    never fake-liquidating unchanged holdings. Emits exact monthly MTM P&L records for
    `validation/scoring.py` while enforcing D-010 KillSwitch on true daily MTM equity.
    """
    feats: dict[str, dict[date, dict]] = {}
    bar_map: dict[str, dict[date, Candle]] = {}
    for sym, bars in bars_by_sym.items():
        closes = [b.close for b in bars]
        s200 = sma(closes, 200)
        r63 = trailing_return(closes, 63)
        r126 = trailing_return(closes, 126)
        r252 = trailing_return(closes, 252)
        v20 = realized_vol_ann(closes, 20)
        fmap: dict[date, dict] = {}
        bmap: dict[date, Candle] = {}
        for i, b in enumerate(bars):
            d = b.timestamp.date()
            bmap[d] = b
            fmap[d] = {
                "close": b.close,
                "sma200": s200[i],
                "ret63": r63[i],
                "ret126": r126[i],
                "ret252": r252[i],
                "vol20": v20[i],
            }
        feats[sym] = fmap
        bar_map[sym] = bmap

    eval_dates = [d for d in common_dates if d >= eval_start]
    date_idx = {d: i for i, d in enumerate(common_dates)}

    rebal_exec_days: set[date] = set()
    for i, d in enumerate(eval_dates):
        if i == 0:
            rebal_exec_days.add(d)
            continue
        prev_d = eval_dates[i - 1]
        if rebalance_mode == "monthly" and (d.year, d.month) != (prev_d.year, prev_d.month):
            rebal_exec_days.add(d)
        elif rebalance_mode == "weekly" and d.isocalendar()[:2] != prev_d.isocalendar()[:2]:
            rebal_exec_days.add(d)

    cash_nzd = initial_balance_nzd
    shares_held: dict[str, float] = {}
    last_close: dict[str, float] = {}
    ks = KillSwitch(KillSwitchConfig(), initial_equity=initial_balance_nzd)
    vetoes: Counter = Counter()
    daily_eq: list[float] = []
    tot_spread = 0.0
    half_cost = cost_bps_per_side / 10_000.0

    def _px_open(sym: str, d: date) -> float:
        return bar_map[sym][d].open if d in bar_map[sym] else last_close[sym]

    def _px_close(sym: str, d: date) -> float:
        return bar_map[sym][d].close if d in bar_map[sym] else last_close[sym]

    for d in eval_dates:
        for sym in bar_map:
            if d in bar_map[sym]:
                last_close[sym] = bar_map[sym][d].close

        if d in rebal_exec_days:
            prev_day = common_dates[date_idx[d] - 1]
            eq_open = cash_nzd + sum(
                sh * _px_open(sym, d) * nzd_per_usd
                for sym, sh in shares_held.items()
            )
            kd = ks.evaluate(eq_open) if use_kill_switch else None

            if kd is not None and not kd.allow_new_entries:
                vetoes["kill_switch"] += 1
                target_w: dict[str, float] = {}
            else:
                raw_w = target_weights_fn(prev_day, feats)
                clean_w = {s: max(0.0, w) for s, w in raw_w.items() if w > 1e-4 and s in bar_map and d in bar_map[s]}
                w_sum = sum(clean_w.values())
                if w_sum > 1.0:
                    clean_w = {s: w / w_sum for s, w in clean_w.items()}
                scale = kd.size_factor if kd is not None else 1.0
                target_w = {s: (w if s == "SHY" else w * scale) for s, w in clean_w.items()}

            all_syms = sorted(set(shares_held.keys()) | set(target_w.keys()))
            target_shares: dict[str, float] = {}
            for sym in all_syms:
                w = target_w.get(sym, 0.0)
                px = _px_open(sym, d)
                target_shares[sym] = ((eq_open * w) / nzd_per_usd) / px if (w > 1e-6 and px > 0) else 0.0

            # Pass 1: Sell only excess shares
            for sym in all_syms:
                cur = shares_held.get(sym, 0.0)
                tgt = target_shares[sym]
                if cur - tgt > 1e-6 and d in bar_map[sym]:
                    sell_sh = cur - tgt
                    px = _px_open(sym, d)
                    fill = px * (1.0 - half_cost)
                    tot_spread += sell_sh * (px - fill) * nzd_per_usd
                    cash_nzd += sell_sh * fill * nzd_per_usd
                    if tgt <= 1e-6:
                        shares_held.pop(sym, None)
                    else:
                        shares_held[sym] = tgt

            # Pass 2: Buy only deficit shares (1x cash capped)
            for sym in all_syms:
                cur = shares_held.get(sym, 0.0)
                tgt = target_shares[sym]
                if tgt - cur > 1e-6 and d in bar_map[sym]:
                    buy_sh = tgt - cur
                    px = _px_open(sym, d)
                    fill = px * (1.0 + half_cost)
                    need_nzd = buy_sh * fill * nzd_per_usd
                    if need_nzd > cash_nzd:
                        buy_sh = max(0.0, (cash_nzd / nzd_per_usd) / fill)
                        need_nzd = buy_sh * fill * nzd_per_usd
                    if need_nzd >= 1.0:
                        tot_spread += buy_sh * (fill - px) * nzd_per_usd
                        cash_nzd -= need_nzd
                        shares_held[sym] = cur + buy_sh

        eq_today = cash_nzd + sum(
            sh * _px_close(sym, d) * nzd_per_usd
            for sym, sh in shares_held.items()
        )
        if use_kill_switch:
            ks.drawdown(eq_today)
        daily_eq.append(eq_today)

    # Exact monthly MTM P&L records for scoring.py (sum(net) == final_eq - initial_balance)
    trades: list[Trade] = []
    by_mo: dict[tuple[int, int], list[tuple[date, float]]] = defaultdict(list)
    for d, e in zip(eval_dates, daily_eq):
        by_mo[(d.year, d.month)].append((d, e))
    prev_eq = initial_balance_nzd
    for ym in sorted(by_mo):
        pts = by_mo[ym]
        d0, _ = pts[0]
        d1, e1 = pts[-1]
        mo_net = e1 - prev_eq
        prev_eq = e1
        trades.append(Trade(
            symbol="PORTFOLIO",
            strategy_id=label,
            direction=Direction.LONG,
            lots=1.0,
            entry_time=datetime(d0.year, d0.month, d0.day, 14, 30, tzinfo=timezone.utc),
            entry_mid=100.0,
            entry_fill=100.0,
            exit_time=datetime(d1.year, d1.month, d1.day, 20, 0, tzinfo=timezone.utc),
            exit_mid=100.0 + mo_net,
            exit_fill=100.0 + mo_net,
            stop_mid=90.0,
            target_mid=150.0,
            exit_reason="monthly_mtm",
            nights_held=[],
            gross=mo_net,
            spread=0.0,
            commission=0.0,
            swap=0.0,
            net=mo_net,
            entry_spread_pips=cost_bps_per_side,
            exit_spread_pips=cost_bps_per_side,
            initial_stop_mid=90.0,
        ))

    mtm_dd, mtm_sr, cagr, yr_rets = compute_mtm_stats(eval_dates, daily_eq, initial_balance_nzd)
    return SimResult(
        label=label,
        venue="Alpaca Cash",
        trades=trades,
        daily_dates=eval_dates,
        daily_equity=daily_eq,
        mtm_max_dd=mtm_dd,
        mtm_sharpe=mtm_sr,
        cagr=cagr,
        yearly_returns=yr_rets,
        total_spread=tot_spread,
        total_comm=0.0,
        total_swap=0.0,
        vetoes=vetoes,
    )


# --------------------------------------------------------------------------- #
# Engine 2: Head-to-Head 2–5 Day Equity Mean-Reversion (Alpaca vs BlackBull)
# --------------------------------------------------------------------------- #

def simulate_equity_mean_reversion(
    label: str,
    venue: str,  # 'alpaca' | 'blackbull'
    bars_by_sym: dict[str, list[Candle]],
    common_dates: list[date],
    eval_start: date,
    *,
    rsi_entry: float,
    max_positions: int = 5,
    max_hold_days: int = 7,
    position_weight: float = 0.20,
    initial_balance_nzd: float,
    nzd_per_usd: float,
    alpaca_bps_per_side: float,
    bb_spreads_usd: dict[str, float],
    bb_extra_slip_rt_usd: float,
    bb_comm_per_share_side: float = 0.01,
    bb_swap_long_pct_pa: float = -6.68,
) -> SimResult:
    """Connors RSI(2) uptrend pullback on 83 US equities — exact Alpaca vs BlackBull comparison."""
    feats: dict[str, dict[date, dict]] = {}
    bar_map: dict[str, dict[date, Candle]] = {}
    for sym, bars in bars_by_sym.items():
        closes = [b.close for b in bars]
        s200 = sma(closes, 200)
        s5 = sma(closes, 5)
        r2 = rsi_wilder(closes, 2)
        fmap: dict[date, dict] = {}
        bmap: dict[date, Candle] = {}
        for i, b in enumerate(bars):
            d = b.timestamp.date()
            bmap[d] = b
            fmap[d] = {"close": b.close, "sma200": s200[i], "sma5": s5[i], "rsi2": r2[i]}
        feats[sym] = fmap
        bar_map[sym] = bmap

    eval_dates = [d for d in common_dates if d >= eval_start]
    date_idx = {d: i for i, d in enumerate(common_dates)}

    is_bb = venue == "blackbull"
    balance_nzd = initial_balance_nzd  # realized balance (BlackBull) or cash+margin basis
    cash_nzd = initial_balance_nzd     # cash available (Alpaca 1x)
    positions: dict[str, dict] = {}
    ks = KillSwitch(KillSwitchConfig(), initial_equity=initial_balance_nzd)
    trades: list[Trade] = []
    vetoes: Counter = Counter()
    daily_eq: list[float] = []
    tot_spread = 0.0
    tot_comm = 0.0
    tot_swap = 0.0

    alpaca_half = alpaca_bps_per_side / 10_000.0

    def close_position(sym: str, d: date, reason: str) -> None:
        nonlocal balance_nzd, cash_nzd, tot_spread, tot_comm, tot_swap
        pos = positions.pop(sym)
        b = bar_map[sym][d]
        exit_mid = b.open
        shares = pos["shares"]
        gross_usd = (exit_mid - pos["entry_mid"]) * shares

        if is_bb:
            spr_usd = (bb_spreads_usd.get(sym, 0.05) + bb_extra_slip_rt_usd) * shares
            comm_usd = 2.0 * max(0.01, bb_comm_per_share_side * shares)
            swap_usd = pos["accrued_swap_usd"]
            entry_fill = pos["entry_mid"] + (bb_spreads_usd.get(sym, 0.05) + bb_extra_slip_rt_usd) / 2.0
            exit_fill = exit_mid - (bb_spreads_usd.get(sym, 0.05) + bb_extra_slip_rt_usd) / 2.0
        else:
            entry_fill = pos["entry_fill"]
            exit_fill = exit_mid * (1.0 - alpaca_half)
            spr_usd = (entry_fill - pos["entry_mid"] + exit_mid - exit_fill) * shares
            comm_usd = 0.0
            swap_usd = 0.0

        gross_nzd = gross_usd * nzd_per_usd
        spr_nzd = spr_usd * nzd_per_usd
        comm_nzd = comm_usd * nzd_per_usd
        swap_nzd = swap_usd * nzd_per_usd  # negative = cost
        net_nzd = gross_nzd - spr_nzd - comm_nzd + swap_nzd

        if is_bb:
            balance_nzd += net_nzd
        else:
            cash_nzd += (shares * exit_fill) * nzd_per_usd

        tot_spread += spr_nzd
        tot_comm += comm_nzd
        tot_swap += swap_nzd
        trades.append(Trade(
            symbol=sym,
            strategy_id=label,
            direction=Direction.LONG,
            lots=shares,
            entry_time=pos["entry_time"],
            entry_mid=pos["entry_mid"],
            entry_fill=entry_fill,
            exit_time=b.timestamp,
            exit_mid=exit_mid,
            exit_fill=exit_fill,
            stop_mid=pos["entry_mid"] * 0.90,
            target_mid=pos["entry_mid"] * 1.15,
            exit_reason=reason,
            nights_held=list(pos["nights"]),
            gross=gross_nzd,
            spread=spr_nzd,
            commission=comm_nzd,
            swap=swap_nzd,
            net=net_nzd,
            entry_spread_pips=0.0,
            exit_spread_pips=0.0,
            initial_stop_mid=pos["entry_mid"] * 0.90,
        ))

    last_close: dict[str, float] = {}

    for d in eval_dates:
        for sym in bar_map:
            if d in bar_map[sym]:
                last_close[sym] = bar_map[sym][d].close
        prev_day = common_dates[date_idx[d] - 1]

        # 1. Process exits decided on prev_day close -> execute at today's open
        for sym in list(positions.keys()):
            if d not in bar_map[sym]:
                continue
            pos = positions[sym]
            f = feats[sym].get(prev_day)
            pos["days_held"] += 1
            exit_sig = (f is not None and f["sma5"] is not None and f["close"] > f["sma5"])
            time_stop = pos["days_held"] >= max_hold_days
            if exit_sig:
                close_position(sym, d, "sma5_exit")
            elif time_stop:
                close_position(sym, d, "time_stop")

        # 2. Check KillSwitch on current MTM equity before new entries
        if is_bb:
            mtm_now = balance_nzd + sum(
                (((bar_map[s][d].open if d in bar_map[s] else last_close.get(s, p["entry_mid"])) - p["entry_mid"]) * p["shares"] + p["accrued_swap_usd"]) * nzd_per_usd
                for s, p in positions.items()
            )
        else:
            mtm_now = cash_nzd + sum(
                p["shares"] * (bar_map[s][d].open if d in bar_map[s] else last_close.get(s, p["entry_mid"])) * nzd_per_usd
                for s, p in positions.items()
            )
        kd = ks.evaluate(mtm_now)

        # 3. Scan strictly prior-day close for oversold uptrend pullbacks
        slots = max_positions - len(positions)
        if slots > 0:
            cands: list[tuple[float, str]] = []
            for sym in sorted(bars_by_sym):
                if sym in positions or d not in bar_map[sym]:
                    continue
                f = feats[sym].get(prev_day)
                if not f or f["sma200"] is None or f["rsi2"] is None:
                    continue
                if f["close"] >= 5.0 and f["close"] > f["sma200"] and f["rsi2"] < rsi_entry:
                    cands.append((f["rsi2"], sym))
            cands.sort(key=lambda x: (x[0], x[1]))  # deepest oversold first

            for _, sym in cands[:slots]:
                if not kd.allow_new_entries:
                    vetoes["kill_switch"] += 1
                    continue
                b = bar_map[sym][d]
                entry_mid = b.open
                alloc_nzd = mtm_now * position_weight * kd.size_factor

                if is_bb:
                    # Whole-share floor (1 share min), cap total notional <= 1x equity (apples-to-apples)
                    shares = float(int(math.floor((alloc_nzd / nzd_per_usd) / entry_mid)))
                    if shares < 1.0:
                        vetoes["sizing_refused"] += 1
                        continue
                    positions[sym] = {
                        "shares": shares,
                        "entry_mid": entry_mid,
                        "entry_fill": entry_mid,
                        "entry_time": b.timestamp,
                        "days_held": 0,
                        "accrued_swap_usd": 0.0,
                        "nights": [],
                    }
                else:
                    entry_fill = entry_mid * (1.0 + alpaca_half)
                    spend_nzd = min(alloc_nzd, cash_nzd)
                    if spend_nzd < 2.0:
                        vetoes["cash_exhausted"] += 1
                        continue
                    shares = (spend_nzd / nzd_per_usd) / entry_fill
                    cash_nzd -= shares * entry_fill * nzd_per_usd
                    positions[sym] = {
                        "shares": shares,
                        "entry_mid": entry_mid,
                        "entry_fill": entry_fill,
                        "entry_time": b.timestamp,
                        "days_held": 0,
                        "accrued_swap_usd": 0.0,
                        "nights": [],
                    }

        # 4. Accrue overnight BlackBull CFD financing (360-day basis, Friday x3 rollover)
        if is_bb:
            mult = 3 if d.weekday() == 4 else 1  # Friday triple swap on US equity CFDs
            for sym, pos in positions.items():
                if d in bar_map[sym]:
                    close_px = bar_map[sym][d].close
                    notional_usd = close_px * pos["shares"]
                    daily_swap_usd = (bb_swap_long_pct_pa / 100.0 / 360.0) * notional_usd * mult
                    pos["accrued_swap_usd"] += daily_swap_usd
                    pos["nights"].append(d)

        # 5. Daily MTM close equity
        if is_bb:
            eq_today = balance_nzd + sum(
                (((bar_map[s][d].close if d in bar_map[s] else last_close.get(s, p["entry_mid"])) - p["entry_mid"]) * p["shares"] + p["accrued_swap_usd"]) * nzd_per_usd
                for s, p in positions.items()
            )
        else:
            eq_today = cash_nzd + sum(
                p["shares"] * (bar_map[s][d].close if d in bar_map[s] else last_close.get(s, p["entry_mid"])) * nzd_per_usd
                for s, p in positions.items()
            )
        ks.drawdown(eq_today)
        daily_eq.append(eq_today)

    for sym in list(positions.keys()):
        if eval_dates[-1] in bar_map[sym]:
            close_position(sym, eval_dates[-1], "end_of_test")
    if not is_bb:
        daily_eq[-1] = cash_nzd
    else:
        daily_eq[-1] = balance_nzd

    mtm_dd, mtm_sr, cagr, yr_rets = compute_mtm_stats(eval_dates, daily_eq, initial_balance_nzd)
    return SimResult(
        label=label,
        venue="BlackBull CFD" if is_bb else "Alpaca Cash",
        trades=trades,
        daily_dates=eval_dates,
        daily_equity=daily_eq,
        mtm_max_dd=mtm_dd,
        mtm_sharpe=mtm_sr,
        cagr=cagr,
        yearly_returns=yr_rets,
        total_spread=tot_spread,
        total_comm=tot_comm,
        total_swap=tot_swap,
        vetoes=vetoes,
    )


# --------------------------------------------------------------------------- #
# Strategy weight functions for Option 1 (A1–A4)
# --------------------------------------------------------------------------- #

def weights_a1_gem(prev_day: date, feats: dict[str, dict[date, dict]]) -> dict[str, float]:
    """Antonacci Dual Momentum (GEM): SPY vs EFA vs SHY (12m), defensive IEF/SHY."""
    shy_r = (feats["SHY"].get(prev_day) or {}).get("ret252")
    spy_r = (feats["SPY"].get(prev_day) or {}).get("ret252")
    efa_r = (feats["EFA"].get(prev_day) or {}).get("ret252")
    ief_r = (feats["IEF"].get(prev_day) or {}).get("ret252")
    if None in (shy_r, spy_r, efa_r, ief_r):
        return {"SHY": 1.0}
    best_eq = ("SPY", spy_r) if spy_r >= efa_r else ("EFA", efa_r)
    if best_eq[1] > shy_r:
        return {best_eq[0]: 1.0}
    return {"IEF": 1.0} if ief_r > shy_r else {"SHY": 1.0}


def weights_a2_vol_target_trend(prev_day: date, feats: dict[str, dict[date, dict]]) -> dict[str, float]:
    """10-ETF Cross-Asset Trend (Close > SMA200 & 12m > SHY), inv-vol scaled to 7% target vol, rest SHY."""
    risky = ["SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ"]
    shy_r = (feats["SHY"].get(prev_day) or {}).get("ret252")
    if shy_r is None:
        return {"SHY": 1.0}
    active: list[tuple[str, float]] = []
    for sym in risky:
        f = feats[sym].get(prev_day)
        if not f or f["sma200"] is None or f["ret252"] is None or f["vol20"] is None or f["vol20"] <= 0.02:
            continue
        if f["close"] > f["sma200"] and f["ret252"] > shy_r:
            active.append((sym, f["vol20"]))
    if not active:
        return {"SHY": 1.0}
    # Target 7% annualised portfolio vol assuming conservative avg correlation ~0.35
    target_vol = 0.07
    n_act = len(active)
    per_sleeve_vol = target_vol / math.sqrt(n_act + n_act * (n_act - 1) * 0.35)
    out: dict[str, float] = {}
    for sym, v in active:
        out[sym] = min(0.25, per_sleeve_vol / v)
    tot = sum(out.values())
    if tot > 1.0:
        out = {s: w / tot for s, w in out.items()}
    else:
        out["SHY"] = 1.0 - tot
    return out


def weights_a3_top3_mom(prev_day: date, feats: dict[str, dict[date, dict]]) -> dict[str, float]:
    """Cross-Asset Top-3 Dual Momentum (6m > SHY), inverse-vol scaled to 8% target vol, rest SHY."""
    risky = ["SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ"]
    shy_r = (feats["SHY"].get(prev_day) or {}).get("ret126")
    if shy_r is None:
        return {"SHY": 1.0}
    ranked: list[tuple[float, str, float]] = []
    for sym in risky:
        f = feats[sym].get(prev_day)
        if not f or f["ret126"] is None or f["vol20"] is None or f["vol20"] <= 0.02:
            continue
        if f["ret126"] > shy_r:
            ranked.append((f["ret126"], sym, f["vol20"]))
    ranked.sort(reverse=True)
    top = ranked[:3]
    if not top:
        return {"SHY": 1.0}
    n_top = len(top)
    per_sleeve_vol = 0.08 / math.sqrt(n_top + n_top * (n_top - 1) * 0.35)
    out: dict[str, float] = {}
    for _, sym, v in top:
        out[sym] = min(0.35, per_sleeve_vol / v)
    tot = sum(out.values())
    if tot > 1.0:
        out = {s: w / tot for s, w in out.items()}
    else:
        out["SHY"] = 1.0 - tot
    return out


def weights_a4_weekly_macro_rp(prev_day: date, feats: dict[str, dict[date, dict]]) -> dict[str, float]:
    """Weekly 5-Sleeve Orthogonal Macro Risk-Parity Trend (SPY/TLT/GLD/DBC/UUP + SHY), 7% target vol."""
    sleeves = ["SPY", "TLT", "GLD", "DBC", "UUP"]
    shy_r63 = (feats["SHY"].get(prev_day) or {}).get("ret63")
    shy_r126 = (feats["SHY"].get(prev_day) or {}).get("ret126")
    if shy_r63 is None or shy_r126 is None:
        return {"SHY": 1.0}
    active: list[tuple[str, float]] = []
    for sym in sleeves:
        f = feats[sym].get(prev_day)
        if not f or f["ret63"] is None or f["ret126"] is None or f["vol20"] is None or f["vol20"] <= 0.02:
            continue
        if f["ret63"] > shy_r63 and f["ret126"] > shy_r126:
            active.append((sym, f["vol20"]))
    if not active:
        return {"SHY": 1.0}
    n_act = len(active)
    per_sleeve_vol = 0.07 / math.sqrt(n_act + n_act * (n_act - 1) * 0.35)
    out: dict[str, float] = {}
    for sym, v in active:
        out[sym] = min(0.35, per_sleeve_vol / v)
    tot = sum(out.values())
    if tot > 1.0:
        out = {s: w / tot for s, w in out.items()}
    else:
        out["SHY"] = 1.0 - tot
    return out


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #

def run_suite(
    title: str,
    etf_bars: dict[str, list[Candle]],
    eq_bars: dict[str, list[Candle]],
    common_dates: list[date],
    eval_start: date,
    *,
    balance_nzd: float,
    nzd_per_usd: float,
    etf_bps_side: float,
    alpaca_eq_bps_side: float,
    bb_spreads_usd: dict[str, float],
    bb_extra_slip_rt_usd: float,
) -> None:
    print("=" * 112)
    print(title)
    print(
        f"  eval={eval_start}..{common_dates[-1]}  balance={balance_nzd:,.0f} NZD  "
        f"Alpaca cost={etf_bps_side:.0f}bps/s ETF / {alpaca_eq_bps_side:.0f}bps/s stock ($0 comm, $0 swap)  "
        f"BlackBull=+${bb_extra_slip_rt_usd:.2f}/sh slip + $0.01/sh/s + -6.68%/yr swap"
    )
    print("=" * 112)

    results: list[SimResult] = [
        simulate_alpaca_etf_rotation(
            "A1 [Alpaca] Antonacci Dual Momentum (GEM)",
            etf_bars, common_dates, eval_start, weights_a1_gem, "monthly",
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=etf_bps_side,
        ),
        simulate_alpaca_etf_rotation(
            "A2 [Alpaca] 10-ETF Vol-Target Trend (7%v+SHY)",
            etf_bars, common_dates, eval_start, weights_a2_vol_target_trend, "monthly",
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=etf_bps_side,
        ),
        simulate_alpaca_etf_rotation(
            "A3 [Alpaca] 10-ETF Top-3 6m Mom (8%v+SHY)",
            etf_bars, common_dates, eval_start, weights_a3_top3_mom, "monthly",
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=etf_bps_side,
        ),
        simulate_alpaca_etf_rotation(
            "A4 [Alpaca] Weekly 5-Macro Risk-Parity Trend",
            etf_bars, common_dates, eval_start, weights_a4_weekly_macro_rp, "weekly",
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=etf_bps_side,
        ),
        simulate_equity_mean_reversion(
            "B1 [Alpaca] Connors RSI(2)<10 Pullback (83 eq)",
            "alpaca", eq_bars, common_dates, eval_start,
            rsi_entry=10.0, max_positions=5, max_hold_days=7, position_weight=0.20,
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd,
            alpaca_bps_per_side=alpaca_eq_bps_side,
            bb_spreads_usd=bb_spreads_usd, bb_extra_slip_rt_usd=bb_extra_slip_rt_usd,
        ),
        simulate_equity_mean_reversion(
            "B2 [BlackBull] Connors RSI(2)<10 Pullback (83 eq)",
            "blackbull", eq_bars, common_dates, eval_start,
            rsi_entry=10.0, max_positions=5, max_hold_days=7, position_weight=0.20,
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd,
            alpaca_bps_per_side=alpaca_eq_bps_side,
            bb_spreads_usd=bb_spreads_usd, bb_extra_slip_rt_usd=bb_extra_slip_rt_usd,
        ),
        simulate_equity_mean_reversion(
            "B3 [Alpaca] Connors RSI(2)<5 Deep Pullback (50%cap)",
            "alpaca", eq_bars, common_dates, eval_start,
            rsi_entry=5.0, max_positions=5, max_hold_days=7, position_weight=0.10,
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd,
            alpaca_bps_per_side=alpaca_eq_bps_side,
            bb_spreads_usd=bb_spreads_usd, bb_extra_slip_rt_usd=bb_extra_slip_rt_usd,
        ),
        simulate_equity_mean_reversion(
            "B4 [BlackBull] Connors RSI(2)<5 Deep Pullback (50%cap)",
            "blackbull", eq_bars, common_dates, eval_start,
            rsi_entry=5.0, max_positions=5, max_hold_days=7, position_weight=0.10,
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd,
            alpaca_bps_per_side=alpaca_eq_bps_side,
            bb_spreads_usd=bb_spreads_usd, bb_extra_slip_rt_usd=bb_extra_slip_rt_usd,
        ),
    ]

    # Reference passive benchmarks (NOT included in n_trials; no KillSwitch on buy-and-hold)
    spy_bench = simulate_alpaca_etf_rotation(
        "REF: Buy & Hold SPY (100% unhedged)",
        etf_bars, common_dates, eval_start, lambda d, f: {"SPY": 1.0}, "monthly",
        initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=0.0,
        use_kill_switch=False,
    )
    shy_bench = simulate_alpaca_etf_rotation(
        "REF: Buy & Hold SHY (1-3y T-Bills)",
        etf_bars, common_dates, eval_start, lambda d, f: {"SHY": 1.0}, "monthly",
        initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=0.0,
        use_kill_switch=False,
    )
    print(f"  BENCHMARKS (not in n_trials):")
    for ref in (spy_bench, shy_bench):
        yrs = " ".join(f"{y}:{r*100:+.1f}%" for y, r in sorted(ref.yearly_returns.items()))
        print(f"    {ref.label:<38} CAGR={ref.cagr*100:+6.2f}%  MTM_DD={ref.mtm_max_dd*100:5.1f}%  MTM_SR={ref.mtm_sharpe:+.2f}  [{yrs}]")

    first = [
        score_candidate(r.label, r.trades, balance_nzd, recent_years=5.0, n_trials=len(results))
        for r in results
    ]
    tvar = variance_of_trial_sharpes(first)
    print(f"\n  n_trials={len(results)}  trial_variance={tvar:.5f}  (non-zero => DSR deflation LIVE)\n")

    passed = 0
    for r in results:
        sc = score_candidate(
            r.label, r.trades, balance_nzd, recent_years=5.0,
            n_trials=len(results), variance_of_sharpe=tvar,
        )
        # ALSO enforce true daily MTM DD < 10% (cannot hide open drawdown behind closed trades!)
        true_pass = sc.passes and (r.mtm_max_dd < 0.10)
        if true_pass:
            passed += 1
        yrs = " ".join(f"{y}:{v*100:+.1f}%" for y, v in sorted(r.yearly_returns.items()))
        calmar = (r.cagr / r.mtm_max_dd) if r.mtm_max_dd > 1e-6 else 0.0
        print(sc.report())
        print(
            f"    daily MTM : CAGR={r.cagr*100:+6.2f}%  MTM_DD={r.mtm_max_dd*100:5.2f}%  "
            f"MTM_SR={r.mtm_sharpe:+.2f}  Calmar={calmar:+.2f}  endEq={r.daily_equity[-1]:,.1f} NZD"
        )
        print(
            f"    costs/yr  : spread={r.total_spread:.1f}  comm={r.total_comm:.1f}  "
            f"swap={r.total_swap:+.1f}  vetoes={dict(r.vetoes)}"
        )
        print(f"    by year   : {yrs}")
        print(
            f"    PASSES ALL 5 GATES + MTM DD<10%? {true_pass} "
            f"(scoring.passes={sc.passes}, MTM_DD={r.mtm_max_dd:.2%})\n"
        )

    print(f"  SUMMARY: {passed} of {len(results)} PASS all 5 gates + daily MTM DD < 10%.\n")


def main() -> int:
    if not D1_TR_CACHE_PATH.exists():
        raise RuntimeError("Missing D1 cache. Run scripts/fetch_alpaca_d1_total_return.py first.")
    raw_rec = json.loads(US_RECORDS_PATH.read_text(encoding="utf-8"))
    nzd_per_usd = FxRates("NZD", raw_rec["fx_rates"]).convert(1.0, "USD")
    bb_spreads = {
        sym: float(rec.get("spotSpreadUsd") or 0.05)
        for sym, rec in raw_rec["symbols"].items()
    }

    etf_bars: dict[str, list[Candle]] = {}
    eq_bars: dict[str, list[Candle]] = {}
    with OHLCVCache(D1_TR_CACHE_PATH) as cache:
        for sym in MACRO_ETFS:
            b = cache.read(sym, Timeframe.D1)
            if len(b) >= 500:
                etf_bars[sym] = b
        for sym in US_BASKET:
            b = cache.read(sym, Timeframe.D1)
            if len(b) >= 500:
                eq_bars[sym] = b

    # Common trading calendar from SPY
    common_dates = sorted({b.timestamp.date() for b in etf_bars["SPY"] if b.timestamp.date() >= date(2020, 7, 27)})
    eval_start = date(2021, 8, 2)  # strictly after 252 trading days warmup (~12m momentum + 200d SMA)

    print(f"Loaded {len(etf_bars)} macro ETFs + {len(eq_bars)} US equities; common calendar={common_dates[0]}..{common_dates[-1]} ({len(common_dates)}d), eval={eval_start}..{common_dates[-1]}\n")

    run_suite(
        "SUITE 1 — BASE REALISTIC COSTS (3,400 NZD, Alpaca 5/10bps vs BlackBull measured+$0.02 slip + swap)",
        etf_bars, eq_bars, common_dates, eval_start,
        balance_nzd=3400.0, nzd_per_usd=nzd_per_usd,
        etf_bps_side=5.0, alpaca_eq_bps_side=10.0,
        bb_spreads_usd=bb_spreads, bb_extra_slip_rt_usd=0.02,
    )

    run_suite(
        "SUITE 2 — 2x EXECUTION COST STRESS (3,400 NZD, Alpaca 10/20bps vs BlackBull measured+$0.06 slip + swap)",
        etf_bars, eq_bars, common_dates, eval_start,
        balance_nzd=3400.0, nzd_per_usd=nzd_per_usd,
        etf_bps_side=10.0, alpaca_eq_bps_side=20.0,
        bb_spreads_usd=bb_spreads, bb_extra_slip_rt_usd=0.06,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
