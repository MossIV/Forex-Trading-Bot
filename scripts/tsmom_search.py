"""Time-series momentum on D1, scored the way D-049/D-055 say it must be.

**Why D1.** Twenty-one years of bars (6,061, 2005 → 2026) is roughly 250 monthly periods — the
resolution D-051 said the analysis needed and the M15 work could only partly supply. It is also
the timeframe the research rates highest for this family: *"lowest turnover, most robust
evidence base (academic signals are monthly/D1)"*.

**A modelling problem that has to be stated before any number is read.**

Every D1 bar's timestamp sits at **NY hour 17 — the rollover**, and the engine enters at the bar
close. So a D1 backtest on this engine enters **every trade at the most expensive spread moment
of the day**, and R-4.4's filter cannot be applied at all because every entry falls inside the
window. That is a property of the bar-close convention, not of the strategy: a real D1 system
would time its entries away from 17:00 New York.

So this runs **both** spread models:

* ``flat``     — the preset's calm-hour spreads (~1.2 pips). The "you entered at a sensible
                 time of day" case.
* ``measured`` — the spread at the fill moment, which for D1 is the rollover (~7–11 pips).
                 The "you really did trade the daily close" case.

The truth for a real system is somewhere between, and **which end you believe matters more than
any parameter in the strategy** — so both are shown rather than one being chosen silently.

    .venv/Scripts/python.exe scripts/tsmom_search.py
"""

from __future__ import annotations

import argparse
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from scripts.market_session import UNIVERSE, load_env, load_market  # noqa: E402
from strategies.tsmom import TimeSeriesMomentum  # noqa: E402
from validation.metrics import (  # noqa: E402
    deflated_sharpe_ratio,
    moments,
    sharpe_ratio,
)

#: (label, params). Look-back is in D1 bars: 63 ~ 3 months, 126 ~ 6, 252 ~ 12.
VARIANTS: tuple[tuple[str, dict], ...] = (
    ("12mo, daily", {"lookback": 252, "rebalance_days": 1}),
    ("12mo, monthly", {"lookback": 252, "rebalance_days": 21}),
    ("6mo, daily", {"lookback": 126, "rebalance_days": 1}),
    ("6mo, monthly", {"lookback": 126, "rebalance_days": 21}),
    ("3mo, daily", {"lookback": 63, "rebalance_days": 1}),
    ("12mo, deadband 1%", {"lookback": 252, "rebalance_days": 1, "entry_threshold": 0.01}),
    ("12mo, deadband 3%", {"lookback": 252, "rebalance_days": 1, "entry_threshold": 0.03}),
)


def monthly(trades) -> dict[tuple[int, int], float]:
    buckets: dict[tuple[int, int], float] = defaultdict(float)
    for trade in trades:
        buckets[(trade.exit_time.year, trade.exit_time.month)] += trade.net
    return dict(buckets)


def drawdown_fraction(nets: list[float], balance: float) -> float:
    equity = peak = balance
    worst = 0.0
    for net in nets:
        equity += net
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / balance)
    return worst


def main() -> int:
    parser = argparse.ArgumentParser(description="TSMOM on D1.")
    parser.add_argument("--bars", type=int, default=6000)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--spread-model", choices=["flat", "measured", "both"], default="both")
    parser.add_argument("--execution", default="D1", choices=["D1", "H4", "M15"],
                        help="bar on which fills happen. D1 means 'signal and fill on the "
                             "same bar', which lands every entry at the rollover; H4 executes "
                             "on a shorter bar so the fill is at an ordinary moment.")
    parser.add_argument("--since", default=None,
                        help="ISO date; trim both series to this start so two runs can be "
                             "compared over the SAME window")
    args = parser.parse_args()

    if not load_env():
        return 2
    flat, measured, bars_by_symbol = load_market(preset=args.preset, bars=args.bars,
                                                 timeframe=Timeframe.D1)
    if not bars_by_symbol:
        print("no cached D1 bars")
        return 1

    # The signal series is always D1. The execution series is whatever was asked for; when it
    # is also D1 the engine drives the strategy from the execution bars, as before.
    execution = Timeframe(args.execution)
    signals_for_symbol: dict[str, list] = {}
    if execution is not Timeframe.D1:
        _, _, execution_bars = load_market(preset=args.preset, bars=60000,
                                           timeframe=execution)
        if not execution_bars:
            print(f"no cached {args.execution} bars — cannot execute on them")
            return 1
        bars_by_symbol = execution_bars
        # Read the D1 series for the signal side directly from the cache.
        from data.cache import DEFAULT_CACHE_PATH, OHLCVCache

        with OHLCVCache(DEFAULT_CACHE_PATH) as cache:
            signals_for_symbol = {s: cache.read(s, Timeframe.D1) for s in bars_by_symbol}

    # A common start date, so an execution-timeframe change is the ONLY difference between
    # two runs. Without this the comparison is confounded: D1 history reaches back to 2005
    # and H4 only to 2021, so "H4 is worse" could just mean "2021-2026 was worse".
    if args.since:
        from datetime import datetime as _dt, timezone as _tz

        floor = _dt.fromisoformat(args.since).replace(tzinfo=_tz.utc)
        bars_by_symbol = {s: [b for b in v if b.timestamp >= floor]
                          for s, v in bars_by_symbol.items()}
        signals_for_symbol = {s: [b for b in v if b.timestamp >= floor]
                              for s, v in signals_for_symbol.items()}
        bars_by_symbol = {s: v for s, v in bars_by_symbol.items() if v}
        print(f"  trimmed to {args.since} onward: "
              f"{max(len(v) for v in bars_by_symbol.values())} bars")

    models = (("flat", flat), ("measured", measured)) if args.spread_model == "both" \
        else ((args.spread_model, flat if args.spread_model == "flat" else measured),)

    span = max(len(b) for b in bars_by_symbol.values())
    print("=" * 100)
    print("TIME-SERIES MOMENTUM ON D1 — the long-look-back family")
    print("=" * 100)
    print(f"  {args.preset}, {args.lots} lots, {len(bars_by_symbol)} pairs, "
          f"{span} {execution.value} bars (~{span / 21:.0f} months)")
    print(f"  signal timeframe D1, execution timeframe {execution.value}"
          + ("" if execution is Timeframe.D1 else "  <- fills on the shorter bar"))
    print("  exit_on_reverse ON: a trend system must leave when the trend flips")
    print("  NOTE: every D1 bar closes at NY 17:00, so the 'measured' model charges the")
    print("        rollover spread on every entry. Both models are shown for that reason.\n")

    for model_name, model in models:
        print(f"--- spread model: {model_name} " + "-" * 60)
        header = (f"{'variant':<20} {'trades':>7} {'net':>10} {'months+':>9} "
                  f"{'worstDD':>8} {'Sharpe':>8}")
        print(header)
        print("-" * len(header))

        results: list[tuple[str, list[float], float, int]] = []
        for label, params in VARIANTS:
            trades = []
            for symbol, bars in bars_by_symbol.items():
                strategy = TimeSeriesMomentum(symbols=[symbol], timeframe=Timeframe.D1,
                                              params=params)
                result = run_backtest(
                    {symbol: bars}, strategy, model,
                    BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots,
                                   exit_on_reverse=True),
                    signal_bars_by_symbol=signals_for_symbol or None)
                trades.extend(result.trades)

            series = monthly(trades)
            months = sorted(series)
            values = [series[m] for m in months]
            positive = sum(1 for v in values if v > 0)
            dd = drawdown_fraction([t.net for t in trades], args.balance)
            sr = sharpe_ratio(values)
            results.append((label, values, dd, len(trades)))
            print(f"{label:<20} {len(trades):>7} {sum(values):>10.2f} "
                  f"{positive:>4}/{len(months):<4} {dd:>7.1%} {sr:>8.3f}")

        # The multiple-testing test, on the best variant by net.
        if results:
            best = max(results, key=lambda r: sum(r[1]))
            label, values, dd, n = best
            sharpes = [sharpe_ratio(r[1]) for r in results]
            finite = [s for s in sharpes if s == s]
            mean = sum(finite) / len(finite) if finite else float("nan")
            var = (sum((s - mean) ** 2 for s in finite) / len(finite)) if len(finite) > 1 else 0.0
            sr = sharpe_ratio(values)
            skew, kurt, _ = moments(values)
            dsr = deflated_sharpe_ratio(sr, len(values), skew, kurt,
                                        n_trials=len(results), variance_of_sharpe=var)
            print()
            print(f"  best by net: {label}   net {sum(values):.2f}   months+ "
                  f"{sum(1 for v in values if v > 0)}/{len(values)}   worst DD {dd:.1%}")
            if dsr != dsr:
                print("  deflated Sharpe: nan (still undefined)")
            else:
                print(f"  deflated Sharpe: {dsr:.3f}  "
                      f"({'CLEARS 0.95' if dsr >= 0.95 else 'does not clear 0.95'})")
        print()

    print("  ADMISSION (from D-055): majority of periods positive, no period past the 10% soft")
    print("  halt, enough trades to judge, and a deflated Sharpe clearing 0.95.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
