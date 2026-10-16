"""Control strategies — the things the harness MUST reject.

Spec reference: **G-4, the harness fails a deliberately overfit control strategy.**

A validation harness is a filter, and a filter that passes everything is indistinguishable
from no filter. So it is tested the only way a filter can be: point it at something already
known to be worthless and confirm it says no.

Three controls, each attacking a different way a backtest can lie:

``noise_returns``
    Pure noise. Nothing to reject strategy-wise, but it establishes the null: the best of N
    noise configurations has a *known* expected Sharpe of zero, so any harness that reports
    a confident positive must be broken. Used to calibrate the other two.

``planted_overfit_matrix``
    A ``T x N`` matrix where one column is deliberately fitted to the in-sample period. The
    overfit is built in by construction, with no strategy machinery involved — this tests
    the statistics (DSR, PBO) in isolation from the engine.

``NoiseStrategy``
    A real ``Strategy`` that emits signals from a seeded RNG on price data. It has
    parameters, it has a grid, and it has **no edge whatsoever**. Run end-to-end it is the
    most realistic control available: the same pipeline that would run a real strategy,
    driven by nothing.

The honest failure mode to watch for is a harness that clears all three. That would mean
it is measuring *something* other than skill.
"""

from __future__ import annotations

import random
from typing import Any

from core.contracts import Candle, Direction, Signal
from strategies.base import Strategy

__all__ = [
    "noise_returns",
    "planted_overfit_matrix",
    "noise_matrix",
    "NoiseStrategy",
]


def noise_returns(n: int, *, seed: int = 1, sd: float = 1.0) -> list[float]:
    """``n`` draws from a zero-mean normal — a series with no edge by construction."""
    rng = random.Random(seed)
    return [rng.gauss(0.0, sd) for _ in range(n)]


def noise_matrix(n_obs: int, n_configs: int, *, seed: int = 1, sd: float = 1.0) -> list[list[float]]:
    """``T x N`` matrix of pure noise. The expected best-of-N Sharpe is zero."""
    rng = random.Random(seed)
    return [[rng.gauss(0.0, sd) for _ in range(n_configs)] for _ in range(n_obs)]


def planted_overfit_matrix(
    n_obs: int, n_configs: int, *, seed: int = 1, sd: float = 1.0, planted_sd: float = 3.0
) -> list[list[float]]:
    """A matrix whose LAST column is fitted to look excellent.

    Built by giving that column a positive mean on the first half only and a *negative*
    mean on the second half of equal size. In-sample (first half) it looks outstanding; out
    of sample it gives all of it back. No statistics are involved in producing it — the
    overfit is a fact of the construction, which is what makes it a fair test of DSR and
    PBO rather than of the strategy layer.
    """
    matrix = noise_matrix(n_obs, n_configs, seed=seed, sd=sd)
    half = n_obs // 2
    rng = random.Random(seed + 977)
    for t in range(half):
        matrix[t][-1] = rng.gauss(planted_sd * sd, sd * 0.2)
    for t in range(half, n_obs):
        matrix[t][-1] = rng.gauss(-planted_sd * sd, sd * 0.2)
    return matrix


class NoiseStrategy(Strategy):
    """A strategy with parameters and no edge. Signals come from a seeded RNG.

    ``seed`` is a parameter like any other, so a grid of seeds is a grid of configurations
    — which is exactly the situation the deflated Sharpe ratio exists to catch. Because the
    signals are independent of price, any configuration that looks profitable in-sample did
    so by chance.
    """

    name = "noise_control"

    seed: int = 1
    probability: float = 0.02
    stop_pips: float = 50.0
    target_pips: float = 100.0

    def get_required_history_length(self) -> int:
        return 2

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        # Deterministic function of (seed, timestamp) — no price information at all.
        rng = random.Random(f"{self.seed}:{candle.symbol}:{candle.timestamp.isoformat()}")
        if rng.random() >= self.probability:
            return []

        pip = 0.0001 if candle.close < 20 else 0.01      # EURUSD ~1.1, USDJPY ~157
        direction = Direction.LONG if rng.random() < 0.5 else Direction.SHORT
        sign = 1.0 if direction is Direction.LONG else -1.0
        stop = candle.close - sign * self.stop_pips * pip
        target = candle.close + sign * self.target_pips * pip
        return [self.signal(
            symbol=candle.symbol, direction=direction, strength=1.0,
            timestamp=candle.timestamp, suggested_sl=stop, suggested_tp=target,
            metadata={"control": "noise", "seed": self.seed},
        )]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
