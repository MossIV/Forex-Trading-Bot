"""D-075: 19-Year (2008–2026) Crash-Test & Deep Verification of A4 (5-Macro Risk-Parity Trend on Alpaca Cash).

Stress-tests D-074's winner (`SPY / TLT / GLD / DBC / UUP` + cash safe harbor `SHY` or `BIL`)
across 18.9 full years (`2008-01-02 .. 2026-11-20`, 227 calendar months) covering:
  - 2008–2009 Global Financial Crisis (SPY -55%)
  - 2011 Euro Sovereign Debt Crisis (SPY -19%)
  - 2015–2016 China / Commodity Crash (DBC -45%)
  - 2018 Q4 Fed Tightening Selloff (SPY -20%)
  - 2020 COVID Crash (SPY -34% in 23 trading days)
  - 2022 Stocks+Bonds Inflation Bear Market (SPY -25%, TLT -31%)
  - 2023–2026 Recent Regime (61-month deciding window)

Strict zero look-ahead:
  - All trend (63d & 126d excess over cash ETF) and realized vol (20d) features use strictly
    prior trading-day closes (<= t); all fills execute at day t+1 OPEN.
  - Turnover-only rebalancing (only pay spread on |target_shares - current_shares|).
  - Cross-checks 2021–2026 Yahoo total-return prices against our Alpaca `adjustment=all` cache
    to verify data integrity before trusting any backtest figure.
  - Evaluates all 5 gates in `validation/scoring.py` (unmodified, live two-pass DSR n_trials=6,
    D-070 5.07%/yr hurdle, 10% halt, D-062 worst-case gate) PLUS true daily MTM max DD
    (compounded % of peak), crisis-by-crisis returns, and 19 calendar years (2008..2026).

    .venv/Scripts/python.exe scripts/macro_rp_18y_crash_study.py
"""
from __future__ import annotations

import json
import math
import statistics
import sys
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import Trade  # noqa: E402
from core.contracts import Candle, Direction, Timeframe  # noqa: E402
from costs.model import FxRates  # noqa: E402
from data.cache import OHLCVCache  # noqa: E402
from risk.killswitch import KillSwitch, KillSwitchConfig  # noqa: E402
from scripts.fetch_alpaca_d1_total_return import D1_TR_CACHE_PATH  # noqa: E402
from scripts.fetch_us_equities_m5 import US_RECORDS_PATH  # noqa: E402
from scripts.swing_head_to_head_study import (  # noqa: E402
    compute_mtm_stats,
    realized_vol_ann,
    trailing_return,
)
from validation.scoring import score_candidate, variance_of_trial_sharpes  # noqa: E402

MACRO_19Y_CACHE = Path("data/cache/macro_etfs_19y.sqlite")
ETFS_7 = ["SPY", "TLT", "GLD", "DBC", "UUP", "SHY", "BIL"]
SLEEVES_5 = ["SPY", "TLT", "GLD", "DBC", "UUP"]


@dataclass(frozen=True)
class MacroVariant:
    label: str
    cash_sym: str          # 'SHY' | 'BIL'
    rebalance: str         # 'weekly' | 'biweekly' | 'monthly'
    target_vol: float      # annualised target portfolio vol (e.g. 0.07)
    deadband: float        # skip rebalancing sleeve if |target_w - current_w| < deadband
    max_sleeve_w: float = 0.35


@dataclass
class RunOutput:
    variant: MacroVariant
    trades_comp: list[Trade]
    trades_fixed_base: list[Trade]  # non-compounded monthly P&L on 3,400 NZD base for fixed-base DD check
    dates: list[date]
    daily_eq: list[float]
    mtm_dd: float
    mtm_sr: float
    cagr: float
    yr_rets: dict[int, float]
    total_spread: float
    avg_ann_turnover: float
    vetoes: Counter


def fetch_or_load_19y_etfs() -> dict[str, list[Candle]]:
    """Fetch (once) and cache 19-year total-return daily bars for the 7 macro ETFs."""
    MACRO_19Y_CACHE.parent.mkdir(parents=True, exist_ok=True)
    out: dict[str, list[Candle]] = {}
    with OHLCVCache(MACRO_19Y_CACHE) as cache:
        missing = [s for s in ETFS_7 if cache.count(s, Timeframe.D1) < 4500]
        if missing:
            hdr = {"User-Agent": "Mozilla/5.0"}
            for sym in missing:
                url = (
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
                    "?period1=1167609600&period2=1795219200&interval=1d"
                )
                req = urllib.request.Request(url, headers=hdr)
                with urllib.request.urlopen(req, timeout=25) as r:
                    res = json.loads(r.read().decode("utf-8"))["chart"]["result"][0]
                ts_list = res["timestamp"]
                q = res["indicators"]["quote"][0]
                ac_list = res["indicators"]["adjclose"][0]["adjclose"]
                candles: list[Candle] = []
                for ts, o, h, lo, c, v, ac in zip(
                    ts_list, q["open"], q["high"], q["low"], q["close"], q["volume"], ac_list
                ):
                    if None in (o, h, lo, c, ac) or c <= 0 or ac <= 0 or o <= 0:
                        continue
                    factor = ac / c
                    ao = o * factor
                    ah = max(h * factor, ao, ac)
                    al = min(lo * factor, ao, ac)
                    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                    # Normalize to 05:00 UTC calendar date stamp
                    dt_day = datetime(dt.year, dt.month, dt.day, 5, 0, tzinfo=timezone.utc)
                    candles.append(Candle(
                        symbol=sym,
                        timeframe=Timeframe.D1,
                        open=ao,
                        high=ah,
                        low=al,
                        close=ac,
                        volume=float(v or 0.0),
                        timestamp=dt_day,
                    ))
                candles.sort(key=lambda b: b.timestamp)
                cache.upsert(candles)
        for sym in ETFS_7:
            out[sym] = cache.read(sym, Timeframe.D1)
    return out


def verify_against_alpaca(yahoo_bars: dict[str, list[Candle]]) -> None:
    """Cross-check 2022-01..2026-11 total returns against our local Alpaca adjustment=all cache."""
    if not D1_TR_CACHE_PATH.exists():
        print("  (Alpaca D1 cache not present for cross-check)")
        return
    print("DATA INTEGRITY CROSS-CHECK (Yahoo Total-Return vs Alpaca adjustment=all, 2022-01-03..2026-11-20):")
    with OHLCVCache(D1_TR_CACHE_PATH) as acache:
        for sym in ["SPY", "TLT", "GLD", "DBC", "UUP", "SHY"]:
            ab = {b.timestamp.date(): b.close for b in acache.read(sym, Timeframe.D1)}
            yb = {b.timestamp.date(): b.close for b in yahoo_bars[sym]}
            common = sorted(d for d in (set(ab) & set(yb)) if d >= date(2022, 1, 3))
            if len(common) < 100:
                continue
            d0, d1 = common[0], common[-1]
            aret = ab[d1] / ab[d0] - 1.0
            yret = yb[d1] / yb[d0] - 1.0
            print(f"  {sym:<4} Alpaca={aret*100:+6.2f}%  Yahoo={yret*100:+6.2f}%  diff={(yret-aret)*100:+5.2f}%  ({d0}..{d1})")
    print()


def simulate_macro_rp(
    variant: MacroVariant,
    bars_by_sym: dict[str, list[Candle]],
    common_dates: list[date],
    eval_start: date,
    *,
    initial_balance_nzd: float,
    nzd_per_usd: float,
    cost_bps_per_side: float,
    use_kill_switch: bool = True,
) -> RunOutput:
    """Strictly causal 5-macro risk-parity trend simulation on Alpaca 1x Cash."""
    feats: dict[str, dict[date, dict]] = {}
    bar_map: dict[str, dict[date, Candle]] = {}
    for sym, bars in bars_by_sym.items():
        closes = [b.close for b in bars]
        r63 = trailing_return(closes, 63)
        r126 = trailing_return(closes, 126)
        v20 = realized_vol_ann(closes, 20)
        fmap: dict[date, dict] = {}
        bmap: dict[date, Candle] = {}
        for i, b in enumerate(bars):
            d = b.timestamp.date()
            bmap[d] = b
            fmap[d] = {"close": b.close, "ret63": r63[i], "ret126": r126[i], "vol20": v20[i]}
        feats[sym] = fmap
        bar_map[sym] = bmap

    eval_dates = [d for d in common_dates if d >= eval_start]
    date_idx = {d: i for i, d in enumerate(common_dates)}

    # Build rebalance execution dates (first trading day of week / biweek / month)
    rebal_exec_days: set[date] = set()
    week_counter = 0
    for i, d in enumerate(eval_dates):
        if i == 0:
            rebal_exec_days.add(d)
            continue
        prev_d = eval_dates[i - 1]
        if variant.rebalance == "monthly":
            if (d.year, d.month) != (prev_d.year, prev_d.month):
                rebal_exec_days.add(d)
        elif variant.rebalance in ("weekly", "biweekly"):
            if d.isocalendar()[:2] != prev_d.isocalendar()[:2]:
                week_counter += 1
                if variant.rebalance == "weekly" or (week_counter % 2 == 0):
                    rebal_exec_days.add(d)

    cash_nzd = initial_balance_nzd
    shares_held: dict[str, float] = {}
    last_close: dict[str, float] = {}
    ks = KillSwitch(KillSwitchConfig(), initial_equity=initial_balance_nzd)
    vetoes: Counter = Counter()
    daily_eq: list[float] = []
    tot_spread = 0.0
    tot_turnover_frac = 0.0
    half_cost = cost_bps_per_side / 10_000.0
    cash_sym = variant.cash_sym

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
            eq_open = cash_nzd + sum(sh * _px_open(s, d) * nzd_per_usd for s, sh in shares_held.items())
            kd = ks.evaluate(eq_open) if use_kill_switch else None

            if kd is not None and not kd.allow_new_entries:
                vetoes["kill_switch"] += 1
                target_w: dict[str, float] = {cash_sym: 1.0}
            else:
                cf = feats[cash_sym].get(prev_day) or {}
                c63, c126 = cf.get("ret63"), cf.get("ret126")
                active: list[tuple[str, float]] = []
                if c63 is not None and c126 is not None:
                    for sym in SLEEVES_5:
                        f = feats[sym].get(prev_day)
                        if not f or f["ret63"] is None or f["ret126"] is None or f["vol20"] is None or f["vol20"] <= 0.02:
                            continue
                        if f["ret63"] > c63 and f["ret126"] > c126:
                            active.append((sym, f["vol20"]))
                scale = kd.size_factor if kd is not None else 1.0
                target_w = {}
                if active:
                    n_act = len(active)
                    per_sleeve_vol = variant.target_vol / math.sqrt(n_act + n_act * (n_act - 1) * 0.35)
                    for sym, v in active:
                        target_w[sym] = min(variant.max_sleeve_w, (per_sleeve_vol / v) * scale)
                    tot_r = sum(target_w.values())
                    if tot_r > 1.0:
                        target_w = {s: w / tot_r for s, w in target_w.items()}
                    else:
                        target_w[cash_sym] = 1.0 - tot_r
                else:
                    target_w = {cash_sym: 1.0}

            # Apply deadband on risky sleeves (don't churn tiny weight drift; always respect 0% exit!)
            if variant.deadband > 0 and eq_open > 0:
                cur_w = {s: (shares_held.get(s, 0.0) * _px_open(s, d) * nzd_per_usd) / eq_open for s in SLEEVES_5}
                adj_risky: dict[str, float] = {}
                for sym in SLEEVES_5:
                    tw = target_w.get(sym, 0.0)
                    cw = cur_w.get(sym, 0.0)
                    if tw > 0 and cw > 0 and abs(tw - cw) < variant.deadband:
                        adj_risky[sym] = cw
                    elif tw > 0:
                        adj_risky[sym] = tw
                tot_r = sum(adj_risky.values())
                if tot_r > 1.0:
                    adj_risky = {s: w / tot_r for s, w in adj_risky.items()}
                    target_w = adj_risky
                else:
                    target_w = dict(adj_risky)
                    if 1.0 - tot_r > 1e-4:
                        target_w[cash_sym] = 1.0 - tot_r

            all_syms = sorted(set(shares_held.keys()) | set(target_w.keys()))
            target_shares: dict[str, float] = {}
            for sym in all_syms:
                w = target_w.get(sym, 0.0)
                px = _px_open(sym, d)
                target_shares[sym] = ((eq_open * w) / nzd_per_usd) / px if (w > 1e-6 and px > 0) else 0.0

            traded_val_nzd = 0.0
            # Pass 1: Sells
            for sym in all_syms:
                cur = shares_held.get(sym, 0.0)
                tgt = target_shares[sym]
                if cur - tgt > 1e-6 and d in bar_map[sym]:
                    sell_sh = cur - tgt
                    px = _px_open(sym, d)
                    fill = px * (1.0 - half_cost)
                    tot_spread += sell_sh * (px - fill) * nzd_per_usd
                    val = sell_sh * fill * nzd_per_usd
                    cash_nzd += val
                    traded_val_nzd += val
                    if tgt <= 1e-6:
                        shares_held.pop(sym, None)
                    else:
                        shares_held[sym] = tgt

            # Pass 2: Buys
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
                        traded_val_nzd += need_nzd
                        shares_held[sym] = cur + buy_sh

            if eq_open > 0:
                tot_turnover_frac += (traded_val_nzd / 2.0) / eq_open  # one-way turnover

        eq_today = cash_nzd + sum(sh * _px_close(s, d) * nzd_per_usd for s, sh in shares_held.items())
        if use_kill_switch:
            ks.drawdown(eq_today)
        daily_eq.append(eq_today)

    # Monthly MTM records (both compounded NZD and fixed-3,400-base NZD for un-distorted 19y DD)
    trades_comp: list[Trade] = []
    trades_fixed: list[Trade] = []
    by_mo: dict[tuple[int, int], list[tuple[date, float]]] = defaultdict(list)
    for d, e in zip(eval_dates, daily_eq):
        by_mo[(d.year, d.month)].append((d, e))

    prev_eq = initial_balance_nzd
    for ym in sorted(by_mo):
        pts = by_mo[ym]
        d0, _ = pts[0]
        d1, e1 = pts[-1]
        mo_net = e1 - prev_eq
        mo_ret = (e1 / prev_eq - 1.0) if prev_eq > 0 else 0.0
        fixed_net = initial_balance_nzd * mo_ret
        prev_eq = e1
        for bucket, val in ((trades_comp, mo_net), (trades_fixed, fixed_net)):
            bucket.append(Trade(
                symbol="PORTFOLIO",
                strategy_id=variant.label,
                direction=Direction.LONG,
                lots=1.0,
                entry_time=datetime(d0.year, d0.month, d0.day, 14, 30, tzinfo=timezone.utc),
                entry_mid=100.0,
                entry_fill=100.0,
                exit_time=datetime(d1.year, d1.month, d1.day, 20, 0, tzinfo=timezone.utc),
                exit_mid=100.0 + val,
                exit_fill=100.0 + val,
                stop_mid=90.0,
                target_mid=150.0,
                exit_reason="monthly_mtm",
                nights_held=[],
                gross=val,
                spread=0.0,
                commission=0.0,
                swap=0.0,
                net=val,
                entry_spread_pips=cost_bps_per_side,
                exit_spread_pips=cost_bps_per_side,
                initial_stop_mid=90.0,
            ))

    mtm_dd, mtm_sr, cagr, yr_rets = compute_mtm_stats(eval_dates, daily_eq, initial_balance_nzd)
    years = max(1e-6, (eval_dates[-1] - eval_dates[0]).days / 365.25)
    return RunOutput(
        variant=variant,
        trades_comp=trades_comp,
        trades_fixed_base=trades_fixed,
        dates=eval_dates,
        daily_eq=daily_eq,
        mtm_dd=mtm_dd,
        mtm_sr=mtm_sr,
        cagr=cagr,
        yr_rets=yr_rets,
        total_spread=tot_spread,
        avg_ann_turnover=tot_turnover_frac / years,
        vetoes=vetoes,
    )


def crisis_return(dates: list[date], eq: list[float], start: date, end: date) -> tuple[float, float]:
    """Return (period_return, max_dd_inside_period) for a historical crisis episode."""
    sub = [(d, e) for d, e in zip(dates, eq) if start <= d <= end]
    if len(sub) < 2:
        return 0.0, 0.0
    ret = sub[-1][1] / sub[0][1] - 1.0
    pk = sub[0][1]
    dd = 0.0
    for _, e in sub:
        pk = max(pk, e)
        dd = max(dd, (pk - e) / pk)
    return ret, dd


def run_suite(
    title: str,
    bars_by_sym: dict[str, list[Candle]],
    common_dates: list[date],
    eval_start: date,
    *,
    balance_nzd: float,
    nzd_per_usd: float,
    cost_bps_per_side: float,
) -> list[RunOutput]:
    print("=" * 114)
    print(title)
    print(f"  eval={eval_start}..{common_dates[-1]} (18.9y / 227 mo)  balance={balance_nzd:,.0f} NZD  "
          f"cost={cost_bps_per_side:.0f}bps/side ({cost_bps_per_side*2:.0f}bps RT, $0 comm, $0 swap)")
    print("=" * 114)

    variants = [
        MacroVariant("M1: A4 Exact Replica (Weekly, SHY, 7%v, 0%db)", "SHY", "weekly", 0.07, 0.0),
        MacroVariant("M2: A4 + BIL Cash (Weekly, BIL, 7%v, 0%db)", "BIL", "weekly", 0.07, 0.0),
        MacroVariant("M3: A4 + BIL + 2% Deadband (Weekly, 7%v)", "BIL", "weekly", 0.07, 0.02),
        MacroVariant("M4: A4 Bi-Weekly + BIL + 2%db (7%v)", "BIL", "biweekly", 0.07, 0.02),
        MacroVariant("M5: A4 Monthly + BIL + 2%db (7%v)", "BIL", "monthly", 0.07, 0.02),
        MacroVariant("M6: A4 Weekly + BIL + 2%db (9%v)", "BIL", "weekly", 0.09, 0.02),
    ]

    # Reference SPY & BIL buy-and-hold (not in n_trials, no KillSwitch)
    spy_ref = simulate_macro_rp(
        MacroVariant("REF: Buy & Hold SPY", "SPY", "monthly", 0.0, 0.0),
        bars_by_sym, common_dates, eval_start,
        initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=0.0, use_kill_switch=False,
    )
    bil_ref = simulate_macro_rp(
        MacroVariant("REF: Buy & Hold BIL (0-3m T-Bills)", "BIL", "monthly", 0.0, 0.0),
        bars_by_sym, common_dates, eval_start,
        initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=0.0, use_kill_switch=False,
    )
    print("  BENCHMARKS (18.9y, not in n_trials):")
    for ref in (spy_ref, bil_ref):
        print(f"    {ref.variant.label:<42} CAGR={ref.cagr*100:+6.2f}%  MTM_DD={ref.mtm_dd*100:5.1f}%  MTM_SR={ref.mtm_sr:+.2f}")

    outputs = [
        simulate_macro_rp(
            v, bars_by_sym, common_dates, eval_start,
            initial_balance_nzd=balance_nzd, nzd_per_usd=nzd_per_usd, cost_bps_per_side=cost_bps_per_side,
        )
        for v in variants
    ]

    # Live two-pass DSR on BOTH fixed-3,400-base monthly returns (un-distorted over 19y compounding)
    # and raw compounded monthly P&L (strict scoring.py unmodified).
    first_fix = [score_candidate(o.variant.label, o.trades_fixed_base, balance_nzd, recent_years=5.0, n_trials=len(outputs)) for o in outputs]
    tvar_fix = variance_of_trial_sharpes(first_fix)
    first_cmp = [score_candidate(o.variant.label, o.trades_comp, balance_nzd, recent_years=5.0, n_trials=len(outputs)) for o in outputs]
    tvar_cmp = variance_of_trial_sharpes(first_cmp)
    print(f"\n  n_trials={len(outputs)}  trial_variance(fixed-base)={tvar_fix:.5f}  trial_variance(comp)={tvar_cmp:.5f}\n")

    passed = 0
    for o in outputs:
        sc_fix = score_candidate(
            o.variant.label, o.trades_fixed_base, balance_nzd,
            recent_years=5.0, n_trials=len(outputs), variance_of_sharpe=tvar_fix,
        )
        sc_cmp = score_candidate(
            o.variant.label, o.trades_comp, balance_nzd,
            recent_years=5.0, n_trials=len(outputs), variance_of_sharpe=tvar_cmp,
        )
        true_pass = sc_fix.passes and (o.mtm_dd < 0.10)
        if true_pass:
            passed += 1
        calmar = (o.cagr / o.mtm_dd) if o.mtm_dd > 1e-6 else 0.0
        # Recent 5y daily MTM stats
        r5_cut = date(2021, 11, 20)
        r5_idx = next(i for i, d in enumerate(o.dates) if d >= r5_cut)
        r5_dd, r5_sr, r5_cagr, _ = compute_mtm_stats(o.dates[r5_idx:], o.daily_eq[r5_idx:], o.daily_eq[r5_idx])
        print(sc_fix.report())
        print(
            f"    18.9y MTM : CAGR={o.cagr*100:+6.2f}%  MTM_DD={o.mtm_dd*100:5.2f}%  MTM_SR={o.mtm_sr:+.2f}  "
            f"Calmar={calmar:+.2f}  endEq={o.daily_eq[-1]:,.1f} NZD  turn={o.avg_ann_turnover:.2f}x/yr  spread={o.total_spread:.1f}"
        )
        print(
            f"    recent 5y : CAGR={r5_cagr*100:+6.2f}%  MTM_DD={r5_dd*100:5.2f}%  MTM_SR={r5_sr:+.2f}  "
            f"compDSR={sc_cmp.recent.deflated_sharpe:.3f}  fullDSR(fix)={sc_fix.full.deflated_sharpe:.3f}  vetoes={dict(o.vetoes)}"
        )
        print(f"    PASSES ALL 5 GATES (fixed-base 19y) + DAILY MTM DD<10%? {true_pass}\n")

    print(f"  SUMMARY: {passed} of {len(outputs)} PASS all 5 gates + 18.9-year daily MTM DD < 10%.\n")
    return outputs


def print_crisis_and_yearly_table(outputs: list[RunOutput], bars_by_sym: dict[str, list[Candle]], common_dates: list[date], eval_start: date, nzd_per_usd: float) -> None:
    spy_ref = simulate_macro_rp(
        MacroVariant("SPY", "SPY", "monthly", 0.0, 0.0),
        bars_by_sym, common_dates, eval_start,
        initial_balance_nzd=3400.0, nzd_per_usd=nzd_per_usd, cost_bps_per_side=0.0, use_kill_switch=False,
    )
    crises = [
        ("2008-09 GFC", date(2008, 1, 2), date(2009, 3, 9)),
        ("2011 Euro/US", date(2011, 5, 2), date(2011, 10, 3)),
        ("2015-16 Oil/CN", date(2015, 5, 1), date(2016, 2, 11)),
        ("2018 Q4 Taper", date(2018, 9, 20), date(2018, 12, 24)),
        ("2020 COVID", date(2020, 2, 19), date(2020, 3, 23)),
        ("2022 Bear Mkt", date(2022, 1, 3), date(2022, 10, 12)),
    ]
    print("=" * 114)
    print("CRISIS EPISODE STRESS TABLE (Suite 1 — 2 bps/side realistic NBBO): period return / intrawindow MTM DD")
    print("=" * 114)
    hdr = f"  {'STRATEGY':<42}" + "".join(f"{name:>15}" for name, _, _ in crises)
    print(hdr)
    for row in [spy_ref] + outputs:
        cells = []
        for _, s, e in crises:
            ret, dd = crisis_return(row.dates, row.daily_eq, s, e)
            cells.append(f"{ret*100:+5.1f}%/{dd*100:4.1f}%")
        print(f"  {row.variant.label[:42]:<42}" + "".join(f"{c:>15}" for c in cells))

    print("\n" + "=" * 114)
    print("CALENDAR YEAR RETURNS (2008..2026, Suite 1 — 2 bps/side)")
    print("=" * 114)
    years = sorted(spy_ref.yr_rets)
    for row in [spy_ref] + outputs:
        pos_yrs = sum(1 for y in years if row.yr_rets.get(y, 0.0) > 0)
        line = " ".join(f"{str(y)[2:]}:{row.yr_rets.get(y,0.0)*100:+4.1f}" for y in years)
        print(f"  {row.variant.label[:28]:<28} ({pos_yrs:2d}/{len(years)}+) | {line}")


def main() -> int:
    raw_rec = json.loads(US_RECORDS_PATH.read_text(encoding="utf-8"))
    nzd_per_usd = FxRates("NZD", raw_rec["fx_rates"]).convert(1.0, "USD")

    bars = fetch_or_load_19y_etfs()
    verify_against_alpaca(bars)

    # Common trading calendar after BIL inception (2007-05-30) + 126 trading-day trend warmup -> 2008-01-02
    common_dates = sorted({b.timestamp.date() for b in bars["SPY"] if b.timestamp.date() >= date(2007, 5, 30)})
    eval_start = date(2008, 1, 2)

    s1 = run_suite(
        "SUITE 1 — REALISTIC ALPACA ETF NBBO (2 bps/side = 4 bps RT, $0 comm, $0 swap)",
        bars, common_dates, eval_start,
        balance_nzd=3400.0, nzd_per_usd=nzd_per_usd, cost_bps_per_side=2.0,
    )
    run_suite(
        "SUITE 2 — CONSERVATIVE 2.5x COST STRESS (5 bps/side = 10 bps RT, $0 comm, $0 swap)",
        bars, common_dates, eval_start,
        balance_nzd=3400.0, nzd_per_usd=nzd_per_usd, cost_bps_per_side=5.0,
    )
    run_suite(
        "SUITE 3 — SEVERE 5x COST STRESS (10 bps/side = 20 bps RT, $0 comm, $0 swap)",
        bars, common_dates, eval_start,
        balance_nzd=3400.0, nzd_per_usd=nzd_per_usd, cost_bps_per_side=10.0,
    )
    print_crisis_and_yearly_table(s1, bars, common_dates, eval_start, nzd_per_usd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
