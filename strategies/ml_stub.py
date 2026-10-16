"""Reference strategy 3: a deliberately trivial ML-shaped stub.

**This is a stub, not a model.** It exists for one reason: to prove the `Strategy`
interface accepts a *non-technical* strategy, where signals come from a feature
vector fed to a callable rather than from an indicator rule.

Why it is a stub and not a real model: research doc 04 shows that as few as **7
independent configurations** can manufacture an in-sample Sharpe of 1.0 when the
true out-of-sample Sharpe is zero. A model trained before the validation harness
(Phase 4) exists would be unfalsifiable — we would have no way to know whether it
had learned anything. So the interface is proven here, and any real model waits for
Phase 4.

Replacing ``model`` with a real predictor is the only change needed to make this
genuine; the plumbing around it is the part under test.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Mapping, Sequence

from core.contracts import Candle, Direction, Signal
from strategies.base import Strategy
from strategies.indicators import atr

__all__ = ["MlStub", "default_model"]

#: Feature vector -> score in [-1, 1]. Positive is long, negative is short.
ModelCallable = Callable[[Sequence[float]], float]


def default_model(features: Sequence[float]) -> float:
    """A placeholder 'model': the change in momentum over the last two returns.

    **Not a predictor and not claimed to be one.** The score is scaled so the small
    return differences typical of FX bars map onto a decisive range — an earlier
    version returned the raw difference, which almost always fell under
    ``min_confidence`` and made the stub emit nothing at all. A stub that never fires
    proves nothing about the interface it exists to exercise.

    Deterministic, so tests can assert on it.
    """
    if len(features) < 2:
        return 0.0
    return math.tanh(500.0 * (features[-1] - features[-2]))


class MlStub(Strategy):
    """Emits signals from a feature vector via an injected callable."""

    name = "ml_stub"

    lookback: int = 20
    atr_period: int = 14
    atr_stop_multiple: float = 1.5
    atr_target_multiple: float = 3.0
    #: Score magnitude below which the model is considered undecided.
    min_confidence: float = 0.1

    def __init__(self, *, model: ModelCallable | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.model: ModelCallable = model or default_model

    def get_required_history_length(self) -> int:
        return max(self.lookback, self.atr_period + 1) + 1

    def build_features(self, window: list[Candle]) -> list[float]:
        """Simple returns over the window — the stub's entire feature set."""
        closes = [c.close for c in window]
        return [
            (closes[i] - closes[i - 1]) / closes[i - 1]
            for i in range(1, len(closes))
            if closes[i - 1]
        ]

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        need = self.get_required_history_length()
        if len(history) < need:
            return []
        window = history[-need:]

        features = self.build_features(window)
        if len(features) < 2:
            return []

        score = float(self.model(features))
        if abs(score) < self.min_confidence:
            return []

        direction = Direction.LONG if score > 0 else Direction.SHORT
        levels = self._levels(window, direction, entry=candle.close)
        if levels is None:
            return []
        stop_loss, take_profit, atr_value = levels

        return [self.signal(
            symbol=candle.symbol,
            direction=direction,
            strength=min(1.0, abs(score)),
            timestamp=candle.timestamp,
            suggested_sl=stop_loss,
            suggested_tp=take_profit,
            metadata={
                "model_score": score,
                "feature_count": len(features),
                "atr": atr_value,
                "model": getattr(self.model, "__name__", type(self.model).__name__),
            },
        )]

    def _levels(
        self, window: list[Candle], direction: Direction, entry: float
    ) -> tuple[float, float, float] | None:
        values = atr(
            [c.high for c in window], [c.low for c in window], [c.close for c in window],
            self.atr_period,
        )
        atr_value = values[-1]
        if atr_value is None or atr_value <= 0:
            return None
        stop_distance = self.atr_stop_multiple * atr_value
        target_distance = self.atr_target_multiple * atr_value
        if direction is Direction.LONG:
            return entry - stop_distance, entry + target_distance, atr_value
        return entry + stop_distance, entry - target_distance, atr_value
