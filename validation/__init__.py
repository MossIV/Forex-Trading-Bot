"""Validation: the machinery that decides whether a result means anything.

Spec reference: Phase 4, and **G-4 — the harness must FAIL a deliberately overfit control
strategy**. A filter that passes everything is indistinguishable from no filter, so it is
tested by pointing it at something already known to be worthless.

Modules:

* ``metrics``      — Sharpe, probabilistic Sharpe, **deflated** Sharpe (selection-adjusted)
* ``ledger``       — every configuration ever tried; the prerequisite for deflation
* ``splits``       — purged walk-forward and CPCV
* ``pbo``          — probability of backtest overfitting, via CSCV
* ``montecarlo``   — bootstrap and trade-order shuffling
* ``controls``     — the deliberately overfit things the harness must reject
* ``harness``      — thresholds declared up front, and a verdict

Nothing in here proves a strategy works. It exists to make a strategy prove it does not.
"""

from validation.controls import NoiseStrategy, noise_matrix, noise_returns, planted_overfit_matrix
from validation.harness import (
    Check,
    ValidationCriteria,
    ValidationVerdict,
    daily_returns,
    return_matrix,
    validate,
)
from validation.ledger import DEFAULT_LEDGER_PATH, Trial, TrialLedger
from validation.metrics import (
    deflated_sharpe_ratio,
    expected_max_sharpe,
    probabilistic_sharpe_ratio,
    sharpe_ratio,
    Summary,
)
from validation.pbo import PboResult, probability_of_backtest_overfitting
from validation.splits import Fold, cpcv_folds, purged_walk_forward

__all__ = [
    "Summary",
    "sharpe_ratio",
    "probabilistic_sharpe_ratio",
    "deflated_sharpe_ratio",
    "expected_max_sharpe",
    "Trial",
    "TrialLedger",
    "DEFAULT_LEDGER_PATH",
    "Fold",
    "purged_walk_forward",
    "cpcv_folds",
    "PboResult",
    "probability_of_backtest_overfitting",
    "NoiseStrategy",
    "noise_returns",
    "noise_matrix",
    "planted_overfit_matrix",
    "ValidationCriteria",
    "ValidationVerdict",
    "Check",
    "validate",
    "daily_returns",
    "return_matrix",
]
