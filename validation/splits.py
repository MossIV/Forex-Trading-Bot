"""Purged walk-forward and combinatorial splits.

**Purging is not optional.** A training observation whose outcome window overlaps the test
period leaks information: a trade opened before the split but closed after it has seen the
future. Purging removes those; the embargo removes the observations immediately *after* the
test set, which leak in the other direction because features are computed over trailing
windows.

Without this, cross-validation on financial series reports a skill that does not exist —
and it does so most strongly for exactly the strategies that look best.

Two schemes, both implemented:

* **Purged walk-forward** — expanding training window, sequential test block. The realistic
  deployment shape: you only ever have the past.
* **CPCV** (López de Prado) — every combination of ``k`` blocks held out. Produces a
  distribution of out-of-sample outcomes rather than a single path, which is what makes
  the probability of backtest overfitting computable (``validation.pbo``).

Index-based throughout: a fold is a tuple of positions into a **time-ordered** array. If
the array is not time-ordered, every guarantee here is void, so callers must supply one.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations

__all__ = ["Fold", "purged_walk_forward", "cpcv_folds", "block_bounds"]


@dataclass(frozen=True)
class Fold:
    """One train/test split, as positions into a time-ordered series."""

    fold_id: int
    train: tuple[int, ...]
    test: tuple[int, ...]
    #: Positions adjacent to the test set that were removed from training, for auditing.
    purged: tuple[int, ...] = ()
    embargoed: tuple[int, ...] = ()

    @property
    def ok(self) -> bool:
        return bool(self.train) and bool(self.test)

    def describe(self) -> str:
        return (
            f"fold {self.fold_id}: train {len(self.train):>5} "
            f"test {len(self.test):>5} purged {len(self.purged):>4} "
            f"embargoed {len(self.embargoed):>4}"
        )


def block_bounds(n_obs: int, n_blocks: int) -> list[tuple[int, int]]:
    """Split ``n_obs`` into ``n_blocks`` contiguous ``(start, end)`` halves."""
    if n_obs < n_blocks:
        raise ValueError(f"cannot make {n_blocks} blocks from {n_obs} observations")
    size, remainder = divmod(n_obs, n_blocks)
    bounds: list[tuple[int, int]] = []
    cursor = 0
    for index in range(n_blocks):
        width = size + (1 if index < remainder else 0)
        bounds.append((cursor, cursor + width))
        cursor += width
    return bounds


def purged_walk_forward(
    n_obs: int, *, n_folds: int = 5, purge: int = 0
) -> list[Fold]:
    """Expanding-window walk-forward with a purge before each test block.

    The timeline is cut into ``n_folds + 1`` blocks. Block 0 is training-only, then each
    subsequent block is tested once against everything before it. That is the only shape
    that mirrors deployment: at the moment of trading, only the past exists.
    """
    if n_folds < 1:
        raise ValueError("n_folds must be >= 1")
    bounds = block_bounds(n_obs, n_folds + 1)
    folds: list[Fold] = []

    for index in range(1, len(bounds)):
        test_start, test_end = bounds[index]
        train_end = max(0, test_start - purge)
        train = tuple(range(0, train_end))
        purged = tuple(range(train_end, test_start))
        folds.append(Fold(fold_id=index - 1, train=train,
                          test=tuple(range(test_start, test_end)), purged=purged))
    return folds


def cpcv_folds(
    n_obs: int, *, n_blocks: int = 6, n_test_blocks: int = 2, purge: int = 0, embargo: int = 0
) -> list[Fold]:
    """Combinatorial purged cross-validation.

    Every combination of ``n_test_blocks`` out of ``n_blocks`` is held out, giving
    ``C(n_blocks, n_test_blocks)`` paths. Each test block is purged from the training set
    along with ``purge`` positions before it and ``embargo`` after it.

    ``n_blocks`` must be even for the standard construction, and ``n_test_blocks`` is
    conventionally ``n_blocks / 2``.
    """
    if n_blocks < 2 or n_blocks % 2:
        raise ValueError(f"n_blocks must be even and >= 2, got {n_blocks}")
    if not 1 <= n_test_blocks < n_blocks:
        raise ValueError(f"n_test_blocks must be in [1, {n_blocks - 1}]")

    bounds = block_bounds(n_obs, n_blocks)
    folds: list[Fold] = []

    for fold_id, combo in enumerate(combinations(range(n_blocks), n_test_blocks)):
        test_set: set[int] = set()
        excluded: set[int] = set()
        for block in combo:
            start, end = bounds[block]
            test_set.update(range(start, end))
            excluded.update(range(max(0, start - purge), start))            # purge before
            excluded.update(range(end, min(n_obs, end + embargo)))          # embargo after

        train = tuple(i for i in range(n_obs) if i not in test_set and i not in excluded)
        folds.append(Fold(
            fold_id=fold_id,
            train=train,
            test=tuple(sorted(test_set)),
            purged=tuple(sorted(i for i in excluded if i < min(test_set, default=0))),
            embargoed=tuple(sorted(i for i in excluded if i > max(test_set, default=0))),
        ))
    return folds
