"""Performance statistics for validation, including the deflated Sharpe ratio.

Spec references:
  - R-5.x  rigorous validation; our own prior evidence shows we overfit
  - D-001  the prior project's headline Sharpe was an artefact of selection

**Why deflation rather than a plain Sharpe.** Research doc 04 found that as few as **7
independent configurations** can manufacture an in-sample Sharpe of 1.0 when the true
out-of-sample Sharpe is zero. A Sharpe computed from one configuration in isolation says
nothing at all; it only becomes interpretable once you know how many configurations were
tried. That is what the deflated Sharpe ratio adds, and it is why the trial ledger
(``validation.ledger``) is a prerequisite rather than bookkeeping.

Formulae follow Bailey & López de Prado:

    PSR(SR*) = Z[ (SR - SR*) * sqrt(n - 1)
                  / sqrt(1 - skew*SR + (kurt - 1)/4 * SR^2) ]

    E[max SR] = sqrt(Var(SR_trials)) * ( (1-g)*Z^-1(1 - 1/N)
                                         + g*Z^-1(1 - 1/(N*e)) )

    DSR = PSR(E[max SR])

where ``g`` is the Euler-Mascheroni constant, ``N`` the number of trials, ``kurt`` the
NON-excess kurtosis (a normal distribution gives 3), and ``SR`` is in the same units as
the returns it was computed from (per-observation, not annualised).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist

__all__ = [
    "EULER_MASCHERONI",
    "sharpe_ratio",
    "probabilistic_sharpe_ratio",
    "expected_max_sharpe",
    "deflated_sharpe_ratio",
    "annualised_sharpe",
    "moments",
    "max_drawdown",
    "Summary",
]

#: Euler-Mascheroni constant, as used in the expected-maximum-Sharpe formula.
EULER_MASCHERONI = 0.5772156649015329

_NORMAL = NormalDist()


def moments(returns: list[float]) -> tuple[float, float, float]:
    """Return ``(mean, skewness, kurtosis)``. Kurtosis is NON-excess (normal = 3)."""
    n = len(returns)
    if n < 2:
        return (returns[0] if returns else 0.0), 0.0, 3.0
    mean = sum(returns) / n
    variance = sum((r - mean) ** 2 for r in returns) / (n - 1)
    if variance <= 0:
        return mean, 0.0, 3.0
    sd = math.sqrt(variance)
    skew = sum(((r - mean) / sd) ** 3 for r in returns) / n
    kurt = sum(((r - mean) / sd) ** 4 for r in returns) / n
    return mean, skew, kurt


def sharpe_ratio(returns: list[float]) -> float:
    """Per-observation Sharpe (mean/sd). NOT annualised — see :func:`annualised_sharpe`."""
    n = len(returns)
    if n < 2:
        return float("nan")
    mean = sum(returns) / n
    variance = sum((r - mean) ** 2 for r in returns) / (n - 1)
    if variance <= 0:
        return float("nan")
    return mean / math.sqrt(variance)


def annualised_sharpe(returns: list[float], periods_per_year: float) -> float:
    sr = sharpe_ratio(returns)
    if math.isnan(sr):
        return sr
    return sr * math.sqrt(periods_per_year)


def probabilistic_sharpe_ratio(
    sr: float, n: int, skew: float = 0.0, kurt: float = 3.0, benchmark: float = 0.0
) -> float:
    """Probability the true Sharpe exceeds ``benchmark``.

    ``sr`` must be PER-OBSERVATION. ``kurt`` is non-excess (normal = 3).
    """
    if n < 2 or math.isnan(sr):
        return float("nan")
    denominator = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denominator <= 0:
        return float("nan")
    z = (sr - benchmark) * math.sqrt(n - 1) / math.sqrt(denominator)
    return _NORMAL.cdf(z)


def expected_max_sharpe(n_trials: int, variance_of_sharpe: float) -> float:
    """Expected maximum Sharpe from ``n_trials`` independent configurations.

    This is the selection bias made explicit: try enough configurations and the best one
    looks good even when none has any edge. With one trial the expected maximum is zero.
    """
    if n_trials < 2 or variance_of_sharpe <= 0:
        return 0.0
    sd = math.sqrt(variance_of_sharpe)
    e = math.e
    return sd * (
        (1.0 - EULER_MASCHERONI) * _NORMAL.inv_cdf(1.0 - 1.0 / n_trials)
        + EULER_MASCHERONI * _NORMAL.inv_cdf(1.0 - 1.0 / (n_trials * e))
    )


def deflated_sharpe_ratio(
    sr: float,
    n: int,
    skew: float,
    kurt: float,
    *,
    n_trials: int,
    variance_of_sharpe: float,
) -> float:
    """Sharpe deflated for the number of configurations tried.

    Returns the probability that the strategy's TRUE Sharpe exceeds what the best of
    ``n_trials`` configurations would show by chance alone. A value near 0.5 means the
    result is indistinguishable from selection noise, however high the raw Sharpe looks.
    """
    benchmark = expected_max_sharpe(n_trials, variance_of_sharpe)
    return probabilistic_sharpe_ratio(sr, n, skew, kurt, benchmark=benchmark)


def max_drawdown(equity: list[float]) -> float:
    """Largest peak-to-trough fall, as a positive fraction of the peak."""
    if not equity:
        return 0.0
    peak = equity[0]
    worst = 0.0
    for value in equity:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, (peak - value) / peak)
    return worst


def _equity_from(returns: list[float], initial: float = 1.0) -> list[float]:
    """Cumulative equity from a return series, so drawdown is always computable."""
    curve = [initial]
    for value in returns:
        curve.append(curve[-1] + value)
    return curve


@dataclass(frozen=True)
class Summary:
    """A strategy's in-sample or out-of-sample performance, in one place."""

    trades: int
    net: float
    sharpe: float                       # per-observation
    annualised: float
    skew: float
    kurtosis: float
    win_rate: float
    max_drawdown: float

    @classmethod
    def from_returns(
        cls, returns: list[float], *, periods_per_year: float, win_rate: float = float("nan"),
        equity: list[float] | None = None, initial: float = 1.0,
    ) -> "Summary":
        _, skew, kurt = moments(returns)
        sr = sharpe_ratio(returns)
        # If no equity curve is supplied, derive one from the returns. Returning 0.0 for
        # drawdown when the caller omits it would make the drawdown check pass
        # unconditionally — a check that cannot fail is worse than no check.
        curve = equity if equity is not None else _equity_from(returns, initial)
        return cls(
            trades=len(returns),
            net=sum(returns),
            sharpe=sr,
            annualised=annualised_sharpe(returns, periods_per_year),
            skew=skew,
            kurtosis=kurt,
            win_rate=win_rate,
            max_drawdown=max_drawdown(curve),
        )

    def describe(self) -> str:
        return (
            f"trades={self.trades:<5} net={self.net:>9.2f}  "
            f"SR={self.sharpe:>6.3f}  ann={self.annualised:>6.2f}  "
            f"win={self.win_rate:>5.1%}  maxDD={self.max_drawdown:>5.1%}"
        )
