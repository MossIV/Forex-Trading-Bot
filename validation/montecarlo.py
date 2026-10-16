"""Monte Carlo robustness checks.

Two distinct questions, often conflated:

* **How much of this is luck?** Bootstrap the trade sequence with replacement and look at
  the spread of outcomes. A strategy whose net P&L is inside the noise band of its own
  trades has not demonstrated anything.
* **How much is *sequence* luck?** Shuffle the trade order and re-measure drawdown. Net
  P&L is order-independent by construction; **drawdown is not**. The same trades in a
  different order can produce a very different worst dip, so a single observed drawdown
  says much less than it appears to.

Both are seeded, so a result can be reproduced exactly.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from statistics import mean

from validation.metrics import max_drawdown, sharpe_ratio

__all__ = ["MonteCarloResult", "bootstrap_metric", "shuffle_drawdowns", "percentile"]


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


@dataclass(frozen=True)
class MonteCarloResult:
    iterations: int
    observed: float
    p05: float
    p50: float
    p95: float
    worst: float
    best: float

    @property
    def observed_percentile(self) -> float:
        """Where the realised value sits in its own simulated distribution."""
        return float("nan")            # filled by the caller when the full sample is kept

    def describe(self, label: str = "value") -> str:
        return (
            f"{label}: observed {self.observed:>9.3f}  "
            f"p05 {self.p05:>9.3f}  p50 {self.p50:>9.3f}  p95 {self.p95:>9.3f}  "
            f"range [{self.worst:>9.3f}, {self.best:>9.3f}]"
        )


def _summarise(values: list[float], observed: float) -> MonteCarloResult:
    return MonteCarloResult(
        iterations=len(values),
        observed=observed,
        p05=percentile(values, 0.05),
        p50=percentile(values, 0.50),
        p95=percentile(values, 0.95),
        worst=min(values),
        best=max(values),
    )


def bootstrap_metric(
    returns: list[float], *, metric=sharpe_ratio, iterations: int = 2000, seed: int = 7
) -> MonteCarloResult:
    """Resample ``returns`` with replacement and recompute ``metric`` each time.

    This is the question "what could this same strategy have produced", holding the
    trades fixed and varying only which of them happened to occur.
    """
    if len(returns) < 2 or iterations < 1:
        raise ValueError("need at least 2 returns and 1 iteration")
    rng = random.Random(seed)
    n = len(returns)
    simulated: list[float] = []
    for _ in range(iterations):
        sample = [returns[rng.randrange(n)] for _ in range(n)]
        value = metric(sample)
        if value == value:              # skip NaN
            simulated.append(value)
    if not simulated:
        raise ValueError("every bootstrap sample produced a degenerate metric")
    return _summarise(simulated, metric(returns))


def shuffle_drawdowns(
    returns: list[float], *, iterations: int = 2000, seed: int = 7
) -> MonteCarloResult:
    """Permute the order of trades and re-measure maximum drawdown.

    Net P&L is invariant to order; **drawdown is not**. A backtest reports one drawdown
    from one accidental ordering, and the distribution here is the honest framing of it.
    """
    if len(returns) < 2 or iterations < 1:
        raise ValueError("need at least 2 returns and 1 iteration")
    rng = random.Random(seed)
    order = list(returns)
    observed = max_drawdown(_equity(order))
    simulated: list[float] = []
    for _ in range(iterations):
        rng.shuffle(order)
        simulated.append(max_drawdown(_equity(order)))
    return _summarise(simulated, observed)


def _equity(returns: list[float], start: float = 1.0) -> list[float]:
    curve = [start]
    for value in returns:
        curve.append(curve[-1] + value)
    return curve


def mean_return(returns: list[float]) -> float:
    return mean(returns) if returns else float("nan")
