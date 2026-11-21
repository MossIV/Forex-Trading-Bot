"""Donchian channel breakout: low-turnover trend following with uncapped winners.

**Why this family.** Both ``ma_crossover`` and ``bollinger_meanrev`` suffered from high
turnover on H4 (1,679 and 3,065 trades over 5.5 years), where spread alone exceeded gross
P&L, and ``ma_crossover`` capped trend winners with a fixed 3×ATR target. A Donchian
breakout enters only when price clears the highest high or lowest low of the prior
``entry_period`` bars — cutting turnover by ~3× — and relies on ``exit_on_reverse``
and/or a Chandelier ATR trailing stop rather than a tight take-profit ceiling.

**Strict look-ahead discipline.** The breakout channel is computed exclusively over the
``entry_period`` bars *preceding* the current bar (``highs[-1 - entry_period : -1]``).
Including the current bar would make ``close > prior_high`` structurally impossible and
silently emit zero signals.
"""

from __future__ import annotations

from core.contracts import Candle, Direction, Signal
from strategies.base import Strategy
from strategies.indicators import atr

__all__ = ["DonchianBreakout"]


class DonchianBreakout(Strategy):
    """Long on a close above the prior N-bar high, short below the prior N-bar low."""

    name = "donchian"

    #: Number of preceding bars defining the breakout channel.
    entry_period: int = 55

    #: ATR period used to place the initial protective stop and far target.
    atr_period: int = 20

    #: Initial stop distance in ATRs.
    stop_atr: float = 2.0

    #: Far take-profit in ATRs so trend exits come from reversal or trailing stop.
    target_atr: float = 12.0

    #: Cap the longer of stop/target at this fraction of price (same safety rail as carry).
    max_distance_fraction: float = 0.5

    def get_required_history_length(self) -> int:
        # +1 for the current bar, +1 for ATR's prior close.
        return max(self.entry_period, self.atr_period + 1) + 2

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        required = self.get_required_history_length()
        if len(history) < required:
            return []

        # Bounded window only — never iterate over the full growing history (O(n^2)).
        window = history[-required:]
        highs = [c.high for c in window]
        lows = [c.low for c in window]
        closes = [c.close for c in window]

        prior_high = max(highs[-1 - self.entry_period: -1])
        prior_low = min(lows[-1 - self.entry_period: -1])

        if candle.close > prior_high:
            direction = Direction.LONG
        elif candle.close < prior_low:
            direction = Direction.SHORT
        else:
            return []

        atr_slice_len = self.atr_period + 2
        atr_values = atr(
            highs[-atr_slice_len:],
            lows[-atr_slice_len:],
            closes[-atr_slice_len:],
            self.atr_period,
        )
        atr_now = atr_values[-1]
        if atr_now is None or atr_now <= 0:
            return []

        cap = self.max_distance_fraction * candle.close
        longest = max(self.stop_atr, self.target_atr) * atr_now
        scale = min(1.0, cap / longest) if longest > 0 else 1.0
        stop_distance = self.stop_atr * atr_now * scale
        target_distance = self.target_atr * atr_now * scale

        if direction is Direction.LONG:
            stop = candle.close - stop_distance
            target = candle.close + target_distance
        else:
            stop = candle.close + stop_distance
            target = candle.close - target_distance

        if stop <= 0 or target <= 0:
            return []

        return [self.signal(
            symbol=candle.symbol,
            direction=direction,
            strength=1.0,
            timestamp=candle.timestamp,
            suggested_sl=stop,
            suggested_tp=target,
            metadata={
                "setup": "donchian",
                "entry_period": self.entry_period,
                "prior_high": round(prior_high, 6),
                "prior_low": round(prior_low, 6),
                "atr": round(atr_now, 8),
            },
        )]

    def describe(self) -> str:
        return (f"{self.name}: {self.entry_period}-bar channel breakout, "
                f"stop {self.stop_atr} ATR / target {self.target_atr} ATR")
