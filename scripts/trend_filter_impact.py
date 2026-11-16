"""Stage 1: does a higher-timeframe trend filter help the compression-pullback pattern?

The pattern's defect is that it never asks *which direction it should care about* — it takes
long and short breakouts indiscriminately, so roughly half its signals fight the market. This
measures whether fixing that helps, on the same admission gate as D-049/D-050: fold
consistency, drawdown, and enough trades to have an opinion.

**The look-ahead rule is enforced by `HigherTimeframeSeries`**, which only ever returns bars
that had already closed (see `tests/test_timeframe_context.py`). So a good result here is not
the usual multi-timeframe fiction — but a *bad* one is still informative, and both are
possible.

Measured spreads and R-4.4 deferral throughout, so the numbers are comparable with D-050's.

    .venv/Scripts/python.exe scripts/trend_filter_impact.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from core.timeframe_context import HigherTimeframeSeries  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from scripts.market_session import UNIVERSE, load_env, load_market  # noqa: E402
from scripts.strategy_search import MIN_TRADES, Score, drawdown_fraction  # noqa: E402
from strategies.compression_breakout import CompressionPullback  # noqa: E402
from strategies.filters import FilteredStrategy  # noqa: E402
from strategies.trend_filter import TrendFilter  # noqa: E402

#: The base pattern parameters from D-050, unchanged — the only thing varying here is the
#: FILTER, so any movement is attributable to trend context and not to the pattern.
BASE = {"pullback_min": 0.5, "pullback_max": 0.9}

#: (label, filter kwargs or None for the unfiltered baseline)
VARIANTS: tuple[tuple[str, dict | None], ...] = (
    ("no filter (D-050 best)", None),
    ("D1 ema50 slope+side", {"ema_period": 50, "slope_lookback": 5}),
    ("D1 ema20 slope+side", {"ema_period": 20, "slope_lookback": 3}),
    ("D1 ema100 slope+side", {"ema_period": 100, "slope_lookback": 10}),
    ("D1 ema50 slope only", {"ema_period": 50, "slope_lookback": 5,
                             "require_price_side": False}),
    ("D1 ema50 side only", {"ema_period": 50, "slope_lookback": 5,
                            "require_slope": False}),
    ("D1 ema200 slope+side", {"ema_period": 200, "slope_lookback": 20}),
)


def build_strategies(symbol: str, d1_series, filter_kwargs: dict | None):
    base = CompressionPullback(symbols=[symbol], timeframe=Timeframe.H4, params=BASE)
    if filter_kwargs is None:
        return base
    return FilteredStrategy(base, [TrendFilter(d1_series, **filter_kwargs)])


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure the D1 trend filter's impact.")
    parser.add_argument("--bars", type=int, default=8000)
    parser.add_argument("--folds", type=int, default=6)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    args = parser.parse_args()

    if not load_env():
        return 2
    _, model, bars_by_symbol = load_market(preset=args.preset, bars=args.bars,
                                           cache_path=args.cache)
    if not bars_by_symbol:
        print("no cached bars")
        return 1

    # D1 history for the filter, per symbol. Read separately because the filter needs the
    # FULL daily history (its EMA warm-up), not the same window as the execution bars.
    d1_by_symbol = {}
    with OHLCVCache(args.cache) as cache:
        for symbol in UNIVERSE:
            rows = cache.read(symbol, Timeframe.D1)
            if rows:
                d1_by_symbol[symbol] = HigherTimeframeSeries.build(rows, Timeframe.D1)

    if not d1_by_symbol:
        print("no D1 bars in the cache — the filter cannot be built")
        return 1

    span = max(len(b) for b in bars_by_symbol.values())
    fold_size = span // args.folds
    config_kwargs = {"initial_balance": args.balance, "fixed_lots": args.lots}

    print("=" * 104)
    print("D1 TREND FILTER — does higher-timeframe context help the compression-pullback pattern?")
    print("=" * 104)
    print(f"  {args.preset}, {args.lots} lots, {args.bars} H4 bars, {len(UNIVERSE)} pairs, "
          f"{args.folds} folds")
    print(f"  pattern params FIXED at D-050's best ({BASE}); only the filter varies")
    print("  measured spread + R-4.4 deferral; halts 10% soft / 15% hard\n")

    header = (f"{'filter':<24} {'trades':>7} {'net':>9} {'folds+':>7} {'worstDD':>8} "
              f"{'verdict':>9}   per-fold net")
    print(header)
    print("-" * len(header))

    scores: list[Score] = []
    for label, filter_kwargs in VARIANTS:
        score = Score(label=label)
        fold_nets: list[list[float]] = []

        for symbol, bars in bars_by_symbol.items():
            series = d1_by_symbol.get(symbol)
            if series is None:
                continue
            strategy = build_strategies(symbol, series, filter_kwargs)
            result = run_backtest(
                {symbol: bars}, strategy, model,
                BacktestConfig(avoid_rollover=True, rollover_lead_minutes=10,
                               defer_rollover=True, **config_kwargs))
            score.trades += len(result.trades)
            score.net += sum(t.net for t in result.trades)

        for fold in range(args.folds):
            start, end = fold * fold_size, (fold + 1) * fold_size
            nets: list[float] = []
            for symbol, bars in bars_by_symbol.items():
                series = d1_by_symbol.get(symbol)
                sliced = bars[start:end]
                if series is None or len(sliced) <= 60:
                    continue
                strategy = build_strategies(symbol, series, filter_kwargs)
                result = run_backtest(
                    {symbol: sliced}, strategy, model,
                    BacktestConfig(avoid_rollover=True, rollover_lead_minutes=10,
                                   defer_rollover=True, **config_kwargs))
                nets.extend(t.net for t in result.trades)
            fold_nets.append(nets)
            score.fold_nets.append(sum(nets))
            score.fold_dd.append(drawdown_fraction(nets, args.balance))

        scores.append(score)
        verdict = "ADMIT" if score.admitted(args.balance) else "reject"
        folds_str = " ".join(f"{n:>8.1f}" for n in score.fold_nets)
        print(f"{label:<24} {score.trades:>7} {score.net:>9.2f} "
              f"{score.folds_positive:>3}/{len(score.fold_nets):<3} "
              f"{score.worst_fold_dd:>7.1%} {verdict:>9}   {folds_str}")

    baseline = scores[0]
    print()
    print(f"  baseline (no filter): {baseline.trades} trades, net {baseline.net:.2f}, "
          f"folds+ {baseline.folds_positive}/{len(baseline.fold_nets)}, "
          f"worst DD {baseline.worst_fold_dd:.1%}")
    print()
    for score in scores[1:]:
        delta = score.net - baseline.net
        kept = score.trades / baseline.trades if baseline.trades else 0.0
        print(f"  {score.label:<24} {delta:>+8.2f} net, kept {kept:>5.0%} of trades, "
              f"folds+ {score.folds_positive}/{len(score.fold_nets)}, "
              f"worst DD {score.worst_fold_dd:.1%}")

    print()
    print(f"  ADMITTED = >= {MIN_TRADES} trades, majority of folds positive, no fold past 10%.")
    improved = [s for s in scores[1:] if s.net > baseline.net and s.admitted(args.balance)]
    if improved:
        print(f"  {len(improved)} filtered variant(s) beat the baseline AND clear the gate.")
    else:
        print("  No filtered variant beats the baseline while clearing the gate. Trend context")
        print("  is not the missing piece — which is a real answer, and cheaper to have found")
        print("  here than after building an M15 pipeline.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
