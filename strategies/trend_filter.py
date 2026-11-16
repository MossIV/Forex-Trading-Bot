"""Only take signals that agree with the higher timeframe.

**The defect this exists to fix.** The compression-pullback pattern asks "is this market
coiled and releasing?" and never asks *in which direction it should care*. So it takes long
and short breakouts indiscriminately, including against the prevailing trend, and roughly half
its signals fight the market. That is a mechanism, not a guess about performance, and a trend
filter is the matching fix.

**It slots in as a `StrategyFilter`**, which means the engine needs no change at all: the
existing `FilteredStrategy` already calls `judge(signal, candle)` on every signal.

**The look-ahead rule is enforced by construction.** Every reading comes from
`HigherTimeframeSeries.closes_up_to`, which returns only bars that had **already closed**. The
filter physically cannot see an in-progress higher-timeframe bar, so the usual multi-timeframe
fiction is not available to it — see `tests/test_timeframe_context.py`, which asserts that
appending the future does not change the present.

**Trend is measured two ways and both can be required:**

* **Side** — is price above or below the higher-timeframe EMA?
* **Slope** — has that EMA actually moved, or is it flat?

Slope is expressed as a **relative** change (a fraction of the EMA's own level), not in pips,
so one threshold works across a JPY pair and a USD pair without a per-symbol table.

A flat higher timeframe is a **veto**, not a pass. "No trend" means the filter has nothing in
favour of the trade, and the whole point is to trade only with a trend.
"""

from __future__ import annotations

from typing import Any

from core.contracts import Candle, Direction, Signal
from core.timeframe_context import HigherTimeframeSeries, closes_at
from strategies.filters import FilterVerdict, StrategyFilter
from strategies.indicators import ema

__all__ = ["TrendFilter"]


class TrendFilter(StrategyFilter):
    """Veto a signal that disagrees with the higher-timeframe trend."""

    name = "trend"

    def __init__(
        self,
        higher: HigherTimeframeSeries,
        *,
        ema_period: int = 50,
        slope_lookback: int = 5,
        min_slope: float = 0.0,
        require_slope: bool = True,
        require_price_side: bool = True,
    ) -> None:
        if ema_period < 1:
            raise ValueError(f"ema_period must be >= 1, got {ema_period}")
        if slope_lookback < 1:
            raise ValueError(f"slope_lookback must be >= 1, got {slope_lookback}")
        self.higher = higher
        self.ema_period = ema_period
        self.slope_lookback = slope_lookback
        self.min_slope = min_slope
        self.require_slope = require_slope
        self.require_price_side = require_price_side

    # ------------------------------------------------------------------ #
    def _trend_at(self, when: Any) -> dict[str, Any] | None:
        """The higher-timeframe state as of ``when``, or ``None`` if there is not enough.

        ``None`` covers both "no bar has closed yet" and "not enough closed bars for the EMA"
        — both mean *no opinion*, which is different from *no trend*.
        """
        history = self.higher.closes_up_to(when)
        needed = self.ema_period + self.slope_lookback
        if len(history) < needed:
            return None

        closes = [bar.close for bar in history]
        averages = ema(closes, self.ema_period)
        now, then = averages[-1], averages[-1 - self.slope_lookback]
        if now is None or then is None or then <= 0:
            return None

        relative_slope = (now - then) / then
        return {
            "last_close": closes[-1],
            "ema": now,
            "slope": relative_slope,
            "bars": len(history),
            "as_of": history[-1].timestamp,
        }

    def judge(self, signal: Signal, candle: Candle) -> FilterVerdict:
        # The execution bar has just closed, so that is the moment of decision. Using its
        # open instead would understate what is knowable and make the filter needlessly lag.
        moment = closes_at(candle, candle.timeframe)
        state = self._trend_at(moment)
        if state is None:
            return FilterVerdict(
                allowed=True, reason="no_opinion",
                detail={"why": "not enough closed higher-timeframe bars yet"},
            )

        slope = state["slope"]
        price_above = state["last_close"] > state["ema"]
        trend_up = slope > self.min_slope
        trend_down = slope < -self.min_slope

        detail = {
            "higher": self.higher.timeframe.value,
            "higher_as_of": f"{state['as_of']:%Y-%m-%d %H:%M}",
            "slope": round(slope, 6),
            "price_above_ema": price_above,
        }

        if not trend_up and not trend_down:
            return FilterVerdict(allowed=False, reason="higher_flat", detail=detail)

        wants_long = signal.direction is Direction.LONG
        if self.require_slope and ((wants_long and not trend_up) or (not wants_long and not trend_down)):
            return FilterVerdict(allowed=False, reason="against_higher_slope", detail=detail)
        if self.require_price_side and (wants_long != price_above):
            return FilterVerdict(allowed=False, reason="wrong_side_of_higher_ema", detail=detail)

        return FilterVerdict(allowed=True, reason="with_higher_trend", detail=detail)

    def describe(self) -> str:
        parts = [f"{self.higher.timeframe.value} EMA{self.ema_period}"]
        if self.require_slope:
            parts.append(f"slope over {self.slope_lookback} bars > {self.min_slope}")
        if self.require_price_side:
            parts.append("price on the correct side")
        return f"trend({', '.join(parts)})"
