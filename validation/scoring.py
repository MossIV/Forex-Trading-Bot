"""Scoring a candidate over **two windows**, because one number has now misled twice.

**The problem this exists to fix.** Every candidate in this project has at some point been
judged on a whole-sample figure, and twice that figure was the whole story and the wrong one:

* **D-050** — the compression-pullback pattern's *sign* was set by the era. Twelve of fourteen
  variants were negative in folds 0, 1 and 2, and the two that "passed" had escaped that loss by
  chance rather than by design.
* **D-056** — time-series momentum posted **+895 over twenty-one years**, and was reported as
  the first positive result in the project. Restricted to the last five and a half years, the
  *same configuration* loses **−1,386**. The profit came from the earlier period, and the
  finding had to be withdrawn (D-057).

Both times the split was what exposed it, and both times it was applied *after* the claim had
been made. So it becomes the default: every candidate is scored on the full sample **and** on a
recent window, and **the recent window is the one that decides.**

**Why the recent window decides.** An edge that existed in 2005–2020 and not since is not
tradeable now. FX momentum in particular is documented as having *decayed* — a retail bot
reading the older literature would be trading something that is no longer there. A full-sample
figure is a historical average of that decay, which is precisely the number least useful for
deciding whether to trade today.

The full sample is still reported, because throwing it away would hide the decay rather than
show it. It just does not get a vote.
"""

from __future__ import annotations

import statistics as st
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Sequence

from validation.metrics import (
    deflated_sharpe_ratio,
    moments,
    sharpe_ratio,
)

__all__ = ["WindowScore", "CandidateScore", "score_candidate", "DEFAULT_RECENT_YEARS"]

#: How far back the deciding window reaches. Five years is long enough to contain several
#: regimes and short enough to describe the market being traded now.
DEFAULT_RECENT_YEARS = 5.0

#: A candidate must clear this deflated Sharpe on the deciding window.
DEFLATED_SHARPE_BAR = 0.95

#: The soft drawdown halt (D-010). A window that breaches it is a stop-out, not a strategy.
SOFT_HALT = 0.10


def _month_of(when: datetime) -> tuple[int, int]:
    return when.year, when.month


def drawdown_fraction(nets: Sequence[float], balance: float) -> float:
    """Worst peak-to-trough of the cumulative equity, as a fraction of starting balance.

    Trade order matters, so ``nets`` must be chronological.
    """
    equity = peak = balance
    worst = 0.0
    for net in nets:
        equity += net
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / balance)
    return worst


@dataclass
class WindowScore:
    """One window's worth of evidence."""

    label: str
    trades: int = 0
    net: float = 0.0
    periods: int = 0
    periods_positive: int = 0
    worst_drawdown: float = 0.0
    sharpe: float = float("nan")
    deflated_sharpe: float = float("nan")
    _nets: list[float] = field(default_factory=list, repr=False)

    @property
    def majority_positive(self) -> bool:
        return self.periods > 0 and self.periods_positive > self.periods / 2

    @property
    def inside_halt(self) -> bool:
        return self.worst_drawdown < SOFT_HALT

    @property
    def clears_deflation(self) -> bool:
        return self.deflated_sharpe == self.deflated_sharpe \
            and self.deflated_sharpe >= DEFLATED_SHARPE_BAR

    def failures(self) -> list[str]:
        """Every reason this window would not be traded. Empty means it passes."""
        reasons: list[str] = []
        if self.trades == 0:
            reasons.append("no trades")
        if not self.majority_positive:
            reasons.append(
                f"positive in only {self.periods_positive}/{self.periods} periods")
        if not self.inside_halt:
            reasons.append(f"drawdown {self.worst_drawdown:.1%} breaches the "
                           f"{SOFT_HALT:.0%} halt")
        if self.deflated_sharpe != self.deflated_sharpe:
            reasons.append("deflated Sharpe undefined")
        elif not self.clears_deflation:
            reasons.append(f"deflated Sharpe {self.deflated_sharpe:.3f} < {DEFLATED_SHARPE_BAR}")
        return reasons

    @property
    def passes(self) -> bool:
        return not self.failures()

    def describe(self) -> str:
        mark = "PASS" if self.passes else "fail"
        return (f"{self.label:<10} {mark}  trades {self.trades:>5}  net {self.net:>9.2f}  "
                f"months+ {self.periods_positive:>3}/{self.periods:<3}  "
                f"DD {self.worst_drawdown:>6.1%}  DSR {self.deflated_sharpe:>6.3f}")


@dataclass
class CandidateScore:
    """A candidate's evidence, split by window. The **deciding** window is not the full sample."""

    label: str
    full: WindowScore
    recent: WindowScore
    deciding: str = "recent"

    @property
    def passes(self) -> bool:
        """Only the deciding window votes. The full sample is context, not evidence."""
        return self.recent.passes

    @property
    def decay(self) -> float | None:
        """Recent net minus full-sample net.

        Negative means the edge is weaker now than its own history — the D-056 signature. None
        when the full sample made nothing, because the ratio would be meaningless.
        """
        return self.recent.net - self.full.net

    def report(self) -> str:
        lines = [
            f"  {self.label}",
            f"    {self.full.describe()}",
            f"    {self.recent.describe()}   <- decides",
        ]
        if not self.recent.passes:
            for reason in self.recent.failures():
                lines.append(f"    rejected: {reason}")
        if self.decay is not None and self.decay < 0 and self.full.net > 0 > self.recent.net:
            lines.append("    NOTE: profitable over the full sample and losing recently — "
                         "the D-056 signature")
        return "\n".join(lines)


def score_candidate(
    label: str,
    trades: Sequence,
    balance: float,
    *,
    recent_years: float = DEFAULT_RECENT_YEARS,
    n_trials: int = 1,
    variance_of_sharpe: float = 0.0,
    now: datetime | None = None,
) -> CandidateScore:
    """Score ``trades`` over the full sample and the recent window.

    ``n_trials`` and ``variance_of_sharpe`` feed the deflated Sharpe, which is the whole point
    of the correction: a parameter chosen from N attempts looks better than it is, and the
    caller is expected to declare how many attempts there were.
    """
    ordered = sorted(trades, key=lambda t: t.exit_time)
    if not ordered:
        empty = WindowScore(label="empty")
        return CandidateScore(label=label, full=empty, recent=empty)

    latest = now or ordered[-1].exit_time
    cutoff = latest - timedelta(days=int(recent_years * 365.25))

    def build(window_label: str, subset: Sequence) -> WindowScore:
        score = WindowScore(label=window_label)
        if not subset:
            return score
        score.trades = len(subset)
        score.net = sum(t.net for t in subset)
        by_month: dict[tuple[int, int], float] = {}
        for trade in subset:
            key = _month_of(trade.exit_time)
            by_month[key] = by_month.get(key, 0.0) + trade.net
        series = [by_month[k] for k in sorted(by_month)]
        score.periods = len(series)
        score.periods_positive = sum(1 for v in series if v > 0)
        score._nets = [t.net for t in subset]
        score.worst_drawdown = drawdown_fraction(score._nets, balance)
        score.sharpe = sharpe_ratio(series)
        if score.sharpe == score.sharpe and score.periods > 2:
            skew, kurt, _ = moments(series)
            score.deflated_sharpe = deflated_sharpe_ratio(
                score.sharpe, score.periods, skew, kurt,
                n_trials=max(1, n_trials), variance_of_sharpe=variance_of_sharpe)
        return score

    return CandidateScore(
        label=label,
        full=build("full", ordered),
        recent=build(f"recent {recent_years:g}y",
                     [t for t in ordered if t.exit_time >= cutoff]),
    )
