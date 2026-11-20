"""Cross-sectional momentum: rank the pairs against each other, long the top, short the bottom.

**Why this is a different family, not a variant.** Time-series momentum asks *"is this pair
going up?"* and takes a position in each pair on its own merits. A market-wide move — a broad
dollar rally, say — then drives **every** position, and the book is really one bet wearing six
hats.

Cross-sectional momentum asks *"is this pair going up **relative to the others**?"* Being long
the strongest and short the weakest means a market-wide move is **held on both sides and
cancels**. What is left is the dispersion between pairs, which is a genuinely different quantity
and a documented FX factor.

**The engine's constraint, and how this respects it.** ``run_backtest`` replays each symbol
independently — ``on_bar`` only ever sees one symbol's history. So the ranking is computed from a
**market snapshot supplied at construction**, indexed by timestamp and queried with a bisect.

**Look-ahead safety is the property to be careful about.** ``_close_at`` and ``_return_over``
return the most recent close **at or before** the query time, so a ranking at ``t`` can only use
information available at ``t``. The bars are the same grid the execution uses, so there is no
alignment step to get wrong — but the property is asserted in the tests rather than assumed,
because a cross-sectional backtest that peeks at the current bar is the easiest way to fabricate
an edge in this whole project.

**Wide stops on purpose.** This is a portfolio position, not a tactical one; the rank changing is
the real exit, and the reversal exit is what implements it.
"""

from __future__ import annotations

from bisect import bisect_right
from typing import Any

from core.contracts import Candle, Direction, Signal, Timeframe
from strategies.base import Strategy
from strategies.indicators import atr
from strategies.schedule import rebalance_due

__all__ = ["CrossSectionalMomentum"]


class CrossSectionalMomentum(Strategy):
    """Long the strongest ``n_long`` pairs by past return, short the weakest ``n_short``."""

    name = "xsmom"

    #: Bars of look-back for the ranking.
    lookback: int = 126

    #: Calendar days between re-rankings, anchored to the TRADING DAY rather than to the bar
    #: count — see `strategies/schedule.py`. The bar-count anchor would make the schedule a
    #: property of the data window, so re-fetching history would move every rebalance date.
    #: **21 calendar days is not a month** (a month averages 30.4), which is why the labels say
    #: `21d` rather than "monthly".
    rebalance_days: int = 21

    #: How many pairs on each side. With a six-pair universe, 2/2 leaves two unheld.
    n_long: int = 2
    n_short: int = 2

    #: The minimum DISPERSION between the two sides — the best long's return minus the worst
    #: short's — for a book to be taken at all.
    #:
    #: **Named for what it measures, not for what it was hoped to do.** It was called
    #: `min_spread` and justified as "a book whose best and worst are equally flat is a ranking
    #: of noise". That rationale is wrong in two ways: `spread` means transaction cost everywhere
    #: else in this project, and the quantity is a magnitude of DISPERSION, which a volatile and
    #: trendless market produces just as readily as a trending one. So it filters out *quiet*
    #: dispersions and does not detect "no trend" at all. It is a floor on how far apart the
    #: extremes must be, and it is documented as that.
    min_dispersion: float = 0.0

    atr_period: int = 20
    stop_atr: float = 6.0
    target_atr: float = 18.0
    #: See the carry strategy: an ATR multiple is unbounded, a price is not.
    max_distance_fraction: float = 0.5

    def __init__(self, market: dict[str, list[Candle]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # Timestamps ascending, closes parallel — so a bisect answers "as of t" directly.
        self._index: dict[str, tuple[list[Any], list[float]]] = {}
        for symbol, bars in market.items():
            ordered = sorted(bars, key=lambda b: b.timestamp)
            self._index[symbol.upper()] = ([b.timestamp for b in ordered],
                                           [b.close for b in ordered])

    def get_required_history_length(self) -> int:
        return self.atr_period + 2

    # ------------------------------------------------------------------ #
    # The market view, as of a moment
    # ------------------------------------------------------------------ #
    def _index_of(self, symbol: str, when: Any) -> tuple[list[Any], list[float], int] | None:
        """``(stamps, closes, i)`` where ``i`` is the most recent bar **at or before** ``when``.

        One bisect, one definition: `_close_at` and `_return_over` used to compute this
        separately, which is two chances to get the ``- 1`` wrong and one of the two ended up
        unused outside the tests.
        """
        entry = self._index.get(symbol)
        if entry is None:
            return None
        stamps, closes = entry
        index = bisect_right(stamps, when) - 1
        return stamps, closes, index

    def _close_at(self, symbol: str, when: Any) -> float | None:
        """The most recent close **at or before** ``when``. Look-ahead-safe by construction."""
        found = self._index_of(symbol, when)
        if found is None:
            return None
        _, closes, index = found
        return closes[index] if index >= 0 else None

    def _return_over(self, symbol: str, when: Any, bars_back: int) -> float | None:
        """Return over ``bars_back`` bars, using only closes at or before ``when``."""
        found = self._index_of(symbol, when)
        if found is None:
            return None
        _, closes, now = found
        then = now - bars_back
        if now < 0 or then < 0:
            return None
        past = closes[then]
        if past <= 0:
            return None
        return closes[now] / past - 1.0

    def ranking(self, when: Any) -> dict[str, float]:
        """Past return per symbol, as of ``when``, for every symbol with enough history."""
        out: dict[str, float] = {}
        for symbol in self._index:
            value = self._return_over(symbol, when, self.lookback)
            if value is not None:
                out[symbol] = value
        return out

    # ------------------------------------------------------------------ #
    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        if len(history) < self.get_required_history_length():
            return []
        # Calendar-anchored, so the rebalance dates are a property of the calendar rather than of
        # the window replayed. See `strategies/schedule.py`.
        if not rebalance_due(anchor="calendar", when=candle.timestamp,
                             bar_count=len(history), rebalance_days=self.rebalance_days):
            return []

        scores = self.ranking(candle.timestamp)
        if len(scores) < self.n_long + self.n_short:
            return []

        ranked = sorted(scores, key=lambda s: scores[s])
        ranks = {symbol: position + 1 for position, symbol in enumerate(ranked)}
        longs = set(ranked[len(ranked) - self.n_long:])
        shorts = set(ranked[: self.n_short])

        # The DISPERSION between the two extremes, not a judgement about trend: a volatile,
        # trendless book produces a large dispersion too. See the attribute's docstring.
        dispersion = max(scores[s] for s in longs) - min(scores[s] for s in shorts)
        if dispersion < self.min_dispersion:
            return []

        symbol = candle.symbol.upper()
        if symbol in longs:
            direction = Direction.LONG
        elif symbol in shorts:
            direction = Direction.SHORT
        else:
            return []          # the middle of the book is not held

        window = history[-(self.atr_period + 2):]
        atr_values = atr([c.high for c in window], [c.low for c in window],
                         [c.close for c in window], self.atr_period)
        atr_now = atr_values[-1]
        if atr_now is None or atr_now <= 0:
            return []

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
            return []

        return [self.signal(
            symbol=symbol, direction=direction, strength=1.0,
            timestamp=candle.timestamp, suggested_sl=stop, suggested_tp=target,
            metadata={
                "setup": "xsmom",
                # **1 = weakest, `universe` = strongest.** This used to be a single key called
                # `rank_of` holding the SIZE of the universe, which named the wrong thing — and
                # the test pinned the misnomer. Both facts are here now, each under its own name.
                "rank": ranks[symbol],
                "universe": len(ranked),
                "momentum": round(scores[symbol], 6),
                "dispersion": round(dispersion, 6),
            },
        )]

    def describe(self) -> str:
        return (f"{self.name}: rank {len(self._index)} pairs by {self.lookback}-bar return, "
                f"long top {self.n_long} / short bottom {self.n_short}, "
                f"rebalance every {self.rebalance_days} calendar days, "
                f"min dispersion {self.min_dispersion}")
