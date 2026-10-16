"""Ruin tables: how likely is the kill-switch to fire, at a given risk per trade.

Spec reference: **G-5 — ruin tables reproduce.**

Two shapes of ruin are worth separating, and conflating them is a common error:

* **Ruin by drawdown.** The account hits its hard limit and trading stops. This is what the
  kill-switch (D-010, 15%) is for, and it is *recoverable* in principle — the account still
  has money.
* **Ruin by exhaustion.** The account cannot fund the minimum position. This is terminal.

This module computes the first, because it is the one the risk limits act on. The second is
a consequence of the first at this account size, not an independent risk.

The mechanism is compounding: risking a fixed *fraction* means each loss shrinks the base
for the next bet, so ruin takes more consecutive losses than a linear estimate suggests —
and that difference is large enough to matter when choosing f.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

__all__ = ["RuinRow", "ruin_probability", "ruin_table", "losses_to_ruin"]


def losses_to_ruin(risk_fraction: float, ruin_drawdown: float) -> int:
    """Consecutive losses needed to breach ``ruin_drawdown`` at a fixed risk fraction.

    Compounding: after ``n`` losses the account is ``(1 - f)^n`` of its start, so ruin at
    drawdown ``D`` needs ``n = ceil(ln(1 - D) / ln(1 - f))``.
    """
    if not 0 < risk_fraction < 1:
        raise ValueError(f"risk_fraction must be in (0, 1), got {risk_fraction}")
    if not 0 < ruin_drawdown < 1:
        raise ValueError(f"ruin_drawdown must be in (0, 1), got {ruin_drawdown}")
    import math
    n = math.ceil(math.log(1.0 - ruin_drawdown) / math.log(1.0 - risk_fraction))
    return max(1, n)


def ruin_probability(
    *,
    risk_fraction: float,
    win_rate: float,
    reward_ratio: float,
    ruin_drawdown: float,
    n_trades: int,
    iterations: int = 4000,
    seed: int = 11,
) -> float:
    """Probability of breaching ``ruin_drawdown`` within ``n_trades``.

    Each trade risks ``risk_fraction`` of the CURRENT equity: it gains
    ``reward_ratio x risk_fraction`` when it wins and loses ``risk_fraction`` when it does
    not. The path stops at the first breach, so repeated breaches are not double-counted.
    """
    if not 0 < ruin_drawdown < 1:
        raise ValueError(f"ruin_drawdown must be in (0, 1), got {ruin_drawdown}")
    if not 0 <= win_rate <= 1:
        raise ValueError(f"win_rate must be in [0, 1], got {win_rate}")
    if n_trades < 1 or iterations < 1:
        raise ValueError("n_trades and iterations must both be >= 1")

    rng = random.Random(seed)
    ruined = 0
    for _ in range(iterations):
        equity = 1.0
        peak = 1.0
        for _ in range(n_trades):
            risk = equity * risk_fraction
            equity += risk * reward_ratio if rng.random() < win_rate else -risk
            peak = max(peak, equity)
            if equity <= 0 or (peak - equity) / peak >= ruin_drawdown:
                ruined += 1
                break
    return ruined / iterations


@dataclass(frozen=True)
class RuinRow:
    risk_fraction: float
    win_rate: float
    ruin_probability: float
    losses_to_ruin: int

    def describe(self) -> str:
        return (f"risk {self.risk_fraction:>5.2%}  win {self.win_rate:>5.1%}  "
                f"ruin {self.ruin_probability:>6.2%}  "
                f"({self.losses_to_ruin} consecutive losses to breach)")


def ruin_table(
    *,
    risk_fractions: list[float] | None = None,
    win_rates: list[float] | None = None,
    reward_ratio: float = 1.5,
    ruin_drawdown: float = 0.15,
    n_trades: int = 500,
    iterations: int = 3000,
    seed: int = 11,
) -> list[RuinRow]:
    """A table of ruin probabilities across risk fractions and win rates."""
    risk_fractions = risk_fractions or [0.0025, 0.005, 0.0075, 0.01, 0.02]
    win_rates = win_rates or [0.30, 0.35, 0.40, 0.45, 0.50]
    rows: list[RuinRow] = []
    for risk in risk_fractions:
        for rate in win_rates:
            rows.append(RuinRow(
                risk_fraction=risk,
                win_rate=rate,
                ruin_probability=ruin_probability(
                    risk_fraction=risk, win_rate=rate, reward_ratio=reward_ratio,
                    ruin_drawdown=ruin_drawdown, n_trades=n_trades,
                    iterations=iterations, seed=seed,
                ),
                losses_to_ruin=losses_to_ruin(risk, ruin_drawdown),
            ))
    return rows
