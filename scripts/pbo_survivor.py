"""Does the one survivor of D-050 survive PBO? (Prediction: no.)

D-050's search produced 14 configurations scored on 6 folds. That is exactly the shape CSCV
wants — a T x N matrix of per-period results — so the overfitting probability can be computed
from the run that already happened rather than by re-running everything.

**The prediction, recorded before the result:** `pullback 0.5-0.9` fails. Its single best fold
carried 73% of its total, which is the signature of a parameter chosen by the sample. If PBO
comes back low, the prediction was wrong and that is worth knowing just as much.

**Caveat, stated rather than buried:** 6 periods is coarse for CSCV, which usually wants 10-16
blocks. The fold nets are all that the search kept, so this is the finest granularity
available without re-running. A verdict here is indicative, not final — but it is strictly
better than not asking.

    .venv/Scripts/python.exe scripts/pbo_survivor.py
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from validation.metrics import (  # noqa: E402
    deflated_sharpe_ratio,
    moments,
    sharpe_ratio,
)
from validation.pbo import probability_of_backtest_overfitting  # noqa: E402

#: Rows look like:
#:   default                195   -386.76   2/6     14.3%     reject   -92.1 -221.4 ...
ROW = re.compile(r"^(?P<label>.+?)\s+(?P<trades>-?\d+)\s+(?P<net>-?[\d.]+)\s+"
                 r"(?P<folds>\d+/\d+)\s+(?P<dd>[\d.]+%)\s+(?P<verdict>reject|ADMIT)\s+"
                 r"(?P<nets>-?[\d.]+(?:\s+-?[\d.]+)*)\s*$")


def parse(path: Path) -> tuple[list[str], list[list[float]], dict[str, float]]:
    """Return (labels, fold-nets matrix N x T, whole-sample net by label)."""
    labels: list[str] = []
    nets: list[list[float]] = []
    totals: dict[str, float] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = ROW.match(line.strip())
        if not match:
            continue
        labels.append(match["label"].strip())
        nets.append([float(v) for v in match["nets"].split()])
        totals[match["label"].strip()] = float(match["net"])
    return labels, nets, totals


def main() -> int:
    parser = argparse.ArgumentParser(description="PBO on the D-050 survivours.")
    parser.add_argument("log", nargs="?",
                        default=str(Path(__file__).resolve().parent.parent
                                    / "docs" / "analysis" / "d050-search.txt"))
    args = parser.parse_args()

    path = Path(args.log)
    if not path.exists():
        print(f"no search log at {path}")
        print("run: .venv/Scripts/python.exe scripts/strategy_search.py > docs/analysis/"
              "d050-search.txt")
        return 1

    predicted = "pullback 0.5-0.9"

    labels, nets, totals = parse(path)
    if not labels:
        print("could not parse any rows from the log")
        return 1

    n_periods = min(len(row) for row in nets)
    matrix = [row[:n_periods] for row in nets]        # T x N -> transpose below
    if n_periods < 2:
        print("need at least 2 periods in the log")
        return 1

    # `probability_of_backtest_overfitting` wants matrix[t][n]: period-major, config-minor.
    by_period = [[matrix[n][t] for n in range(len(matrix))] for t in range(n_periods)]

    print("=" * 88)
    print("PBO ON THE D-050 SEARCH — does the winner survive out-of-sample?")
    print("=" * 88)
    print(f"  {len(labels)} configurations x {n_periods} fold-periods")
    print("  6 periods is COARSE for CSCV (10-16 is usual); indicative, not final\n")

    result = probability_of_backtest_overfitting(by_period, n_blocks=n_periods,
                                                 metric=sharpe_ratio)
    print(f"  PBO            : {result.pbo:.3f}")
    print(f"  in-sample best : {result.mean_in_sample:+.3f}")
    print(f"  out-of-sample  : {result.mean_out_of_sample:+.3f}")

    print()
    print("  Reading PBO: it asks whether the IN-SAMPLE best stays above the MEDIAN")
    print("  out-of-sample. Above ~0.5 means selecting on the sample did worse than")
    print("  picking blind. Note the reference point — G-4's deliberately-overfit control")
    print("  was rejected on its DEFLATED Sharpe (0.234), while its PBO was 0.262, i.e.")
    print("  modest. PBO alone did not catch it either.")

    # ---- the multiple-testing-aware number ----------------------------- #
    # PBO is RELATIVE: it asks whether the IS-best stays above the median OOS. When the whole
    # field is negative, beating the median is a low bar and a low PBO flatters the winner.
    # The deflated Sharpe asks the absolute question instead — is this better than the best
    # of `n_trials` configurations would look by chance alone?
    sharpes = [sharpe_ratio(row) for row in nets]
    finite = [s for s in sharpes if s == s]
    mean_sr = sum(finite) / len(finite) if finite else float("nan")
    variance = (sum((s - mean_sr) ** 2 for s in finite) / len(finite)
                if len(finite) > 1 else 0.0)

    print()
    print("  DEFLATED SHARPE — the absolute question, with 14 trials declared")
    best_sr = sharpe_ratio(nets[labels.index(predicted)]) if predicted in labels else float("nan")
    if best_sr == best_sr:
        _, skew, kurt = moments(nets[labels.index(predicted)])
        dsr = deflated_sharpe_ratio(best_sr, n_periods, skew, kurt,
                                    n_trials=len(labels), variance_of_sharpe=variance)
        print(f"    survivor's per-period Sharpe : {best_sr:+.3f}")
        print(f"    variance of Sharpe across {len(labels)} trials : {variance:.4f}")
        print(f"    deflated Sharpe              : {dsr:.3f}")
        if dsr != dsr:
            print("    (undefined — too few periods for the moments to be stable)")
        elif dsr < 0.95:
            print("    Below 0.95: indistinguishable from selection noise. NOT established.")
        else:
            print("    At or above 0.95: survives the multiple-testing correction.")

    print()
    print("  BUT READ THE FIELD, not just the winner. Of "
          f"{len(totals)} configurations, {sum(1 for v in totals.values() if v <= 0)} are")
    print("  negative. A low PBO says the best of a weak field is still the best; it does")
    print("  not say the field contains an edge. Both numbers are needed.")

    print()
    print("  whole-sample net by configuration (the number that must NOT decide this):")
    for label, total in sorted(totals.items(), key=lambda kv: -kv[1])[:4]:
        print(f"    {label:<20} {total:>9.2f}")

    predicted = "pullback 0.5-0.9"
    if predicted in totals:
        rank = sorted(totals, key=lambda k: -totals[k]).index(predicted) + 1
        print(f"\n  the D-050 survivor {predicted!r} ranks {rank} of {len(totals)} by net.")
    print("\n  prediction recorded in D-050 before this ran: it FAILS PBO.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
