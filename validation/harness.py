"""The validation harness: a filter that must be able to say no.

Spec reference: **G-4 — the harness fails a deliberately overfit control strategy.**

Thresholds are declared in :class:`ValidationCriteria` **before** any result is seen, and
every check reports its observed value alongside the bar it was measured against. That
matters because the alternative — choosing the bar after seeing the number — is the same
overfitting the harness exists to catch, one level up.

The harness returns a verdict, not a score. A strategy either clears every check or it does
not, and each failure names itself.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

from validation.ledger import TrialLedger
from validation.metrics import (
    Summary,
    moments,
    deflated_sharpe_ratio,
    max_drawdown,
    sharpe_ratio,
)
from validation.montecarlo import MonteCarloResult, bootstrap_metric, shuffle_drawdowns
from validation.pbo import PboResult, probability_of_backtest_overfitting

__all__ = [
    "ValidationCriteria",
    "Check",
    "ValidationVerdict",
    "validate",
    "daily_returns",
    "return_matrix",
    "periods_per_year_from",
]


@dataclass(frozen=True)
class ValidationCriteria:
    """The bars, declared before the numbers are seen.

    Defaults are deliberately strict. Given that 7 configurations can manufacture an
    in-sample Sharpe of 1.0 from nothing (research doc 04), a lax bar is worse than no bar
    because it carries the appearance of rigour.
    """

    #: Probability the true Sharpe beats the best-of-N selection benchmark.
    min_dsr: float = 0.95
    #: Probability of backtest overfitting — the fraction of CSCV splits where the
    #: in-sample winner fell below the out-of-sample median.
    max_pbo: float = 0.20
    #: The selected configuration must at least not lose money out of sample.
    min_oos_sharpe: float = 0.0
    #: Below this many trades, no statistical statement is available at all.
    min_trades: int = 100
    max_drawdown: float = 0.20
    #: Monte Carlo: the realised Sharpe should be above the 5th percentile of its own
    #: bootstrap — otherwise it sits inside the noise band of its own trades.
    min_bootstrap_percentile: float = 0.05


@dataclass(frozen=True)
class Check:
    name: str
    observed: Any
    threshold: Any
    passed: bool
    note: str = ""

    def describe(self) -> str:
        mark = "PASS" if self.passed else "FAIL"
        return f"  [{mark}] {self.name:<22} observed {self.observed}  (bar {self.threshold})"


@dataclass
class ValidationVerdict:
    checks: list[Check] = field(default_factory=list)
    n_trials: int = 0
    summary: Summary | None = None
    pbo: PboResult | None = None
    bootstrap: MonteCarloResult | None = None
    drawdowns: MonteCarloResult | None = None

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.passed]

    def describe(self) -> str:
        head = "VERDICT: PASS" if self.passed else "VERDICT: FAIL"
        lines = [head, f"  configurations tried: {self.n_trials}"]
        lines += [c.describe() for c in self.checks]
        if self.failures:
            lines.append("  failures:")
            for check in self.failures:
                lines.append(f"    - {check.name}: {check.note or 'below bar'}")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Matrix construction
# --------------------------------------------------------------------------- #

def _as_date(value: Any) -> date:
    """Accept either a ``datetime`` or a ``date``.

    ``Trade.exit_time`` is a datetime, but callers building matrices by hand often have
    dates already. Requiring one and crashing on the other is a needless trap.
    """
    return value.date() if isinstance(value, datetime) else value


def daily_returns(trades: Iterable[Any], *, key=None) -> dict[date, float]:
    """Bucket a trade list's net P&L by exit date.

    CSCV needs a common timeline, so trades are aggregated to a periodic series. Daily is
    the usual choice: fine enough to keep the observation count useful, coarse enough that
    every configuration shares the same axis.
    """
    key = key or (lambda t: _as_date(t.exit_time))
    out: dict[date, float] = defaultdict(float)
    for trade in trades:
        out[key(trade)] += trade.net
    return dict(out)


def return_matrix(
    trades_by_config: Mapping[str, Sequence[Any]],
) -> tuple[list[date], list[list[float]]]:
    """Build the ``T x N`` matrix CSCV needs, zero-filled on days a config did not trade."""
    per_config = {name: daily_returns(trades) for name, trades in trades_by_config.items()}
    days = sorted({day for series in per_config.values() for day in series})
    matrix = [[per_config[name].get(day, 0.0) for name in per_config] for day in days]
    return days, matrix


def periods_per_year_from(days: Sequence[date]) -> float:
    """Trading periods per year, inferred from the timeline rather than assumed.

    Hardcoding 252 for a series that is actually sampled "per trade day where a trade
    happened" would inflate the annualised figure by however sparse the series is.
    """
    if len(days) < 2:
        return 252.0
    span = (days[-1] - days[0]).days
    if span <= 0:
        return 252.0
    return 365.25 * len(days) / span


# --------------------------------------------------------------------------- #
# The verdict
# --------------------------------------------------------------------------- #

def validate(
    *,
    selected_returns: list[float],
    oos_returns: list[float],
    trades_by_config: Mapping[str, Sequence[Any]],
    ledger: TrialLedger,
    criteria: ValidationCriteria | None = None,
    equity: list[float] | None = None,
    initial_equity: float = 1.0,
    periods_per_year: float | None = None,
    seed: int = 7,
) -> ValidationVerdict:
    """Run every check and return a verdict.

    ``selected_returns`` is the chosen configuration's return series over the whole period
    (used for deflation and Monte Carlo); ``oos_returns`` is its out-of-sample slice.

    ``initial_equity`` is the account balance the returns are measured against. **Drawdown
    is a fraction of the peak, so it is meaningless without a base** — passing 1.0 against
    returns denominated in account currency produces figures like 1801%, which fail the
    check for a reason that has nothing to do with the strategy.
    """
    criteria = criteria or ValidationCriteria()
    verdict = ValidationVerdict(n_trials=len(ledger))

    n = len(selected_returns)
    periods = periods_per_year or 252.0
    summary = Summary.from_returns(
        selected_returns, periods_per_year=periods, equity=equity, initial=initial_equity
    )
    verdict.summary = summary

    # ---- enough data to say anything ---------------------------------- #
    verdict.checks.append(Check(
        "trade_count", summary.trades, criteria.min_trades, summary.trades >= criteria.min_trades,
        note="too few trades for any statistical statement",
    ))
    if summary.trades < criteria.min_trades:
        # Everything downstream would be measuring noise. Stop here rather than emit
        # numbers that look like findings.
        return verdict

    sr = sharpe_ratio(selected_returns)
    _, skew, kurt = moments(selected_returns)

    # ---- deflation for the number of configurations tried -------------- #
    dsr = deflated_sharpe_ratio(
        sr, n, skew, kurt,
        n_trials=max(ledger.n_trials, 1),
        variance_of_sharpe=ledger.variance_of_sharpe,
    )
    verdict.checks.append(Check(
        "deflated_sharpe", f"{dsr:.4f}", criteria.min_dsr, dsr >= criteria.min_dsr,
        note=(f"raw SR {sr:.3f} does not survive deflation across "
              f"{ledger.n_trials} configuration(s)"),
    ))

    # ---- selection vs skill -------------------------------------------- #
    days, matrix = return_matrix(trades_by_config)
    if len(days) >= 10 and len(trades_by_config) >= 2:
        pbo = probability_of_backtest_overfitting(matrix, n_blocks=10)
        verdict.pbo = pbo
        verdict.checks.append(Check(
            "pbo", f"{pbo.pbo:.3f}", criteria.max_pbo, pbo.pbo <= criteria.max_pbo,
            note=(f"in-sample winner fell below the out-of-sample median in "
                  f"{pbo.pbo:.0%} of splits"),
        ))
    else:
        verdict.checks.append(Check(
            "pbo", "not computable", criteria.max_pbo, False,
            note="needs >= 2 configurations and >= 10 periods to have a selection to test",
        ))

    # ---- does it actually work out of sample? --------------------------- #
    oos_sr = sharpe_ratio(oos_returns) if len(oos_returns) >= 2 else float("nan")
    verdict.checks.append(Check(
        "out_of_sample_sharpe",
        f"{oos_sr:.3f}" if oos_sr == oos_sr else "n/a",
        criteria.min_oos_sharpe,
        oos_sr == oos_sr and oos_sr > criteria.min_oos_sharpe,
        note="the selected configuration did not hold up out of sample",
    ))

    # ---- drawdown, against its own ordering distribution ---------------- #
    realised_dd = summary.max_drawdown
    verdict.checks.append(Check(
        "max_drawdown", f"{realised_dd:.1%}", f"{criteria.max_drawdown:.1%}",
        realised_dd <= criteria.max_drawdown,
        note="realised drawdown exceeds the declared bar",
    ))

    # ---- is it inside its own noise band? ------------------------------- #
    boot = bootstrap_metric(selected_returns, iterations=1500, seed=seed)
    verdict.bootstrap = boot
    verdict.checks.append(Check(
        "bootstrap_sharpe", f"{boot.observed:.3f}", f"> p05 {boot.p05:.3f}",
        boot.observed > boot.p05,
        note="realised Sharpe sits inside the noise band of its own trades",
    ))

    verdict.drawdowns = shuffle_drawdowns(selected_returns, iterations=1500, seed=seed)
    return verdict
