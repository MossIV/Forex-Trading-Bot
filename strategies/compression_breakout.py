"""Chop -> volume expansion -> correction.

The setup, stated as the four things that have to happen in order:

1. **Chop.** The market has gone nowhere for a while. Measured with Kaufman's efficiency
   ratio, not merely "small range" — a market can cover a wide range while making no net
   progress, and that sideways thrash is what leaves the resting orders that a breakout eats.
   The box must also be *contained*, expressed in ATR so one threshold works across pairs.
2. **A decisive candle.** One bar that travels far relative to ATR, closes near its extreme
   (a real body, not a wick), and does it **on heavy activity** — tick volume well above its
   recent average. Direction is the candle's, and the pattern is symmetric: an up candle and
   a down candle are handled by the same code.
3. **A correction.** Price retraces into the impulse. The entry is *on the retracement*, not
   on the breakout bar — chasing the breakout pays the worst price of the sequence.
4. **A structural stop.** The stop sits beyond the impulse's origin — the far end of the move
   that started it — not at a fixed number of pips. If the origin is taken out, the impulse
   failed and the idea is void.

**Honest limitations, stated rather than buried:**

* **Volume here is tick activity, not traded volume.** FX has no central exchange, so what the
  broker reports (and what this backtest uses) is a count of price updates. It correlates with
  real activity but it is not the same thing, and no amount of modelling fixes that.
* **This is a discretionary pattern made mechanical.** Every threshold below is a judgement.
  The point of the search is to find out whether the pattern survives being made explicit, not
  to prove it works — and the fold scoring exists precisely so that a parameter which merely
  fits the sample is visible as such.
"""

from __future__ import annotations

from typing import Any

from core.contracts import Candle, Direction, Signal, Timeframe
from strategies.base import Strategy
from strategies.indicators import (
    atr,
    efficiency_ratio,
    range_ratio,
    rolling_high,
    rolling_low,
    volume_ratio,
)


class CompressionPullback(Strategy):
    """Chop, then a volume-backed expansion candle, then buy the correction."""

    name = "compression_pullback"

    # ---- the chop -------------------------------------------------------- #
    #: Bars in the compression box.
    compression_bars: int = 12
    #: Efficiency ratio at or below this counts as choppy. 0.35 means the market net-travelled
    #: under a third of the ground it covered.
    max_efficiency: float = 0.35
    #: Box height ceiling, in ATRs. Compression means *contained*, not merely choppy — a wide
    #: thrash is not a coiled spring.
    max_box_atr: float = 3.0

    # ---- the decisive candle --------------------------------------------- #
    #: The bar's range as a multiple of ATR.
    expansion_ratio: float = 1.8
    #: Volume versus the mean of the preceding bars.
    min_volume_ratio: float = 1.5
    #: Body as a fraction of the bar's range — rejects long-wicked indecision bars.
    min_body_fraction: float = 0.55

    # ---- the correction --------------------------------------------------- #
    #: Retracement band, as a fraction of the impulse. Classic pullback zone; entering above
    #: 0.786 means the impulse is most of the way undone.
    pullback_min: float = 0.236
    pullback_max: float = 0.786
    #: How many bars the correction may take before the setup is dropped.
    pullback_bars: int = 5

    # ---- the trade -------------------------------------------------------- #
    #: Structural stop, this much ATR beyond the impulse's origin.
    stop_buffer_atr: float = 0.25
    #: Take-profit as a multiple of the risk. 1.5 means the trade needs a 40% hit rate on
    #: this geometry before costs.
    target_rr: float = 1.5

    #: Indicator lookback for ATR and the volume baseline.
    lookback: int = 20

    def get_required_history_length(self) -> int:
        return self.lookback + self.compression_bars + 2

    # ------------------------------------------------------------------ #
    def on_init(self, context: Any) -> None:
        # One pending impulse per symbol; a new one replaces an unfinished one.
        self._pending: dict[str, dict[str, Any]] = {}

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        required = self.get_required_history_length()
        if len(history) < required:
            return []
        if not hasattr(self, "_pending"):
            self._pending = {}

        # **ONLY THE TRAILING WINDOW.** `required` bars is everything this strategy reads, but
        # the engine hands over the whole history — so computing indicators over all of it
        # makes the strategy **O(n^2)**. That was survivable at 8,500 H4 bars (~72M operations)
        # and fatal at 60,000 M15 bars (~3.6B): the first M15 run burned 1h40m of CPU without
        # finishing a single variant, which is exactly the timeframe D-051 and D-053 identified
        # as the one that matters. Trimming here keeps the cost linear in bars, and does not
        # change the Strategy contract for anyone else.
        window = history[-required:]
        symbol = candle.symbol
        highs = [c.high for c in window]
        lows = [c.low for c in window]
        closes = [c.close for c in window]
        volumes = [c.volume for c in window]

        atr_values = atr(highs, lows, closes, self.lookback)
        atr_now = atr_values[-1]
        if atr_now is None or atr_now <= 0:
            return []

        reason = self._pending.get(symbol)
        if reason is not None:
            return self._maybe_enter(candle, reason, atr_now)

        # The impulse bar must be measured against the volatility that existed BEFORE it.
        # Using the ATR that includes it lets a large bar raise its own baseline and shrink
        # its own expansion reading — the same self-reference that `volume_ratio` avoids by
        # averaging the preceding bars, and that the box avoids by excluding this bar.
        atr_before = atr_values[-2] if len(atr_values) > 1 else None
        if atr_before is None or atr_before <= 0:
            return []

        impulse = self._detect_impulse(window, highs, lows, closes, volumes,
                                       atr_before, atr_now)
        if impulse is not None:
            self._pending[symbol] = impulse
        return []

    # ------------------------------------------------------------------ #
    def _detect_impulse(
        self, history: list[Candle], highs: list[float], lows: list[float],
        closes: list[float], volumes: list[float], atr_before: float, atr_now: float,
    ) -> dict[str, Any] | None:
        """Is the just-closed bar the decisive candle out of a chop?"""
        candle = history[-1]

        # -- the chop: measured on the bars BEFORE this one ---------------- #
        # The expansion bar itself is excluded on purpose. Including it would let a single
        # big candle both break the box and define it, which is circular: the box would
        # always contain the breakout.
        prior_closes = closes[:-1]
        window = prior_closes[-(self.compression_bars + 1):]
        if len(window) < self.compression_bars + 1:
            return None
        efficiency = efficiency_ratio(window, self.compression_bars)[-1]
        if efficiency is None or efficiency > self.max_efficiency:
            return None

        box_highs = rolling_high(highs[:-1], self.compression_bars)
        box_lows = rolling_low(lows[:-1], self.compression_bars)
        box_high, box_low = box_highs[-1], box_lows[-1]
        if box_high is None or box_low is None:
            return None
        if (box_high - box_low) / atr_before > self.max_box_atr:
            return None

        # -- the decisive candle ------------------------------------------- #
        bar_range = candle.high - candle.low
        if bar_range <= 0:
            return None
        if bar_range / atr_before < self.expansion_ratio:
            return None

        body = abs(candle.close - candle.open)
        if body / bar_range < self.min_body_fraction:
            return None

        ratios = volume_ratio(volumes, self.lookback)
        volume_now = ratios[-1] if ratios else None
        if volume_now is None or volume_now < self.min_volume_ratio:
            return None

        # A doji with a big range is not a direction. Require the body to agree with the close.
        if candle.close > candle.open:
            direction = Direction.LONG
        elif candle.close < candle.open:
            direction = Direction.SHORT
        else:
            return None

        # The origin is the far end: for a long, the neutral point the move started from.
        # Taking the box edge and the impulse low together covers both a gap-through and a
        # spring, and the stop goes beyond whichever is further away.
        if direction is Direction.LONG:
            origin = min(box_low, candle.low)
            extreme = candle.high
        else:
            origin = max(box_high, candle.high)
            extreme = candle.low

        span = abs(extreme - origin)
        if span <= 0:
            return None

        return {
            "direction": direction,
            "origin": origin,
            "extreme": extreme,
            "span": span,
            "started": candle.timestamp,
            "waited": 0,
            "efficiency": efficiency,
            "volume_ratio": volume_now,
        }

    # ------------------------------------------------------------------ #
    def _maybe_enter(
        self, candle: Candle, reason: dict[str, Any], atr_now: float
    ) -> list[Signal]:
        """Look for the correction into a live impulse."""
        symbol = candle.symbol
        reason["waited"] += 1
        if reason["waited"] > self.pullback_bars:
            self._pending.pop(symbol, None)
            return []

        direction: Direction = reason["direction"]
        origin, extreme, span = reason["origin"], reason["extreme"], reason["span"]

        # How far the impulse has been given back, as a fraction of its own span.
        if direction is Direction.LONG:
            retraced = (extreme - candle.close) / span
        else:
            retraced = (candle.close - extreme) / span

        if not (self.pullback_min <= retraced <= self.pullback_max):
            return []

        # Do not enter a bar that has already taken the origin out: the impulse failed.
        if direction is Direction.LONG and candle.low <= origin:
            self._pending.pop(symbol, None)
            return []
        if direction is Direction.SHORT and candle.high >= origin:
            self._pending.pop(symbol, None)
            return []

        buffer = self.stop_buffer_atr * atr_now
        if direction is Direction.LONG:
            stop = origin - buffer
            risk = candle.close - stop
            target = candle.close + self.target_rr * risk
        else:
            stop = origin + buffer
            risk = stop - candle.close
            target = candle.close - self.target_rr * risk

        if risk <= 0:
            return []

        self._pending.pop(symbol, None)
        return [self.signal(
            symbol=symbol, direction=direction, strength=1.0,
            timestamp=candle.timestamp, suggested_sl=stop, suggested_tp=target,
            metadata={
                "setup": "compression_pullback",
                "retraced": round(retraced, 4),
                "impulse_span_atr": round(span / atr_now, 2),
                "impulse_efficiency": round(reason["efficiency"], 4),
                "impulse_volume_ratio": round(reason["volume_ratio"], 2),
                "bars_waited": reason["waited"],
            },
        )]

    def describe(self) -> str:
        return (
            f"{self.name}: chop (ER<={self.max_efficiency}, box<={self.max_box_atr} ATR) -> "
            f"expansion (>={self.expansion_ratio} ATR, vol>={self.min_volume_ratio}x, "
            f"body>={self.min_body_fraction}) -> pullback "
            f"[{self.pullback_min}, {self.pullback_max}] within {self.pullback_bars} bars, "
            f"stop {self.stop_buffer_atr} ATR past origin, {self.target_rr}R target"
        )


__all__ = ["CompressionPullback"]
