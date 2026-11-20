"""Time-series momentum: follow each pair's own trend, on a long look-back.

**Why this family, and why now.** The research anchor is unusually specific (research/01):

    post-cost FX momentum returns *increase* as you lengthen the look-back to ~6 months; fast
    strategies are "too costly for even small portfolios."

and D1 is rated *"lowest turnover, most robust evidence base (academic signals are monthly/D1)"*.

That is the opposite end of the design space from the compression-pullback pattern, which is
the point. Every failure so far came from the same place — **cost per unit of edge**. A
short-look-back pattern trades often and each trade must clear ~1–2 pips before it earns
anything; on 1,192 M15 trades that drag was the whole result (D-055). A long look-back trades
rarely, holds for months, and pays that spread a handful of times a year instead of a handful
of times a week.

**The mechanism is deliberately the simplest thing that could work:** if the pair is up over
the look-back, be long; if down, be short; hold until it flips. No filters, no confirmation,
no thresholds to tune. If a family this plain cannot survive the costs, the lesson is about the
costs, and adding cleverness would only obscure that.

**Requires ``exit_on_reverse``.** A trend system must leave when the trend flips, and the
engine otherwise exits only on price or time. That support was added for this (see
``BacktestConfig.exit_on_reverse``).

**What this is not.** It is not a claim of edge. Time-series momentum is one of the most
replicated FX anomalies in the literature, which raises the prior — and replication in the
literature is exactly the sort of thing that can be true in a paper and still be eaten by
retail spreads. The harness decides.
"""

from __future__ import annotations

from typing import Any

from core.contracts import Candle, Direction, Signal, Timeframe
from strategies.base import Strategy
from strategies.indicators import atr
from strategies.schedule import rebalance_due_bars

__all__ = ["TimeSeriesMomentum"]


class TimeSeriesMomentum(Strategy):
    """Long when the look-back return is positive, short when negative, hold until it flips."""

    name = "tsmom"

    #: Bars of look-back for the momentum signal. On D1, 252 is about twelve months — long by
    #: design, because the research says the edge grows with the look-back and the costs fall.
    lookback: int = 252

    #: Minimum absolute return to take a position, as a fraction. A deadband: a pair that has
    #: gone nowhere over a year is not trending, and trading it pays the spread for nothing.
    entry_threshold: float = 0.0

    #: Bars between signal evaluations. 1 = every bar. Raising it is the direct lever on
    #: turnover, and turnover is what has killed every candidate so far.
    rebalance_days: int = 1

    #: ATR period for sizing the stop and target.
    atr_period: int = 20

    #: Stop distance in ATRs. **Wide on purpose**: a trend system stopped out by ordinary
    #: noise is a cost generator, and the reversal exit is the real exit.
    stop_atr: float = 4.0

    #: Target distance in ATRs. Far, so the position is normally closed by a reversal rather
    #: than by the target.
    target_atr: float = 12.0

    def get_required_history_length(self) -> int:
        return max(self.lookback, self.atr_period) + 2

    # ------------------------------------------------------------------ #
    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        required = self.get_required_history_length()
        if len(history) < required:
            return []

        # Trimmed to the declared window, for the same reason the pattern is: reading the
        # whole history each bar is O(n^2), and on D1 across six pairs over twenty years that
        # is not a theoretical concern.
        window = history[-required:]

        # Rebalance schedule. The signal only needs recomputing every `rebalance_days`; the
        # engine holds the position in between, and the reversal exit is checked on the bars
        # the strategy does speak. The rule lives in `strategies/schedule.py` — one definition,
        # shared with carry and cross_sectional, and anchored to the BAR COUNT here so the
        # published carry/tsmom numbers stay reproducible. See that module for the trade-off.
        if not rebalance_due_bars(len(history), self.rebalance_days):
            return []

        closes = [c.close for c in window]
        past = closes[-1 - self.lookback]
        if past <= 0:
            return []
        momentum = closes[-1] / past - 1.0

        if abs(momentum) < self.entry_threshold:
            return []

        highs = [c.high for c in window]
        lows = [c.low for c in window]
        atr_values = atr(highs, lows, closes, self.atr_period)
        atr_now = atr_values[-1]
        if atr_now is None or atr_now <= 0:
            return []

        direction = Direction.LONG if momentum > 0 else Direction.SHORT
        if direction is Direction.LONG:
            stop = candle.close - self.stop_atr * atr_now
            target = candle.close + self.target_atr * atr_now
        else:
            stop = candle.close + self.stop_atr * atr_now
            target = candle.close - self.target_atr * atr_now

        return [self.signal(
            symbol=candle.symbol, direction=direction, strength=1.0,
            timestamp=candle.timestamp, suggested_sl=stop, suggested_tp=target,
            metadata={
                "setup": "tsmom",
                "lookback_bars": self.lookback,
                "momentum": round(momentum, 6),
                "atr": round(atr_now, 8),
            },
        )]

    def describe(self) -> str:
        return (f"{self.name}: {self.lookback}-bar momentum, threshold "
                f"{self.entry_threshold}, rebalance every {self.rebalance_days} bars, "
                f"stop {self.stop_atr} ATR / target {self.target_atr} ATR")
