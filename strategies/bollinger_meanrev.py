"""Reference strategy 2 of 2: Bollinger Band mean reversion.

Evidence base: mean reversion is the diversifier against trend — the two are
negatively correlated (~-0.53), which is the property that makes a *portfolio* of
strategies worth more than either alone (research doc 01, Asness et al.).

**Signal direction is inverted relative to intuition, and that is the point.**
Price *below* the lower band means "oversold" and produces a **LONG**; price *above*
the upper band produces a **SHORT**. Reading it the other way is the classic
mean-reversion bug (D-001 backtest pitfall 2), and it would look plausible for a
long time before showing up as a losing equity curve.

Payoff structure differs from trend following in a way that matters operationally:
this wins often but carries a fat left tail, so win rate alone is a misleading
measure of it.
"""

from __future__ import annotations

from typing import Any

from core.contracts import Candle, Direction, Signal
from strategies.base import Strategy
from strategies.indicators import atr, bollinger_bands

__all__ = ["BollingerMeanReversion"]


class BollingerMeanReversion(Strategy):
    """Buy below the lower band, sell above the upper band."""

    name = "bollinger_meanrev"

    period: int = 20
    num_std: float = 2.0
    atr_period: int = 14
    atr_stop_multiple: float = 1.5
    atr_target_multiple: float = 2.0
    #: Reject a band touch when the bar has already travelled this much of the band
    #: width — the move is already extended and the edge is thinner.
    max_extension_fraction: float = 1.0

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if self.num_std <= 0:
            raise ValueError(f"num_std must be > 0, got {self.num_std}")

    def get_required_history_length(self) -> int:
        return max(self.period, self.atr_period + 1) + 1

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        need = self.get_required_history_length()
        if len(history) < need:
            return []
        window = history[-need:]

        closes = [c.close for c in window]
        upper, middle, lower = bollinger_bands(closes, self.period, self.num_std)
        if None in (upper[-1], lower[-1], middle[-1]):
            return []

        band_width = upper[-1] - lower[-1]      # type: ignore[operator]
        if band_width <= 0:
            return []

        close = candle.close
        if close < lower[-1]:                   # oversold -> LONG
            direction = Direction.LONG
            deviation = (lower[-1] - close) / band_width      # type: ignore[operator]
        elif close > upper[-1]:                 # overbought -> SHORT
            direction = Direction.SHORT
            deviation = (close - upper[-1]) / band_width      # type: ignore[operator]
        else:
            return []

        if deviation > self.max_extension_fraction:
            return []

        levels = self._levels(window, direction, entry=close)
        if levels is None:
            return []
        stop_loss, take_profit, atr_value = levels

        return [self.signal(
            symbol=candle.symbol,
            direction=direction,
            strength=min(1.0, deviation + 0.2),
            timestamp=candle.timestamp,
            suggested_sl=stop_loss,
            suggested_tp=take_profit,
            metadata={
                "upper": upper[-1], "middle": middle[-1], "lower": lower[-1],
                "band_width": band_width, "atr": atr_value,
                "period": self.period, "num_std": self.num_std,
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
