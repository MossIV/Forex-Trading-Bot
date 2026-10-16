"""Reference strategy 1 of 2: moving-average crossover (trend following).

Evidence base: time-series momentum is the best-evidenced and most cost-robust FX
edge available to a retail bot (research doc 01; Hurst/Ooi/Pedersen). Slow signals
mean low turnover, so cost consumes a small fraction of the move.

**SL/TP are mandatory here.** In the prior project the MA crossover emitted signals
with no SL/TP, the risk manager rejected every one, and the bot produced **zero
trades** while looking perfectly healthy. ATR-based levels are not optional garnish
(R-8.2, D-001 lesson 2).
"""

from __future__ import annotations

from typing import Any

from core.contracts import Candle, Direction, Signal, Timeframe
from strategies.base import Strategy
from strategies.indicators import atr, sma

__all__ = ["MaCrossover"]


class MaCrossover(Strategy):
    """Long when fast crosses above slow, short when it crosses below."""

    name = "ma_crossover"

    fast_period: int = 12
    slow_period: int = 26
    atr_period: int = 14
    atr_stop_multiple: float = 1.5
    atr_target_multiple: float = 3.0

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self.fast_period >= self.slow_period:
            raise ValueError(
                f"fast_period ({self.fast_period}) must be < slow_period ({self.slow_period})"
            )

    def get_required_history_length(self) -> int:
        # Two extra bars: one for the previous SMA pair (to detect a cross) and one
        # for ATR's previous close.
        return max(self.slow_period, self.atr_period + 1) + 2

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        need = self.get_required_history_length()
        if len(history) < need:
            return []
        # A bounded window, not history[:index] — recomputing over a growing slice
        # is O(n^2) and made multi-year backtests unusable.
        window = history[-need:]

        closes = [c.close for c in window]
        fast = sma(closes, self.fast_period)
        slow = sma(closes, self.slow_period)

        if None in (fast[-1], fast[-2], slow[-1], slow[-2]):
            return []

        previous_gap = fast[-2] - slow[-2]      # type: ignore[operator]
        current_gap = fast[-1] - slow[-1]       # type: ignore[operator]

        if previous_gap <= 0 < current_gap:
            direction = Direction.LONG
        elif previous_gap >= 0 > current_gap:
            direction = Direction.SHORT
        else:
            return []

        levels = self._levels(window, direction, entry=candle.close)
        if levels is None:
            return []
        stop_loss, take_profit, atr_value = levels

        # Confidence from how far apart the averages are, measured in ATRs.
        separation = abs(current_gap) / atr_value if atr_value else 0.0

        return [self.signal(
            symbol=candle.symbol,
            direction=direction,
            strength=min(1.0, separation),
            timestamp=candle.timestamp,
            suggested_sl=stop_loss,
            suggested_tp=take_profit,
            metadata={
                "fast": fast[-1], "slow": slow[-1], "atr": atr_value,
                "fast_period": self.fast_period, "slow_period": self.slow_period,
            },
        )]

    def _levels(
        self, window: list[Candle], direction: Direction, entry: float
    ) -> tuple[float, float, float] | None:
        """ATR-derived stop and target. Returns None if ATR is not available yet."""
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
