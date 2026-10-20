"""Is the wide-window variant's advantage real, or fitted to the sample?

D-048 declined to adopt `rollover_defer_bars`=240 despite it posting the best net (127.10 vs
98.44), on the grounds that 95% of its gain came through gross rather than through the spread
it claims to address — i.e. it looked like a timing parameter fitted to this particular
5.5-year sample. **That was an assertion. This tests it.**

The test: split the history into contiguous folds and score each policy independently within
each one.

  * A REAL effect turns up in most folds, whatever the regime.
  * A FITTED parameter is carried by one or two folds and is negative elsewhere — the
    sample-specific alignment that made it look good does not survive a move in the data.

Every policy is scored on every fold, so the comparison is like-for-like.

    .venv/Scripts/python.exe scripts/policy_robustness.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from scripts.market_session import UNIVERSE, load_env, load_market  # noqa: E402
from strategies.filters import CarryFilter, FilteredStrategy  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402

#: (label, avoid_rollover, lead_minutes, defer_rollover)
POLICIES = (
    ("no filter", False, None, False),
    ("defer 10min", True, 10, True),
    ("defer 240min", True, 240, True),
)


def run_policy(bars_by_symbol, model, policy, config_kwargs, lots):
    _, avoid, lead, defer = policy
    config = BacktestConfig(avoid_rollover=avoid, rollover_lead_minutes=lead,
                            defer_rollover=defer, **config_kwargs)
    net = 0.0
    trades = 0
    for symbol, bars in bars_by_symbol.items():
        strategy = FilteredStrategy(
            MaCrossover(symbols=[symbol], timeframe=Timeframe.H4,
                        params={"fast_period": 8, "slow_period": 21}),
            [CarryFilter(model, min_swap_pips=0.0)],
        )
        result = run_backtest({symbol: bars}, strategy, model, config)
        net += sum(t.net for t in result.trades)
        trades += len(result.trades)
    return net, trades


def main() -> int:
    parser = argparse.ArgumentParser(description="Fold-robustness of the rollover policies.")
    parser.add_argument("--bars", type=int, default=8000)
    parser.add_argument("--folds", type=int, default=6)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    args = parser.parse_args()

    if not load_env():
        return 2

    _, model, bars_by_symbol = load_market(preset=args.preset, bars=args.bars)
    if not bars_by_symbol:
        print("no cached bars")
        return 1

    span = max(len(b) for b in bars_by_symbol.values())
    fold_size = span // args.folds
    config_kwargs = {"initial_balance": args.balance, "fixed_lots": args.lots}

    print("=" * 92)
    print("POLICY ROBUSTNESS — is the wide window's advantage real, or fitted to the sample?")
    print("=" * 92)
    print(f"  {args.folds} contiguous folds of ~{fold_size} H4 bars each "
          f"({span} bars per pair), {args.preset}")
    print(f"  each fold is scored independently, and the strategy re-warms up inside it,")
    print(f"  so fold nets are smaller than the whole-sample run — the COMPARISON is what counts\n")

    header = f"{'fold':<6} {'bars':>6} " + " ".join(f"{p[0]:>13}" for p in POLICIES)
    print(header)
    print("-" * len(header))

    fold_nets: dict[str, list[float]] = {p[0]: [] for p in POLICIES}
    for fold in range(args.folds):
        start, end = fold * fold_size, (fold + 1) * fold_size
        sliced = {s: b[start:end] for s, b in bars_by_symbol.items() if len(b[start:end]) > 50}
        if not sliced:
            continue
        cells = []
        for policy in POLICIES:
            net, _ = run_policy(sliced, model, policy, config_kwargs, args.lots)
            fold_nets[policy[0]].append(net)
            cells.append(f"{net:>13.2f}")
        print(f"{fold:<6} {end - start:>6} " + " ".join(cells))

    print("-" * len(header))
    totals = {label: sum(values) for label, values in fold_nets.items()}
    positive = {label: sum(1 for v in values if v > 0) for label, values in fold_nets.items()}
    n_folds = len(fold_nets[POLICIES[0][0]])
    print(f"{'total':<6} {'':>6} " + " ".join(f"{totals[p[0]]:>13.2f}" for p in POLICIES))
    print(f"{'folds +':<6} {'':>6} " + " ".join(
        f"{positive[p[0]]:>9}/{n_folds}" for p in POLICIES))

    print()
    print("  A policy that earns its place should be positive in MOST folds. One carried by")
    print("  a single fold is the sample talking, not the market.")
    spread_lead = totals["defer 240min"] - totals["defer 10min"]
    print(f"\n  defer 240min minus defer 10min across folds: {spread_lead:+.2f} NZD")
    per_fold = [b - a for a, b in zip(fold_nets["defer 10min"], fold_nets["defer 240min"])]
    wins = sum(1 for d in per_fold if d > 0)
    print(f"  the wide window beats the narrow one in {wins}/{len(per_fold)} folds")
    if per_fold:
        best = max(range(len(per_fold)), key=lambda i: per_fold[i])
        share = per_fold[best] / spread_lead if spread_lead else 0.0
        print(f"  its single best fold contributes {share:.0%} of that lead")
        if share > 0.5 or wins <= len(per_fold) / 2:
            print("  VERDICT: fitted. Not adopted on this evidence.")
        else:
            print("  VERDICT: consistent enough to survive the harness.")

    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
