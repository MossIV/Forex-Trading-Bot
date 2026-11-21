"""Path A Empirical Study: 5-Minute 'Stocks in Play' Opening Range Breakout on BlackBull US Equities.

Tests Zarattini, Barbon & Aziz (2024, SSRN 4729284) on real BlackBull cTrader M5 + D1 bars
across our pre-declared 83-stock cross-sector US equity basket (`data/cache/us_equities.sqlite`),
using BlackBull's exact measured cost card (`$0.01/share/side`, `$0.01` min commission, measured
spreads, real `1:5` equity CFD leverage, `$0.00` overnight swap since flat at 15:55 NY).

Runs strictly offline from the local cache with:
  - Strict zero look-ahead: daily Stocks-in-Play ranking at 09:35 NY uses ONLY prior-day D1
    history (< D) and the completed 09:30–09:35 NY opening bar.
  - Time-interleaved M5 intraday portfolio replay sharing one account balance, one D-010
    KillSwitch (10% soft / 15% hard), and one live intraday margin ceiling (1:5 leverage).
  - Pessimistic execution: gap-through fills at the worse bar open; intrabar ambiguity
    resolves to the stop; whole-share floor sizing (min 1 share, never rounded up).
  - All 5 acceptance gates (`validation/scoring.py`, D-070 5.07%/yr hurdle, live two-pass DSR)
    + full TradeDiagnostics & PortfolioDiagnostics (including true intraday MTM DD).
  - Explicit 09:30 opening-bell slippage stress tests (+$0.00, +$0.04, +$0.10/share RT).

    .venv/Scripts/python.exe scripts/us_equities_orb_study.py
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import Trade  # noqa: E402
from core.contracts import Candle, Direction, Timeframe  # noqa: E402
from costs.model import CostModel, FxRates  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import OHLCVCache  # noqa: E402
from risk.killswitch import KillSwitch, KillSwitchConfig  # noqa: E402
from scripts.fetch_us_equities_m5 import (  # noqa: E402
    US_BASKET,
    US_CACHE_PATH,
    US_RECORDS_PATH,
)
from strategies.indicators import atr  # noqa: E402
from validation.diagnostics import (  # noqa: E402
    compute_portfolio_diagnostics,
    compute_trade_diagnostics,
)
from validation.scoring import score_candidate, variance_of_trial_sharpes  # noqa: E402

NY = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class OrbVariant:
    label: str
    ranker: str                # 'rvol' | 'gap_rvol' | 'rel_range' | 'unfiltered'
    top_k: int = 5
    min_rvol: float = 1.5
    min_gap_atr: float = 0.0
    stop_mode: str = "or"      # 'or' | 'atr10'
    tp_r: float | None = None
    long_only: bool = False


@dataclass
class StockDayPrecomp:
    symbol: str
    or_bar: Candle
    session_bars: list[Candle]    # strictly > 09:30 up to <= 15:55 NY
    prev_close: float
    d1_atr14: float
    rvol: float
    gap_atr: float
    rel_range: float


def load_us_equity_data(
    *,
    cache_path: Path = US_CACHE_PATH,
    records_path: Path = US_RECORDS_PATH,
    universe: str = "broad",
):
    if not records_path.exists() or not cache_path.exists():
        raise RuntimeError(
            f"US equity cache ({cache_path}) or records ({records_path}) missing. "
            "Run `.venv/Scripts/python.exe scripts/fetch_us_equities_m5.py` first."
        )
    raw = json.loads(records_path.read_text(encoding="utf-8"))
    all_records: dict[str, dict] = raw["symbols"]
    if universe == "core":
        allowed = set(US_BASKET)
        records = {k: v for k, v in all_records.items() if k in allowed}
    else:
        records = dict(all_records)
    fx_rates: dict[str, float] = raw["fx_rates"]
    fx = FxRates("NZD", fx_rates)

    sym_costs: dict[str, SymbolCosts] = {}
    spreads_usd: dict[str, float] = {}
    leverages: dict[str, float] = {}
    measured_spread_count = 0
    defaulted_spread_syms: list[str] = []
    for sym, rec in records.items():
        # Ensure pip_size works cleanly with CostModel
        sym_costs[sym] = SymbolCosts.from_symbol_record(rec)
        raw_spr = rec.get("spotSpreadUsd")
        if raw_spr is not None and float(raw_spr) > 0:
            spreads_usd[sym] = float(raw_spr)
            measured_spread_count += 1
        else:
            spreads_usd[sym] = 0.05
            defaulted_spread_syms.append(sym)
        leverages[sym] = min(20.0, float(rec.get("symbolLeverage") or 5.0))

    spread_pips = {
        s: spreads_usd[s] / sym_costs[s].pip_size for s in sym_costs
    }
    model = CostModel(sym_costs, "demo_measured", fx, spread_override=spread_pips)

    m5_by_sym: dict[str, list[Candle]] = {}
    d1_by_sym: dict[str, list[Candle]] = {}
    with OHLCVCache(cache_path) as cache:
        for sym in sorted(records):
            m5 = cache.read(sym, Timeframe.M5)
            d1 = cache.read(sym, Timeframe.D1)
            if len(m5) >= 1000 and len(d1) >= 30:
                m5_by_sym[sym] = m5
                d1_by_sym[sym] = d1

    spread_meta = {
        "records_total": len(records),
        "measured": measured_spread_count,
        "defaulted": sorted(defaulted_spread_syms),
        "median_measured_usd": statistics.median(
            [spreads_usd[s] for s in spreads_usd if s not in defaulted_spread_syms]
        ) if measured_spread_count else 0.0,
    }
    return model, spreads_usd, leverages, m5_by_sym, d1_by_sym, spread_meta


def precompute_days(
    m5_by_sym: dict[str, list[Candle]],
    d1_by_sym: dict[str, list[Candle]],
) -> dict[date, list[StockDayPrecomp]]:
    """Build strictly causal per-day Stocks-in-Play features at 09:35 NY for every stock."""
    by_day: dict[date, list[StockDayPrecomp]] = defaultdict(list)

    for sym, m5_bars in m5_by_sym.items():
        d1_bars = d1_by_sym[sym]
        # D1 ATR(14) and prev_close indexed strictly by PRIOR day
        d1_atrs = atr(
            [b.high for b in d1_bars],
            [b.low for b in d1_bars],
            [b.close for b in d1_bars],
            14,
        )
        # cTrader D1 bars open at 17:00 NY (21:00/22:00 UTC) on calendar day D-1 and
        # CLOSE 24 hours later at 17:00 NY on day D. Using the D1 bar's NY open date
        # would leak today's own close into 09:30 NY! Instead, require the bar's exact
        # UTC close timestamp (open + 24h) to be strictly <= or_bar.timestamp.
        d1_sorted = [
            (d1_bars[i].timestamp + timedelta(days=1), d1_bars[i].close, float(d1_atrs[i]))
            for i in range(len(d1_bars))
            if d1_atrs[i] is not None and d1_atrs[i] > 0
        ]

        # Group M5 bars by NY local date
        sym_days: dict[date, list[tuple[datetime, Candle]]] = defaultdict(list)
        for b in m5_bars:
            lt = b.timestamp.astimezone(NY)
            if (9, 30) <= (lt.hour, lt.minute) <= (15, 55):
                sym_days[lt.date()].append((lt, b))

        trail_vols: list[float] = []
        trail_ranges: list[float] = []
        d1_ptr = 0

        for day in sorted(sym_days):
            day_bars = sym_days[day]
            # Find exact 09:30 NY opening bar first so we have its exact UTC timestamp
            or_idx = None
            for idx, (lt, b) in enumerate(day_bars):
                if lt.hour == 9 and lt.minute == 30:
                    or_idx = idx
                    break
            if or_idx is None:
                continue
            _, or_bar = day_bars[or_idx]
            sess = [b for _, b in day_bars[or_idx + 1:]]

            # Advance d1_ptr so d1_sorted[d1_ptr - 1] is the latest D1 bar whose close
            # timestamp is strictly <= or_bar.timestamp (zero look-ahead across DST).
            while d1_ptr < len(d1_sorted) and d1_sorted[d1_ptr][0] <= or_bar.timestamp:
                d1_ptr += 1
            if d1_ptr == 0:
                continue
            d1_close_ts, prev_close, prev_atr = d1_sorted[d1_ptr - 1]
            assert d1_close_ts <= or_bar.timestamp, (
                f"Look-ahead violation on {sym} {day}: D1 close {d1_close_ts} > OR {or_bar.timestamp}"
            )

            # Compute causal relative metrics from strictly PRIOR 14 days
            if len(trail_vols) >= 14 and len(sess) >= 6:
                avg_v = sum(trail_vols[-14:]) / 14.0
                avg_r = sum(trail_ranges[-14:]) / 14.0
                rvol = (or_bar.volume / avg_v) if avg_v > 0 else 0.0
                rel_range = ((or_bar.high - or_bar.low) / avg_r) if avg_r > 0 else 0.0
                gap_atr = abs(or_bar.open - prev_close) / prev_atr if prev_atr > 0 else 0.0

                if or_bar.close >= 5.0 and prev_atr >= 0.50:
                    by_day[day].append(StockDayPrecomp(
                        symbol=sym,
                        or_bar=or_bar,
                        session_bars=sess,
                        prev_close=prev_close,
                        d1_atr14=prev_atr,
                        rvol=rvol,
                        gap_atr=gap_atr,
                        rel_range=rel_range,
                    ))

            trail_vols.append(or_bar.volume)
            trail_ranges.append(or_bar.high - or_bar.low)

    return by_day


def run_orb_portfolio(
    variant: OrbVariant,
    by_day: dict[date, list[StockDayPrecomp]],
    model: CostModel,
    spreads_usd: dict[str, float],
    leverages: dict[str, float],
    *,
    initial_balance: float,
    risk_fraction: float,
    max_margin_fraction: float,
    slippage_rt_usd: float,
) -> tuple[list[Trade], Counter, dict[str, float]]:
    """Chronological day-by-day, bar-by-bar interleaved 5m ORB replay with KillSwitch + margin."""
    nzd_per_usd = model.fx.convert(1.0, "USD")
    balance = initial_balance
    ks = KillSwitch(KillSwitchConfig(), initial_equity=initial_balance)
    trades: list[Trade] = []
    vetoes: Counter = Counter()

    peak_mtm_close = initial_balance
    peak_mtm_worst = initial_balance
    max_mtm_close_dd = 0.0
    max_mtm_worst_dd = 0.0
    peak_margin_pct = 0.0
    active_days = 0
    total_days = len(by_day)

    for day in sorted(by_day):
        candidates = by_day[day]
        # 1. Filter & rank Stocks in Play at 09:35 NY (strictly causal)
        eligible: list[tuple[float, StockDayPrecomp, Direction]] = []
        for item in candidates:
            ob = item.or_bar
            if ob.close > ob.open:
                direction = Direction.LONG
            elif ob.close < ob.open:
                if variant.long_only:
                    continue
                direction = Direction.SHORT
            else:
                continue

            if variant.ranker == "rvol":
                if item.rvol < variant.min_rvol:
                    continue
                score = item.rvol
            elif variant.ranker == "gap_rvol":
                if item.gap_atr < variant.min_gap_atr or item.rvol < variant.min_rvol:
                    continue
                score = item.gap_atr * math.sqrt(max(item.rvol, 0.1))
            elif variant.ranker == "rel_range":
                if item.rel_range < 1.5:
                    continue
                score = item.rel_range
            elif variant.ranker == "unfiltered":
                # Deterministic alphabetical baseline with NO catalyst filter
                score = 0.0
            else:
                raise ValueError(f"unknown ranker {variant.ranker}")
            eligible.append((score, item, direction))

        if variant.ranker == "unfiltered":
            eligible.sort(key=lambda x: x[1].symbol)
        else:
            eligible.sort(key=lambda x: (-x[0], x[1].symbol))

        selected = eligible[: variant.top_k]
        if not selected:
            continue

        # 2. Time-interleaved M5 walk from 09:35 to 15:55 NY across selected stocks
        bar_maps = {item.symbol: {b.timestamp: b for b in item.session_bars} for _, item, _ in selected}
        timeline = sorted({b.timestamp for _, item, _ in selected for b in item.session_bars})
        if not timeline:
            continue
        close_ts = timeline[-1]

        open_pos: dict[str, dict] = {}
        traded_today: set[str] = set()
        used_margin_nzd = 0.0
        trades_before_day = len(trades)

        def close_pos(sym: str, exit_mid: float, exit_bar: Candle, reason: str) -> None:
            nonlocal balance, used_margin_nzd
            pos = open_pos.pop(sym)
            used_margin_nzd = max(0.0, used_margin_nzd - pos["margin_nzd"])
            shares = pos["shares"]
            is_long = pos["direction"] is Direction.LONG
            sign = 1.0 if is_long else -1.0
            spr_usd = spreads_usd[sym] + slippage_rt_usd
            sc = model.symbols[sym]
            gross_usd = (exit_mid - pos["entry_mid"]) * sign * shares
            spread_usd_cost = spr_usd * shares
            # Exact BlackBull commission: per side max(min_comm, rate * shares), x2
            per_side_comm = max(
                sc.precise_min_commission / 1e8,
                sc.commission_for(float(shares), pos["entry_mid"] * shares),
            )
            comm_usd = 2.0 * per_side_comm
            gross_nzd = gross_usd * nzd_per_usd
            spread_nzd = spread_usd_cost * nzd_per_usd
            comm_nzd = comm_usd * nzd_per_usd
            net_nzd = gross_nzd - spread_nzd - comm_nzd
            balance += net_nzd
            ks.drawdown(balance)
            half_spr = spr_usd / 2.0
            trades.append(Trade(
                symbol=sym,
                strategy_id=variant.label,
                direction=pos["direction"],
                lots=float(shares),
                entry_time=pos["entry_time"],
                entry_mid=pos["entry_mid"],
                entry_fill=pos["entry_mid"] + half_spr if is_long else pos["entry_mid"] - half_spr,
                exit_time=exit_bar.timestamp,
                exit_mid=exit_mid,
                exit_fill=exit_mid - half_spr if is_long else exit_mid + half_spr,
                stop_mid=pos["stop_mid"],
                target_mid=pos["target_mid"],
                exit_reason=reason,
                nights_held=[],
                gross=gross_nzd,
                spread=spread_nzd,
                commission=comm_nzd,
                swap=0.0,
                net=net_nzd,
                entry_spread_pips=spr_usd / sc.pip_size,
                exit_spread_pips=spr_usd / sc.pip_size,
                initial_stop_mid=pos["stop_mid"],
            ))

        for ts in timeline:
            # Pass 1: manage open positions (stops / targets / 15:55 flat close)
            for sym in list(open_pos.keys()):
                b = bar_maps[sym].get(ts)
                if b is None:
                    continue
                pos = open_pos[sym]
                is_long = pos["direction"] is Direction.LONG
                hit_stop = (b.low <= pos["stop_mid"]) if is_long else (b.high >= pos["stop_mid"])
                hit_tp = (
                    (b.high >= pos["target_mid"]) if is_long else (b.low <= pos["target_mid"])
                ) if pos["has_tp"] else False
                if hit_stop:
                    close_pos(sym, pos["stop_mid"], b, "stop")
                elif hit_tp:
                    close_pos(sym, pos["target_mid"], b, "target")
                elif ts == close_ts:
                    close_pos(sym, b.open, b, "eod_close")

            if ts == close_ts:
                # Flatten anything whose last bar wasn't exactly close_ts
                for sym in list(open_pos.keys()):
                    last_b = [item.session_bars[-1] for _, item, _ in selected if item.symbol == sym][0]
                    close_pos(sym, last_b.close, last_b, "eod_close")
                # Record end-of-day flat equity
                if balance > peak_mtm_close:
                    peak_mtm_close = balance
                if balance > peak_mtm_worst:
                    peak_mtm_worst = balance
                dd_flat = (peak_mtm_close - balance) / peak_mtm_close if peak_mtm_close > 0 else 0.0
                if dd_flat > max_mtm_close_dd:
                    max_mtm_close_dd = dd_flat
                dd_w = (peak_mtm_worst - balance) / peak_mtm_worst if peak_mtm_worst > 0 else 0.0
                if dd_w > max_mtm_worst_dd:
                    max_mtm_worst_dd = dd_w
                break

            # Pass 2: check breakout triggers on unselected-yet stocks
            for _, item, direction in selected:
                sym = item.symbol
                if sym in open_pos or sym in traded_today:
                    continue
                b = bar_maps[sym].get(ts)
                if b is None:
                    continue
                ob = item.or_bar
                is_long = direction is Direction.LONG
                triggered = (b.high > ob.high) if is_long else (b.low < ob.low)
                if not triggered:
                    continue

                traded_today.add(sym)  # max 1 attempt per stock per day
                # KillSwitch check
                kd = ks.evaluate(balance)
                if not kd.allow_new_entries:
                    vetoes["kill_switch"] += 1
                    continue

                entry_mid = max(b.open, ob.high) if is_long else min(b.open, ob.low)
                if variant.stop_mode == "atr10":
                    dist = 0.10 * item.d1_atr14
                    stop_mid = (entry_mid - dist) if is_long else (entry_mid + dist)
                else:
                    stop_mid = ob.low if is_long else ob.high

                stop_dist = abs(entry_mid - stop_mid)
                eff_spr = spreads_usd[sym] + slippage_rt_usd
                if stop_dist <= eff_spr:
                    vetoes["stop_too_tight"] += 1
                    continue

                # Whole-share risk sizing (scaled by KillSwitch caution factor)
                risk_nzd = balance * risk_fraction * kd.size_factor
                loss_per_share_nzd = stop_dist * nzd_per_usd
                shares = int(math.floor(risk_nzd / loss_per_share_nzd))
                if shares < 1:
                    vetoes["sizing_refused"] += 1
                    continue

                # Margin check at real symbol leverage (1:5 regular US equities)
                lev = leverages[sym]
                margin_per_share_nzd = (entry_mid * nzd_per_usd) / lev
                free_margin_budget = balance * max_margin_fraction - used_margin_nzd
                if shares * margin_per_share_nzd > free_margin_budget:
                    capped = int(math.floor(free_margin_budget / margin_per_share_nzd))
                    if capped < 1:
                        vetoes["margin_exceeded"] += 1
                        continue
                    shares = capped

                has_tp = variant.tp_r is not None
                if has_tp:
                    target_mid = (
                        entry_mid + variant.tp_r * stop_dist
                        if is_long else entry_mid - variant.tp_r * stop_dist
                    )
                else:
                    target_mid = entry_mid + 20.0 * stop_dist if is_long else max(0.01, entry_mid - 20.0 * stop_dist)

                pos_margin = shares * margin_per_share_nzd
                used_margin_nzd += pos_margin
                if balance > 0:
                    peak_margin_pct = max(peak_margin_pct, used_margin_nzd / balance)
                open_pos[sym] = {
                    "direction": direction,
                    "shares": shares,
                    "entry_time": b.timestamp,
                    "entry_mid": entry_mid,
                    "stop_mid": stop_mid,
                    "target_mid": target_mid,
                    "has_tp": has_tp,
                    "margin_nzd": pos_margin,
                }

                # Pessimistic same-bar stop check on entry candle
                same_bar_stop = (b.low <= stop_mid) if is_long else (b.high >= stop_mid)
                if same_bar_stop:
                    close_pos(sym, stop_mid, b, "stop")

            # Pass 3: true bar-by-bar intraday MTM equity tracking
            if open_pos:
                unreal_close = 0.0
                unreal_worst = 0.0
                for sym, pos in open_pos.items():
                    b = bar_maps[sym].get(ts)
                    if b is None:
                        continue
                    is_long = pos["direction"] is Direction.LONG
                    sign = 1.0 if is_long else -1.0
                    spr_usd = spreads_usd[sym] + slippage_rt_usd
                    unreal_close += ((b.close - pos["entry_mid"]) * sign - spr_usd) * pos["shares"] * nzd_per_usd
                    worst_px = max(b.low, pos["stop_mid"]) if is_long else min(b.high, pos["stop_mid"])
                    unreal_worst += ((worst_px - pos["entry_mid"]) * sign - spr_usd) * pos["shares"] * nzd_per_usd
                eq_close = balance + unreal_close
                eq_worst = balance + unreal_worst
            else:
                eq_close = balance
                eq_worst = balance

            if eq_close > peak_mtm_close:
                peak_mtm_close = eq_close
            if eq_close > peak_mtm_worst:
                peak_mtm_worst = eq_close
            if peak_mtm_close > 0:
                max_mtm_close_dd = max(max_mtm_close_dd, (peak_mtm_close - eq_close) / peak_mtm_close)
            if peak_mtm_worst > 0:
                max_mtm_worst_dd = max(max_mtm_worst_dd, (peak_mtm_worst - eq_worst) / peak_mtm_worst)

        if len(trades) > trades_before_day:
            active_days += 1

    meta = {
        "mtm_close_dd": max_mtm_close_dd,
        "mtm_worst_dd": max_mtm_worst_dd,
        "peak_margin_pct": peak_margin_pct,
        "active_days": active_days,
        "total_days": total_days,
    }
    return trades, vetoes, meta


def run_suite(
    title: str,
    by_day: dict[date, list[StockDayPrecomp]],
    model: CostModel,
    spreads_usd: dict[str, float],
    leverages: dict[str, float],
    m5_by_sym: dict[str, list[Candle]],
    *,
    balance: float,
    risk_fraction: float,
    max_margin_fraction: float,
    slippage_rt_usd: float,
) -> None:
    days = sorted(by_day)
    w_start = datetime.combine(days[0], datetime.min.time(), tzinfo=timezone.utc)
    w_end = datetime.combine(days[-1], datetime.max.time(), tzinfo=timezone.utc)
    print("=" * 108)
    print(title)
    print(f"  stocks={len(m5_by_sym)}  days={len(days)} ({days[0]}..{days[-1]})  "
          f"balance={balance:,.0f} NZD  risk={risk_fraction:.2%}  "
          f"maxMargin={max_margin_fraction:.0%}  extraSlipRT=${slippage_rt_usd:.2f}/sh")
    print("=" * 108)

    variants = [
        OrbVariant("V1: Control UNFILTERED (cap 5, stop=OR)", "unfiltered", top_k=5, stop_mode="or"),
        OrbVariant("V2: Top-5 RVOL>=1.5 (stop=OR, hold->15:55)", "rvol", top_k=5, min_rvol=1.5, stop_mode="or"),
        OrbVariant("V3: Top-5 RVOL>=1.5 (stop=10%ATR, hold->15:55)", "rvol", top_k=5, min_rvol=1.5, stop_mode="atr10"),
        OrbVariant("V4: Top-5 GAP>=0.5ATR+RVOL>=1.2 (stop=OR)", "gap_rvol", top_k=5, min_rvol=1.2, min_gap_atr=0.5, stop_mode="or"),
        OrbVariant("V5: Top-5 GAP>=0.5ATR+RVOL>=1.2 (stop=10%ATR)", "gap_rvol", top_k=5, min_rvol=1.2, min_gap_atr=0.5, stop_mode="atr10"),
        OrbVariant("V6: Top-5 REL_RANGE>=1.5 (stop=OR, price-only)", "rel_range", top_k=5, stop_mode="or"),
        OrbVariant("V7: Top-5 RVOL>=1.5 (stop=OR, TP=3R or EOD)", "rvol", top_k=5, min_rvol=1.5, stop_mode="or", tp_r=3.0),
        OrbVariant("V8: Top-5 GAP+RVOL LONG-ONLY (stop=OR)", "gap_rvol", top_k=5, min_rvol=1.2, min_gap_atr=0.5, stop_mode="or", long_only=True),
    ]

    runs = []
    for v in variants:
        trades, vetoes, meta = run_orb_portfolio(
            v, by_day, model, spreads_usd, leverages,
            initial_balance=balance, risk_fraction=risk_fraction,
            max_margin_fraction=max_margin_fraction, slippage_rt_usd=slippage_rt_usd,
        )
        runs.append((v, trades, vetoes, meta))

    first = [
        score_candidate(v.label, trades, balance, recent_years=5.0, n_trials=len(runs))
        for v, trades, _, _ in runs
    ]
    tvar = variance_of_trial_sharpes(first)
    print(f"  n_trials={len(runs)}  trial_variance={tvar:.5f}  (non-zero => DSR deflation LIVE)\n")

    passed = 0
    for v, trades, vetoes, meta in runs:
        sc = score_candidate(
            v.label, trades, balance, recent_years=5.0,
            n_trials=len(runs), variance_of_sharpe=tvar,
        )
        td = compute_trade_diagnostics(trades, m5_by_sym, model)
        exits = Counter(t.exit_reason for t in trades)
        gross = sum(t.gross for t in trades)
        spr = sum(t.spread for t in trades)
        comm = sum(t.commission for t in trades)
        longs = [t for t in trades if t.direction is Direction.LONG]
        shorts = [t for t in trades if t.direction is Direction.SHORT]
        long_net = sum(t.net for t in longs)
        short_net = sum(t.net for t in shorts)
        print(sc.report())
        print(f"    breakdown : gross={gross:+.1f}  spread+slip={spr:.1f}  comm={comm:.1f}  "
              f"swap=0.0  exits={dict(exits)}")
        print(f"    intraday  : MTM closeDD={meta['mtm_close_dd']:.2%}  worstDD={meta['mtm_worst_dd']:.2%}  "
              f"peakMargin={meta['peak_margin_pct']:.1%}  "
              f"activeDays={meta['active_days']}/{meta['total_days']}  "
              f"L={len(longs)}({long_net:+.1f}) S={len(shorts)}({short_net:+.1f})")
        print(f"    {td.describe()}")
        print(f"    vetoes    : {dict(vetoes)}")
        print(f"    PASSES ALL 5 GATES (D-070 5.07% hurdle)? {sc.passes}\n")
        if sc.passes:
            passed += 1

    print(f"  SUMMARY: {passed} of {len(runs)} PASS all 5 gates.\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Path A US Equities 5m Stocks-in-Play ORB study.")
    parser.add_argument("--balance", type=float, default=3400.0)
    parser.add_argument("--risk-fraction", type=float, default=0.005)
    parser.add_argument("--max-margin", type=float, default=0.50)
    parser.add_argument("--min-active-stocks", type=int, default=None)
    parser.add_argument("--universe", choices=("core", "broad"), default="broad")
    parser.add_argument("--cache", type=Path, default=US_CACHE_PATH)
    args = parser.parse_args()

    model, spreads_usd, leverages, m5_by_sym, d1_by_sym, spread_meta = load_us_equity_data(
        cache_path=args.cache,
        universe=args.universe,
    )
    min_active = args.min_active_stocks
    if min_active is None:
        min_active = 120 if (args.universe == "broad" and len(m5_by_sym) >= 160) else 40

    raw_by_day = precompute_days(m5_by_sym, d1_by_sym)
    by_day = {d: items for d, items in raw_by_day.items() if len(items) >= min_active}
    if not by_day:
        raise RuntimeError(f"No days met min_active_stocks={min_active}")

    raw_days = sorted(raw_by_day)
    common_days = sorted(by_day)
    counts = [len(by_day[d]) for d in common_days]
    defaulted_preview = ", ".join(spread_meta["defaulted"][:20])
    if len(spread_meta["defaulted"]) > 20:
        defaulted_preview += f", ... (+{len(spread_meta['defaulted']) - 20} more)"
    print("UNIVERSE & DATA DISCLOSURE")
    print(f"  cache / universe      : {args.cache} ({args.universe})")
    print(f"  loaded symbols        : {len(m5_by_sym)} (from {spread_meta['records_total']} records; requires >=1000 M5 & >=30 D1 bars)")
    print(f"  spot spreads measured : {spread_meta['measured']} (median ${spread_meta['median_measured_usd']:.2f}); "
          f"defaulted to $0.05: {len(spread_meta['defaulted'])} ({defaulted_preview})")
    print(f"  raw precomp days      : {len(raw_days)} ({raw_days[0]} .. {raw_days[-1]})")
    print(f"  common-window days    : {len(common_days)} ({common_days[0]} .. {common_days[-1]}), "
          f"min_active_stocks>={min_active}")
    print(f"  active stocks / day   : min={min(counts)}  median={int(statistics.median(counts))}  max={max(counts)}")
    print("  NOTE: Spot spreads are weekend/Friday-close snapshots; weekday 09:30 NY live spread")
    print("        sampling is still mandatory before any demo/live deployment.\n")

    # 1. Base measured BlackBull costs (3,400 NZD, 0.5% risk, 50% intraday margin, $0 extra slip)
    run_suite(
        "SUITE 1 — 3,400 NZD BASELINE (BlackBull measured spreads + $0.01/sh/side, $0.00 extra slip)",
        by_day, model, spreads_usd, leverages, m5_by_sym,
        balance=args.balance, risk_fraction=args.risk_fraction,
        max_margin_fraction=args.max_margin, slippage_rt_usd=0.0,
    )

    # 2. Slippage Stress 1: +$0.04/share RT ($0.02 entry + $0.02 exit at 09:30 bell)
    run_suite(
        "SUITE 2 — 3,400 NZD SLIPPAGE STRESS (+$0.04/sh RT on top of spread + comm)",
        by_day, model, spreads_usd, leverages, m5_by_sym,
        balance=args.balance, risk_fraction=args.risk_fraction,
        max_margin_fraction=args.max_margin, slippage_rt_usd=0.04,
    )

    # 3. Slippage Stress 2: +$0.10/share RT (severe 09:30 open-bell slippage)
    run_suite(
        "SUITE 3 — 3,400 NZD SEVERE SLIPPAGE STRESS (+$0.10/sh RT on top of spread + comm)",
        by_day, model, spreads_usd, leverages, m5_by_sym,
        balance=args.balance, risk_fraction=args.risk_fraction,
        max_margin_fraction=args.max_margin, slippage_rt_usd=0.10,
    )

    # 4. Strict D-014 25% margin cap check at 3,400 NZD (+$0.04/sh slip)
    run_suite(
        "SUITE 4 — 3,400 NZD STRICT D-014 25% MARGIN CAP (+$0.04/sh RT slip)",
        by_day, model, spreads_usd, leverages, m5_by_sym,
        balance=args.balance, risk_fraction=args.risk_fraction,
        max_margin_fraction=0.25, slippage_rt_usd=0.04,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
