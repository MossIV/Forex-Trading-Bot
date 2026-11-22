"""D-077: NZD-Translated Performance & FX-Variance Audit of D-075 5-Macro Risk-Parity Trend.

Measures what a New Zealand retail investor funding an Alpaca USD account with 3,400 NZD
actually experiences in NZD terms across 18.9 years (2008-01-02 .. 2026-11-20) and the recent
5-year deciding window (2021-11-20 .. 2026-11-20):
  - Starts with 3,400 NZD converted to USD at day-0 spot NZD/USD (no look-ahead).
  - Runs the exact D-075 causal USD simulation (2 bps/side realistic Alpaca NBBO, $0 comm/swap).
  - Marks the USD portfolio to market daily in NZD using daily NZD/USD spot close (Yahoo `NZDUSD=X`,
    forward-filled across US/FX calendar mismatches).
  - Compares USD vs NZD CAGR, daily MTM max drawdown, Sharpe, Calmar, crisis episodes (2008 GFC,
    2020 COVID, 2022 Bear Market), and correlation between USD strategy returns and NZD/USD changes.

    .venv/Scripts/python.exe scripts/research/macro_rp_nzd_study.py
"""
from __future__ import annotations

import json
import math
import statistics
import sys
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.contracts import Candle, Timeframe  # noqa: E402
from data.cache import OHLCVCache  # noqa: E402
from scripts.research.macro_rp_18y_crash_study import (  # noqa: E402
    MACRO_19Y_CACHE,
    MacroVariant,
    crisis_return,
    fetch_or_load_19y_etfs,
    simulate_macro_rp,
)
from scripts.swing_head_to_head_study import compute_mtm_stats  # noqa: E402

FX_SYM = "NZDUSD_FX"


def fetch_or_load_nzdusd_19y() -> dict[date, float]:
    """Fetch (once) and cache 19-year daily NZD/USD spot closes (USD per 1 NZD)."""
    MACRO_19Y_CACHE.parent.mkdir(parents=True, exist_ok=True)
    with OHLCVCache(MACRO_19Y_CACHE) as cache:
        if cache.count(FX_SYM, Timeframe.D1) < 4000:
            hdr = {"User-Agent": "Mozilla/5.0"}
            url = (
                "https://query1.finance.yahoo.com/v8/finance/chart/NZDUSD=X"
                "?period1=1167609600&period2=1795219200&interval=1d"
            )
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=25) as r:
                res = json.loads(r.read().decode("utf-8"))["chart"]["result"][0]
            ts_list = res["timestamp"]
            q = res["indicators"]["quote"][0]
            candles: list[Candle] = []
            for ts, o, h, lo, c in zip(ts_list, q["open"], q["high"], q["low"], q["close"]):
                if c is None or c <= 0.2 or c >= 2.0:
                    continue
                op = float(o) if (o is not None and 0.2 < o < 2.0) else float(c)
                hi = float(h) if (h is not None and 0.2 < h < 2.0) else max(op, float(c))
                lw = float(lo) if (lo is not None and 0.2 < lo < 2.0) else min(op, float(c))
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                dt_day = datetime(dt.year, dt.month, dt.day, 5, 0, tzinfo=timezone.utc)
                candles.append(
                    Candle(
                        symbol=FX_SYM,
                        timeframe=Timeframe.D1,
                        open=op,
                        high=max(hi, op, float(c)),
                        low=min(lw, op, float(c)),
                        close=float(c),
                        volume=0.0,
                        timestamp=dt_day,
                    )
                )
            # Deduplicate by date (keep last)
            by_date: dict[date, Candle] = {b.timestamp.date(): b for b in candles}
            cache.upsert([by_date[d] for d in sorted(by_date)])
        bars = cache.read(FX_SYM, Timeframe.D1)
    return {b.timestamp.date(): b.close for b in bars}


def align_fx(dates: list[date], fx_map: dict[date, float]) -> list[float]:
    """Forward-fill daily NZD/USD spot onto US equity trading dates (strictly causal <= d)."""
    sorted_fx_dates = sorted(fx_map)
    out: list[float] = []
    j = 0
    last_val = fx_map[sorted_fx_dates[0]]
    for d in dates:
        while j < len(sorted_fx_dates) and sorted_fx_dates[j] <= d:
            last_val = fx_map[sorted_fx_dates[j]]
            j += 1
        out.append(last_val)
    return out


def translate_equity_to_nzd(usd_eq: list[float], nzdusd: list[float], start_nzd: float = 3400.0) -> list[float]:
    """Translate a USD equity curve into NZD starting at ``start_nzd`` on day 0.

    Since ``nzdusd[t]`` is USD per 1 NZD:
      USD invested at day 0 = ``start_nzd * nzdusd[0]``
      USD value at day t    = ``USD_0 * (usd_eq[t] / usd_eq[0])``
      NZD value at day t    = ``USD_t / nzdusd[t] = start_nzd * (usd_eq[t]/usd_eq[0]) * (nzdusd[0]/nzdusd[t])``
    """
    base_usd = usd_eq[0]
    fx0 = nzdusd[0]
    return [start_nzd * (u / base_usd) * (fx0 / fx) for u, fx in zip(usd_eq, nzdusd)]


def annualized_vol(eq: list[float]) -> float:
    rets = [(eq[i] / eq[i - 1]) - 1.0 for i in range(1, len(eq)) if eq[i - 1] > 0]
    return statistics.stdev(rets) * math.sqrt(252.0) if len(rets) > 1 else 0.0


def corr(xs: list[float], ys: list[float]) -> float:
    if len(xs) < 2 or len(xs) != len(ys):
        return 0.0
    mx, my = statistics.mean(xs), statistics.mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    return num / den if den > 0 else 0.0


def main() -> int:
    bars = fetch_or_load_19y_etfs()
    fx_map = fetch_or_load_nzdusd_19y()

    common_dates = sorted({b.timestamp.date() for b in bars["SPY"] if b.timestamp.date() >= date(2007, 5, 30)})
    eval_start = date(2008, 1, 2)

    variants = [
        MacroVariant("M3: Weekly BIL 7%v 2%db (DEFAULT)", "BIL", "weekly", 0.07, 0.02),
        MacroVariant("M1: Weekly SHY 7%v 0%db", "SHY", "weekly", 0.07, 0.00),
        MacroVariant("M4: Bi-Wk  BIL 7%v 0%db", "BIL", "biweekly", 0.07, 0.00),
        MacroVariant("BM: BIL Only (100% USD T-Bills)", "BIL", "monthly", 0.00, 0.00),
        MacroVariant("BM: SPY Buy & Hold (100% US Eq)", "SPY", "monthly", 0.00, 0.00),
    ]

    # Run at realistic 2 bps/side Alpaca NBBO (0 bps for pure benchmarks)
    runs = []
    for v in variants:
        is_bm = v.label.startswith("BM:")
        out = simulate_macro_rp(
            v, bars, common_dates, eval_start,
            initial_balance_nzd=3400.0,
            nzd_per_usd=1.0,  # pure USD terms first
            cost_bps_per_side=0.0 if is_bm else 2.0,
            use_kill_switch=not is_bm,
        )
        runs.append(out)

    dates = runs[0].dates
    nzdusd = align_fx(dates, fx_map)
    r5_cut = date(2021, 11, 20)
    r5_idx = next(i for i, d in enumerate(dates) if d >= r5_cut)

    fx_cagr_19 = (nzdusd[-1] / nzdusd[0]) ** (365.25 / (dates[-1] - dates[0]).days) - 1.0
    fx_cagr_5 = (nzdusd[-1] / nzdusd[r5_idx]) ** (365.25 / (dates[-1] - dates[r5_idx]).days) - 1.0
    fx_rets_19 = [(nzdusd[i] / nzdusd[i - 1]) - 1.0 for i in range(1, len(nzdusd))]
    fx_vol_19 = statistics.stdev(fx_rets_19) * math.sqrt(252.0)

    print("=" * 116)
    print("D-077: NZD-TRANSLATED PERFORMANCE & FX-VARIANCE AUDIT (D-075 5-Macro Risk-Parity Trend, 2008-01 .. 2026-11)")
    print("=" * 116)
    print(
        f"  NZD/USD spot : start={nzdusd[0]:.4f} ({dates[0]})  r5_start={nzdusd[r5_idx]:.4f} ({dates[r5_idx]})  "
        f"end={nzdusd[-1]:.4f} ({dates[-1]})"
    )
    print(
        f"  NZD/USD drift: 18.9y={fx_cagr_19*100:+.2f}%/yr (USD vs NZD tailwind={-fx_cagr_19*100:+.2f}%/yr) | "
        f"recent 5y={fx_cagr_5*100:+.2f}%/yr | ann_vol={fx_vol_19*100:.2f}%"
    )
    print("=" * 116)

    for window_name, s_idx in [
        (f"FULL 18.9-YEAR WINDOW ({dates[0]} .. {dates[-1]})", 0),
        (f"RECENT 5-YEAR WINDOW ({dates[r5_idx]} .. {dates[-1]})", r5_idx),
    ]:
        print(f"\n{window_name}")
        print("-" * 116)
        print(
            f"  {'STRATEGY':<34} | {'USD CAGR':>8} {'USD DD':>7} {'USD SR':>7} {'USD Vol':>7} | "
            f"{'NZD CAGR':>8} {'NZD DD':>7} {'NZD SR':>7} {'NZD Vol':>7} {'Corr(FX)':>8}"
        )
        print("-" * 116)
        w_dates = dates[s_idx:]
        w_fx = nzdusd[s_idx:]
        w_fx_rets = [(w_fx[i] / w_fx[i - 1]) - 1.0 for i in range(1, len(w_fx))]

        for o in runs:
            u_eq = o.daily_eq[s_idx:]
            n_eq = translate_equity_to_nzd(u_eq, w_fx, start_nzd=3400.0)
            u_dd, u_sr, u_cagr, _ = compute_mtm_stats(w_dates, u_eq, u_eq[0])
            n_dd, n_sr, n_cagr, _ = compute_mtm_stats(w_dates, n_eq, n_eq[0])
            u_vol = annualized_vol(u_eq)
            n_vol = annualized_vol(n_eq)
            u_rets = [(u_eq[i] / u_eq[i - 1]) - 1.0 for i in range(1, len(u_eq))]
            c_fx = corr(u_rets, w_fx_rets)
            print(
                f"  {o.variant.label[:34]:<34} | {u_cagr*100:+7.2f}% {u_dd*100:6.2f}% {u_sr:+7.2f} {u_vol*100:6.2f}% | "
                f"{n_cagr*100:+7.2f}% {n_dd*100:6.2f}% {n_sr:+7.2f} {n_vol*100:6.2f}% {c_fx:+8.2f}"
            )

    crises = [
        ("2008-09 GFC", date(2008, 1, 2), date(2009, 3, 9)),
        ("2011 Euro/US", date(2011, 5, 2), date(2011, 10, 3)),
        ("2015-16 Oil/CN", date(2015, 5, 1), date(2016, 2, 11)),
        ("2018 Q4 Taper", date(2018, 9, 20), date(2018, 12, 24)),
        ("2020 COVID", date(2020, 2, 19), date(2020, 3, 23)),
        ("2022 Bear Mkt", date(2022, 1, 3), date(2022, 10, 12)),
    ]
    print("\n" + "=" * 116)
    print("CRISIS EPISODE STRESS TABLE IN NZD (period return / intrawindow MTM DD in NZD)")
    print("=" * 116)
    print(f"  {'STRATEGY (NZD)':<34}" + "".join(f"{name:>13}" for name, _, _ in crises))
    for o in runs:
        n_eq = translate_equity_to_nzd(o.daily_eq, nzdusd, start_nzd=3400.0)
        cells = []
        for _, s, e in crises:
            ret, dd = crisis_return(dates, n_eq, s, e)
            cells.append(f"{ret*100:+5.1f}%/{dd*100:4.1f}%")
        print(f"  {o.variant.label[:34]:<34}" + "".join(f"{c:>13}" for c in cells))

    # Show NZD/USD move during each crisis too
    fx_cells = []
    for _, s, e in crises:
        ret, dd = crisis_return(dates, nzdusd, s, e)
        fx_cells.append(f"{ret*100:+5.1f}%/{dd*100:4.1f}%")
    print(f"  {'REF: NZD/USD Spot Move':<34}" + "".join(f"{c:>13}" for c in fx_cells))

    # Calendar-year NZD returns for M3 & M1 vs SPY
    print("\n" + "=" * 116)
    print("CALENDAR YEAR RETURNS IN NZD (2008..2026)")
    print("=" * 116)
    for o in [runs[0], runs[1], runs[3], runs[4]]:
        n_eq = translate_equity_to_nzd(o.daily_eq, nzdusd, start_nzd=3400.0)
        _, _, _, yr_nzd = compute_mtm_stats(dates, n_eq, n_eq[0])
        years = sorted(yr_nzd)
        pos_yrs = sum(1 for y in years if yr_nzd[y] > 0)
        line = " ".join(f"{str(y)[2:]}:{yr_nzd[y]*100:+4.1f}" for y in years)
        print(f"  {o.variant.label[:28]:<28} ({pos_yrs:2d}/{len(years)}+) | {line}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
