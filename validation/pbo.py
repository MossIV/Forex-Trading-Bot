"""Probability of Backtest Overfitting (PBO), via CSCV.

**The question this answers:** if I pick the configuration that looked best in-sample,
what is the probability it performs *below median* out-of-sample? A coin-flip answer
(~0.5) means the selection carried no information at all, however good the winner looked.

Method (Bailey, Borwein, López de Prado & Zhu — Combinatorially Symmetric Cross-
Validation): split the observation timeline into ``S`` blocks, then for every combination
of ``S/2`` blocks treat those as in-sample and the rest as out-of-sample. Rank the
configurations in-sample, take the winner, and look at where it lands out-of-sample. PBO
is the fraction of combinations where the in-sample winner fell below the out-of-sample
median.

**Input shape.** CSCV requires every configuration to be scored on the **same timeline**,
so the matrix is ``T observations x N configurations`` of *periodic* returns — daily is the
usual choice. Raw trade P&L cannot be used directly, because different configurations
trade at different times and there would be no common axis. The harness builds this matrix;
this module only does the statistics.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import combinations
from typing import Callable, Sequence

from validation.metrics import sharpe_ratio

__all__ = ["PboResult", "probability_of_backtest_overfitting"]


@dataclass(frozen=True)
class PboResult:
    pbo: float
    n_combinations: int
    n_configurations: int
    n_observations: int
    #: Mean in-sample vs out-of-sample performance of the selected configuration.
    mean_in_sample: float
    mean_out_of_sample: float

    @property
    def degradation(self) -> float:
        """How much of the in-sample score survives out-of-sample, if any.

        Negative means the selected configuration did *worse* out-of-sample than it
        looked in-sample — the signature of selection rather than skill.
        """
        return self.mean_out_of_sample - self.mean_in_sample

    @property
    def looks_like_selection(self) -> bool:
        """A PBO at or above a coin flip means the selection carried no information."""
        return self.pbo >= 0.5

    def describe(self) -> str:
        return (
            f"PBO={self.pbo:.3f} over {self.n_combinations} combinations "
            f"({self.n_configurations} configs x {self.n_observations} obs); "
            f"IS-best {self.mean_in_sample:+.3f} -> OOS {self.mean_out_of_sample:+.3f}"
        )


def _performance(series: Sequence[float], metric: Callable[[list[float]], float]) -> float:
    values = [v for v in series if v == v]
    if len(values) < 2:
        return float("nan")
    return metric(values)


def probability_of_backtest_overfitting(
    matrix: Sequence[Sequence[float]],
    *,
    n_blocks: int = 10,
    metric: Callable[[list[float]], float] = sharpe_ratio,
) -> PboResult:
    """Compute PBO from a ``T x N`` matrix of periodic returns.

    ``matrix[t][n]`` is configuration ``n``'s return in period ``t``. Every configuration
    must share the same ``T`` periods.
    """
    if n_blocks < 2 or n_blocks % 2:
        raise ValueError(f"n_blocks must be even and >= 2, got {n_blocks}")
    n_obs = len(matrix)
    if n_obs < n_blocks:
        raise ValueError(f"need at least {n_blocks} observations, got {n_obs}")

    n_configs = max((len(row) for row in matrix), default=0)
    if n_configs < 2:
        raise ValueError("PBO needs at least 2 configurations to have a selection to test")

    # Contiguous blocks over the timeline.
    size, remainder = divmod(n_obs, n_blocks)
    bounds: list[tuple[int, int]] = []
    cursor = 0
    for index in range(n_blocks):
        width = size + (1 if index < remainder else 0)
        bounds.append((cursor, cursor + width))
        cursor += width

    below_median = 0
    total = 0
    is_selected: list[float] = []
    oos_selected: list[float] = []

    for combo in combinations(range(n_blocks), n_blocks // 2):
        in_blocks = set(combo)
        is_index = [t for t in range(n_obs)
                    if any(bounds[b][0] <= t < bounds[b][1] for b in in_blocks)]
        oos_index = [t for t in range(n_obs) if t not in set(is_index)]

        is_scores = [
            _performance([matrix[t][n] for t in is_index], metric) for n in range(n_configs)
        ]
        oos_scores = [
            _performance([matrix[t][n] for t in oos_index], metric) for n in range(n_configs)
        ]
        usable_is = [s for s in is_scores if s == s]
        usable_oos = [s for s in oos_scores if s == s]
        if not usable_is or len(usable_oos) < 2:
            continue

        winner = max(range(n_configs), key=lambda n: (is_scores[n] if is_scores[n] == is_scores[n]
                                                      else float("-inf")))
        if oos_scores[winner] != oos_scores[winner]:
            continue

        # Where the in-sample winner landed out-of-sample, as a rank in [0, 1].
        rank = sum(1 for s in usable_oos if s <= oos_scores[winner])
        omega = rank / (len(usable_oos) + 1)
        total += 1
        is_selected.append(is_scores[winner])
        oos_selected.append(oos_scores[winner])
        if omega < 0.5:
            below_median += 1

    if not total:
        raise ValueError("no usable CSCV combinations — check the input matrix")

    return PboResult(
        pbo=below_median / total,
        n_combinations=total,
        n_configurations=n_configs,
        n_observations=n_obs,
        mean_in_sample=sum(is_selected) / len(is_selected),
        mean_out_of_sample=sum(oos_selected) / len(oos_selected),
    )


def logit(omega: float) -> float:
    """Logit of a rank fraction — CSCV's standard transform, kept for inspection."""
    omega = min(max(omega, 1e-9), 1 - 1e-9)
    return math.log(omega / (1 - omega))
