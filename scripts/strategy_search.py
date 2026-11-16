"""Strategy search, scored the way D-049 says it must be.

Whole-sample net is not an admission criterion here. It is the number that was 53% fiction
one commit ago (D-048), and a parameter that merely fits the sample scores well on it. The
gate is:

  1. **Positive in a majority of folds** — a real effect shows up whatever the regime
  2. **No fold breaching the 10% soft drawdown halt** at the intended size
  3. Costs computed with the measured spread (D-048) and R-4.4 deferral applied (D-048)

Every variant is reported whether it passes or not, because a search that only shows its
winner is how a fitted parameter gets adopted. The winner is also flagged if its lead is
carried by a single fold — the test that caught the 240-minute window in D-049.

    .venv/Scripts/python.exe scripts/strategy_search.py
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from scripts.market_session import UNIVERSE, load_env, load_market  # noqa: E402
from strategies.compression_breakout import CompressionPullback  # noqa: E402

#: Minimum trades for a verdict to mean anything. **This was missing from the first run**, and
#: its absence produced a false pass: `box 2.0 ATR` was reported as ADMIT on **21 trades** —
#: 0.6 per pair per year. Clearing a 6-fold test on 21 trades is luck, not evidence. Found by
#: reading the output rather than the verdict column.
MIN_TRADES = 60

#: (label, params) — variants around the default, changing ONE axis at a time so a change in
#: behaviour can be attributed to the axis that moved.
VARIANTS: tuple[tuple[str, dict], ...] = (
    ("default", {}),
    ("expansion 1.5", {"expansion_ratio": 1.5}),
    ("expansion 2.2", {"expansion_ratio": 2.2}),
    ("volume 1.2", {"min_volume_ratio": 1.2}),
    ("volume 2.0", {"min_volume_ratio": 2.0}),
    ("chop 0.25", {"max_efficiency": 0.25}),
    ("chop 0.50", {"max_efficiency": 0.50}),
    ("box 2.0 ATR", {"max_box_atr": 2.0}),
    ("pullback 0.5-0.9", {"pullback_min": 0.5, "pullback_max": 0.9}),
    ("wait 8 bars", {"pullback_bars": 8}),
    ("rr 2.0", {"target_rr": 2.0}),
    ("rr 1.0", {"target_rr": 1.0}),
    ("no volume gate", {"min_volume_ratio": 0.0}),
    ("no chop gate", {"max_efficiency": 1.0}),
)


@dataclass
class Score:
    label: str
    trades: int = 0
    net: float = 0.0
    fold_nets: list[float] = field(default_factory=list)
    fold_dd: list[float] = field(default_factory=list)

    @property
    def folds_positive(self) -> int:
        return sum(1 for n in self.fold_nets if n > 0)

    @property
    def worst_fold_dd(self) -> float:
        return max(self.fold_dd) if self.fold_dd else 0.0

    def admitted(self, balance: float, soft_halt: float = 0.10,
                 min_trades: int = MIN_TRADES) -> bool:
        """Fold consistency, drawdown, **and enough trades to have an opinion at all**.

        The sample-size rule is not decoration. Without it a 21-trade variant cleared the
        fold test on the first run and was reported as admitted — a false pass of exactly the
        kind the gate exists to prevent.
        """
        return (self.trades >= min_trades
                and self.folds_positive > len(self.fold_nets) / 2
                and self.worst_fold_dd < soft_halt)

    @property
    def concentration(self) -> float:
        """Share of the total net carried by the single best fold.

        High concentration means one period is doing the work, which is the D-049 signature
        of a fitted parameter rather than a market effect.
        """
        total = sum(self.fold_nets)
        if not self.fold_nets or total <= 0:
            return 0.0
        return max(self.fold_nets) / total


def drawdown_fraction(nets: list[float], balance: float) -> float:
    """Worst peak-to-trough of the cumulative equity, as a fraction of starting balance.

    Trade order matters, so `nets` must be in chronological order — which it is, because
    trades are appended as the engine walks the bars forward.
    """
    equity = balance
    peak = balance
    worst = 0.0
    for net in nets:
        equity += net
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / balance)
    return worst


def run_variant(bars_by_symbol, model, params, config_kwargs, folds, balance,
                timeframe: Timeframe = Timeframe.H4) -> Score:
    score = Score(label="")
    fold_nets: list[list[float]] = [[] for _ in range(folds)]

    span = max(len(b) for b in bars_by_symbol.values())
    fold_size = span // folds

    # ---- whole sample ------------------------------------------------- #
    for symbol, bars in bars_by_symbol.items():
        strategy = CompressionPullback(symbols=[symbol], timeframe=timeframe, params=params)
        result = run_backtest(
            {symbol: bars}, strategy, model,
            BacktestConfig(avoid_rollover=True, rollover_lead_minutes=10,
                           defer_rollover=True, **config_kwargs))
        score.trades += len(result.trades)
        score.net += sum(t.net for t in result.trades)

    # ---- folds --------------------------------------------------------- #
    for fold in range(folds):
        start, end = fold * fold_size, (fold + 1) * fold_size
        sliced = {s: b[start:end] for s, b in bars_by_symbol.items() if len(b[start:end]) > 60}
        if not sliced:
            continue
        nets: list[float] = []
        for symbol, bars in sliced.items():
            strategy = CompressionPullback(symbols=[symbol], timeframe=timeframe,
                                          params=params)
            result = run_backtest(
                {symbol: bars}, strategy, model,
                BacktestConfig(avoid_rollover=True, rollover_lead_minutes=10,
                               defer_rollover=True, **config_kwargs))
            nets.extend(t.net for t in result.trades)
        fold_nets[fold] = nets
        score.fold_nets.append(sum(nets))
        score.fold_dd.append(drawdown_fraction(nets, balance))

    while len(score.fold_nets) < folds:
        score.fold_nets.append(0.0)
        score.fold_dd.append(0.0)
    return score


def main() -> int:
    parser = argparse.ArgumentParser(description="Search the compression-pullback family.")
    parser.add_argument("--bars", type=int, default=8000)
    parser.add_argument("--folds", type=int, default=6)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--timeframe", default="H4", choices=["M15", "H1", "H4", "D1"],
                        help="cached series to replay; M15 is the resolution work (D-053)")
    parser.add_argument("--only", default=None,
                        help="comma-separated variant labels to run (substring match). "
                             "M15 has ~7x the bars of H4, so a full sweep is hours; this "
                             "keeps a focused run affordable.")
    args = parser.parse_args()

    timeframe = Timeframe(args.timeframe)

    variants = VARIANTS
    if args.only:
        wanted = [w.strip().lower() for w in args.only.split(",") if w.strip()]
        variants = tuple((label, params) for label, params in VARIANTS
                         if any(w in label.lower() for w in wanted))
        if not variants:
            print(f"--only {args.only!r} matched no variant; available:")
            for label, _ in VARIANTS:
                print(f"  {label}")
            return 1

    if not load_env():
        return 2
    _, model, bars_by_symbol = load_market(preset=args.preset, bars=args.bars,
                                           timeframe=timeframe)
    if not bars_by_symbol:
        print("no cached bars")
        return 1

    config_kwargs = {"initial_balance": args.balance, "fixed_lots": args.lots}

    print("=" * 104)
    print("STRATEGY SEARCH — chop -> volume expansion -> correction")
    print("=" * 104)
    print(f"  {args.preset}, {args.lots} lots, {args.bars} {args.timeframe} bars, "
          f"{len(UNIVERSE)} pairs, {args.folds} folds")
    print("  measured spread + R-4.4 deferral throughout; halts at 10% soft / 15% hard")
    print("  ADMITTED = positive in a majority of folds AND no fold beyond the 10% soft halt\n")

    header = (f"{'variant':<18} {'trades':>7} {'net':>9} {'folds+':>7} {'worstDD':>8} "
              f"{'verdict':>10}   per-fold net")
    print(header)
    print("-" * len(header))

    scores: list[Score] = []
    for label, params in variants:
        score = run_variant(bars_by_symbol, model, params, config_kwargs, args.folds,
                            args.balance, timeframe)
        score.label = label
        scores.append(score)
        verdict = "ADMIT" if score.admitted(args.balance) else "reject"
        folds_str = " ".join(f"{n:>8.1f}" for n in score.fold_nets)
        print(f"{label:<18} {score.trades:>7} {score.net:>9.2f} "
              f"{score.folds_positive:>3}/{len(score.fold_nets):<3} "
              f"{score.worst_fold_dd:>7.1%} {verdict:>10}   {folds_str}")

    print()
    admitted = [s for s in scores if s.admitted(args.balance)]
    near = [s for s in scores if s.trades >= MIN_TRADES and not s.admitted(args.balance)]
    if not admitted:
        print(f"  NO VARIANT ADMITTED (>= {MIN_TRADES} trades, majority of folds positive,")
        print("  no fold beyond the 10% soft halt).")
        print()
        print("  That is a result, not a dead end: on this history the pattern as made")
        print("  mechanical does not clear the gate, and the thresholds tried are not where")
        print("  an edge is — or there is no edge here to find.")
        if near:
            best = max(near, key=lambda s: s.net)
            print(f"\n  closest to passing: {best.label} (net {best.net:.2f}, "
                  f"folds+ {best.folds_positive}/{len(best.fold_nets)}, "
                  f"worst DD {best.worst_fold_dd:.1%})")
    else:
        print(f"  {len(admitted)} of {len(scores)} admitted (>= {MIN_TRADES} trades):")
        for score in admitted:
            print(f"    {score.label:<18} net {score.net:>8.2f}  "
                  f"folds+ {score.folds_positive}/{len(score.fold_nets)}  "
                  f"worst fold DD {score.worst_fold_dd:.1%}  "
                  f"concentration {score.concentration:.0%}")
        flagged = [s for s in admitted if s.concentration > 0.6]
        if flagged:
            print()
            for score in flagged:
                print(f"  ⚠ {score.label}: its best single fold carries "
                      f"{score.concentration:.0%} of the total. Treat as fitted until the")
                print("    validation harness (CPCV, PBO, deflated Sharpe) says otherwise.")

    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
