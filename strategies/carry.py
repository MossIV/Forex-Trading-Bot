"""Carry: be paid to hold, rather than paid to be right about direction.

**Why this family, after two failures.** The compression-pullback pattern and time-series
momentum both died of the same thing — they are *directional* bets, and direction is expensive
at retail costs. Carry is a different mechanism: you are paid the interest differential for as
long as you hold, so the position earns while it sits. That makes it the first family here whose
return does not depend on predicting a move.

The research names it explicitly: D1 is rated *"very good for trend/carry"*, and carry was
measured at **40–46% of all costs** on the trades this project actually took (D-036) — meaning
it has been the dominant term in every result so far, and has never been the *subject* of one.

**The signal is the broker's own swap schedule.** Not an interest-rate feed, not a proxy: the
per-symbol ``swapLong``/``swapShort`` values from the symbol records, which are the numbers the
account is actually charged. They are measured, not assumed.

**Measured on this account** (pips per night; **positive means the account receives**):

    USDJPY  long  RECEIVES 0.71      EURUSD  short RECEIVES 0.17
    EURJPY  long  RECEIVES 0.26      GBPUSD  both sides charge  -> skipped
    USDCAD  long  RECEIVES 0.21      AUDUSD  long charges 0.01   -> marginal

which is a long-USD basket against JPY and EUR — what a 2022–2024 rate differential looks like.

**The sign convention is the single most likely thing to be wrong here, and it was.** The first
version negated the broker's values, inverting the strategy so it held the *charged* side of
every pair; the run lost ~2,800 NZD with a 168% drawdown. The test meant to guard the
convention asserted the same inverted reading and passed. The convention is now checked against
the **engine** — the only place that settles it — in `test_carry.py`.

**What this is not.** It is not a claim that carry works. It is a documented FX factor with a
well-known failure mode: carry crashes. The returns are negatively skewed, because a basket that
earns a little each day loses a great deal when the funding currency rallies. That shape is
exactly what the deflated Sharpe penalises and what the drawdown gate should catch — so the
harness is well suited to judging it, which is not true of every family.

**Wide stops on purpose.** Carry is not a directional bet and should not be stopped out by the
noise it is not trying to predict; the reversal exit is the real exit, and it fires when the
paid side flips.
"""

from __future__ import annotations

from typing import Any

from core.contracts import Candle, Direction, Signal, Timeframe
from costs.model import CostModel
from strategies.base import Strategy
from strategies.indicators import atr
from strategies.schedule import rebalance_due_bars

__all__ = ["CarryStrategy"]


class CarryStrategy(Strategy):
    """Hold the side of each pair that is paid, and keep holding while it stays paid."""

    name = "carry"

    #: Minimum carry to take a position, in pips per night. A deadband: a pair whose best side
    #: pays a hundredth of a pip is not carrying anything, and trading it pays a spread for
    #: nothing. AUDUSD long is the marginal case at 0.01.
    min_carry_pips: float = 0.05

    #: Bars between signal evaluations. Carry changes slowly, so re-checking daily is wasteful.
    rebalance_days: int = 21

    #: ATR period for sizing the stop and target.
    atr_period: int = 20

    #: Stop distance in ATRs. **Wide**: carry is not trying to predict direction, so a tight
    #: stop would convert ordinary noise into a loss on a position that was working.
    stop_atr: float = 6.0

    #: Target distance in ATRs. Far, so the position is normally closed by a reversal.
    target_atr: float = 18.0

    #: The **longer** of the two distances can never exceed this fraction of price, and the
    #: other is scaled with it so the reward:risk ratio is preserved.
    #:
    #: An ATR multiple is unbounded in a way a price is not. AUDUSD in late 2008 sat near 0.60
    #: with an ATR around 0.035, so 18×ATR is **0.63 — further than the price itself**, and the
    #: target comes out negative. `Signal` correctly refuses a non-positive level, which is how
    #: this surfaced: as a crash rather than as a silent nonsense order. Capping keeps the
    #: geometry meaningful in exactly the stressed regimes a carry basket has to survive.
    max_distance_fraction: float = 0.5

    def __init__(self, costs: CostModel, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.costs = costs

    def get_required_history_length(self) -> int:
        return self.atr_period + 2

    # ------------------------------------------------------------------ #
    def carry_pips(self, symbol: str) -> tuple[float, float]:
        """``(paid_to_be_long, paid_to_be_short)`` in pips per night.

        Positive means the account **receives**. That is the convention the broker's fields
        already use — verified against the engine, which sets ``Trade.swap = -swap_cost`` and
        documents ``swap_cost`` as negative-is-money-out, so a **positive** ``swapLong`` is a
        credit to a long (USDJPY at +0.71 pays; EURUSD at −0.72 charges).

        The first version of this method negated both values, which inverted the strategy: it
        held the **charged** side of every pair. The test that was supposed to catch exactly
        that asserted the same inverted reading, so it passed. A test written from the same
        wrong premise as the code cannot catch the error — only checking the convention against
        the engine could, and that check did not exist.
        """
        costs = self.costs.symbols.get(symbol)
        if costs is None:
            return 0.0, 0.0
        return costs.swap_pips(is_long=True), costs.swap_pips(is_long=False)

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        required = self.get_required_history_length()
        if len(history) < required:
            return []

        if not rebalance_due_bars(len(history), self.rebalance_days):
            return []

        symbol = candle.symbol
        paid_long, paid_short = self.carry_pips(symbol)

        if paid_long >= paid_short and paid_long >= self.min_carry_pips:
            direction = Direction.LONG
            carry = paid_long
        elif paid_short >= self.min_carry_pips:
            direction = Direction.SHORT
            carry = paid_short
        else:
            return []          # neither side pays enough to be worth the spread

        window = history[-required:]
        highs = [c.high for c in window]
        lows = [c.low for c in window]
        closes = [c.close for c in window]
        atr_values = atr(highs, lows, closes, self.atr_period)
        atr_now = atr_values[-1]
        if atr_now is None or atr_now <= 0:
            return []

        # Scale both distances together if the longer one would exceed the price cap, so the
        # reward:risk ratio survives the clamp. See `max_distance_fraction`.
        cap = self.max_distance_fraction * candle.close
        longest = self.target_atr * atr_now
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
            # Should be unreachable given the cap, but a non-positive level is a nonsense order
            # and is better refused here with a reason than raised deep inside `Signal`.
            return []

        return [self.signal(
            symbol=symbol, direction=direction, strength=1.0,
            timestamp=candle.timestamp, suggested_sl=stop, suggested_tp=target,
            metadata={
                "setup": "carry",
                "carry_pips_per_night": round(carry, 4),
                "paid_long": round(paid_long, 4),
                "paid_short": round(paid_short, 4),
            },
        )]

    def describe(self) -> str:
        return (f"{self.name}: hold the paid side, min {self.min_carry_pips} pips/night, "
                f"rebalance every {self.rebalance_days} bars, "
                f"stop {self.stop_atr} ATR / target {self.target_atr} ATR")
