"""Close D-051's blocker: give the deflated Sharpe enough periods to be defined.

D-051's finding was that the analysis had **run out of resolution before the strategy ran out
of candidates** — six fold-periods is too few for the skew and kurtosis the correction needs,
so the multiple-testing-aware test came back `nan` and the survivor could be neither confirmed
nor rejected.

The M15 search fixed the *trade* count (1,192 against 81) but kept the same six folds, so the
*period* count is unchanged. This buckets the same trades by **calendar month** instead:
~2.4 years of M15 data is ~29 months, which is enough for the correction to mean something.

**The prediction, recorded in D-053 before any of this ran:** the deflated Sharpe will become
defined and will still not clear. This is the test of that, not a search for a better answer.

    .venv/Scripts/python.exe scripts/m15_resolution.py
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
from scripts.strategy_search import VARIANTS  # noqa: E402
from strategies.compression_breakout import CompressionPullback  # noqa: E402
from validation.metrics import (  # noqa: E402
    deflated_sharpe_ratio,
    moments,
    sharpe_ratio,
)
from validation.pbo import probability_of_backtest_overfitting  # noqa: E402

#: The variants the M15 search actually ran, by label.
RUN = ("default", "volume 2.0", "pullback 0.5-0.9", "no volume gate")


def monthly_nets(trades) -> dict[tuple[int, int], float]:
    """Trade P&L summed by calendar month."""
    buckets: dict[tuple[int, int], float] = defaultdict(float)
    for trade in trades:
        buckets[(trade.exit_time.year, trade.exit_time.month)] += trade.net
    return dict(buckets)


def main() -> int:
    parser = argparse.ArgumentParser(description="Monthly-resolution analysis at M15.")
    parser.add_argument("--bars", type=int, default=60000)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    args = parser.parse_args()

    if not load_env():
        return 2
    _, model, bars_by_symbol = load_market(preset=args.preset, bars=args.bars,
                                           timeframe=Timeframe.M15)
    if not bars_by_symbol:
        print("no cached M15 bars")
        return 1

    chosen = [(label, params) for label, params in VARIANTS if label in RUN]
    config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots,
                            avoid_rollover=True, rollover_lead_minutes=10,
                            defer_rollover=True)

    print("=" * 96)
    print("M15 AT MONTHLY RESOLUTION — closing D-051's `nan`")
    print("=" * 96)
    print(f"  {args.preset}, {args.lots} lots, {args.bars} M15 bars, {len(UNIVERSE)} pairs")
    print("  measured spread + R-4.4 deferral; halts 10% soft / 15% hard\n")

    per_variant: dict[str, dict[tuple[int, int], float]] = {}
    per_variant_trades: dict[str, int] = {}
    for label, params in chosen:
        trades = []
        for symbol, bars in bars_by_symbol.items():
            strategy = CompressionPullback(symbols=[symbol], timeframe=Timeframe.M15,
                                           params=params)
            trades.extend(run_backtest({symbol: bars}, strategy, model, config).trades)
        per_variant[label] = monthly_nets(trades)
        per_variant_trades[label] = len(trades)

    months = sorted({m for series in per_variant.values() for m in series})
    print(f"  months covered: {len(months)}  ({months[0]} -> {months[-1]})\n")

    print(f"  {'variant':<20} {'trades':>7} {'net':>9} {'months+':>9} {'median/mo':>10}")
    for label, _ in chosen:
        series = [per_variant[label].get(m, 0.0) for m in months]
        positive = sum(1 for v in series if v > 0)
        print(f"  {label:<20} {per_variant_trades[label]:>7} {sum(series):>9.2f} "
              f"{positive:>4}/{len(months):<4} {st.median(series):>10.2f}")

    # ---- the multiple-testing-aware test ---------------------------------- #
    matrix = [[per_variant[label].get(m, 0.0) for label in [c[0] for c in chosen]]
              for m in months]

    print()
    print("  PBO over the monthly matrix (now with enough periods to mean something):")
    if len(months) >= 4:
        blocks = len(months) if len(months) % 2 == 0 else len(months) - 1
        try:
            result = probability_of_backtest_overfitting(matrix, n_blocks=min(blocks, 10))
            print(f"    PBO            : {result.pbo:.3f}")
            print(f"    in-sample best : {result.mean_in_sample:+.3f}")
            print(f"    out-of-sample  : {result.mean_out_of_sample:+.3f}")
        except Exception as exc:  # noqa: BLE001
            print(f"    PBO could not be computed: {type(exc).__name__}: {exc}")
    else:
        print(f"    only {len(months)} months — too few")

    print()
    print("  DEFLATED SHARPE — the test that was `nan` at 6 periods:")
    sharpes = [sharpe_ratio([per_variant[label].get(m, 0.0) for m in months])
               for label, _ in chosen]
    finite = [s for s in sharpes if s == s]
    mean_sr = sum(finite) / len(finite) if finite else float("nan")
    variance = (sum((s - mean_sr) ** 2 for s in finite) / len(finite)
                if len(finite) > 1 else 0.0)

    best_label = max(chosen, key=lambda c: sum(per_variant[c[0]].values()))[0]
    series = [per_variant[best_label].get(m, 0.0) for m in months]
    sr = sharpe_ratio(series)
    _, skew, kurt = moments(series)
    dsr = deflated_sharpe_ratio(sr, len(months), skew, kurt,
                                n_trials=len(chosen), variance_of_sharpe=variance)

    print(f"    best variant (by net) : {best_label}")
    print(f"    monthly Sharpe        : {sr:+.3f}")
    print(f"    skew / kurtosis       : {skew:+.3f} / {kurt:.3f}")
    print(f"    trials declared       : {len(chosen)}")
    print(f"    variance of Sharpe    : {variance:.4f}")
    if dsr != dsr:
        print("    deflated Sharpe       : nan — STILL undefined, even at monthly resolution")
    else:
        print(f"    deflated Sharpe       : {dsr:.3f}")
        print(f"    {'CLEARS 0.95' if dsr >= 0.95 else 'below 0.95 — indistinguishable from noise'}")

    print()
    print("  D-053 predicted: defined, and still not clearing. Compare the two lines above.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
