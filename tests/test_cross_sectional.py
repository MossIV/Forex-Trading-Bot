"""Cross-sectional momentum: rank the pairs, long the top, short the bottom.

The property that matters most is **look-ahead safety**. A cross-sectional strategy has to see
every symbol at once, which means it reads market data the engine never handed it — and the
easiest way to fabricate an edge in this whole project is to let that read include the current
bar. So the guard is asserted directly: appending the future must not change the ranking, or the
signal, at a past moment.

The rest is ordinary: the top is bought, the bottom is sold, the middle is left alone, and a
flat book is not traded.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Candle, Direction, Timeframe
from strategies.cross_sectional import CrossSectionalMomentum
from strategies.schedule import rebalance_due_calendar

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
LOOKBACK = 5
BARS = 30


def series(symbol: str, total_return: float, bars: int = BARS,
           start: float = 1.0000) -> list[Candle]:
    """A symbol whose close moves linearly from ``start`` to ``start * (1 + total_return)``."""
    closes = [start * (1.0 + total_return * i / (bars - 1)) for i in range(bars)]
    return [Candle(symbol=symbol, timeframe=Timeframe.H4, open=c, high=c + 0.0005,
                   low=c - 0.0005, close=c, volume=100.0,
                   timestamp=START + timedelta(hours=4 * i))
            for i, c in enumerate(closes)]


def build(**returns: float) -> dict[str, list[Candle]]:
    return {symbol.upper(): series(symbol.upper(), r) for symbol, r in returns.items()}


def strategy(market: dict, **params) -> CrossSectionalMomentum:
    params.setdefault("lookback", LOOKBACK)
    params.setdefault("atr_period", 3)
    params.setdefault("rebalance_days", 1)
    return CrossSectionalMomentum(
        market, symbols=list(market), timeframe=Timeframe.H4, params=params)


def last_bar(market: dict, symbol: str) -> Candle:
    return market[symbol][-1]


def signals_at_end(market: dict, **params):
    s = strategy(market, **params)
    out = []
    for symbol in market:
        bars = market[symbol]
        out.extend(s.on_bar(bars[-1], bars))
    return out


class TestTheRanking:
    def test_it_longs_the_strongest_and_shorts_the_weakest(self):
        market = build(eurusd=0.10, gbpusd=0.02, usdjpy=-0.02, audusd=-0.10)
        found = {s.symbol: s.direction for s in signals_at_end(market, n_long=1, n_short=1)}
        assert found.get("EURUSD") is Direction.LONG, "the strongest is bought"
        assert found.get("AUDUSD") is Direction.SHORT, "the weakest is sold"

    def test_the_middle_of_the_book_is_not_held(self):
        market = build(eurusd=0.10, gbpusd=0.02, usdjpy=-0.02, audusd=-0.10)
        found = {s.symbol: s.direction for s in signals_at_end(market, n_long=1, n_short=1)}
        assert "GBPUSD" not in found and "USDJPY" not in found, \
            "pairs between the extremes carry no cross-sectional position"

    def test_a_wider_book_holds_more(self):
        market = build(eurusd=0.10, gbpusd=0.05, usdjpy=-0.05, audusd=-0.10)
        two = signals_at_end(market, n_long=2, n_short=2)
        assert len({s.symbol for s in two}) == 4

    def test_the_signal_carries_its_working(self):
        market = build(eurusd=0.10, gbpusd=0.02, usdjpy=-0.02, audusd=-0.10)
        signal = next(s for s in signals_at_end(market, n_long=1, n_short=1)
                      if s.symbol == "EURUSD")
        assert signal.metadata["setup"] == "xsmom"
        # 4 = strongest of 4 by past return (1 would be the weakest). This asserted
        # `rank_of == 4` while the value was the size of the universe — a key that named the
        # wrong thing, pinned by its own test.
        assert signal.metadata["rank"] == 4
        assert signal.metadata["universe"] == 4
        assert signal.metadata["momentum"] > 0
        assert signal.metadata["dispersion"] > 0

    def test_the_rank_counts_up_from_the_weakest(self):
        market = build(eurusd=0.10, gbpusd=0.02, usdjpy=-0.02, audusd=-0.10)
        ranks = {s.symbol: s.metadata["rank"]
                 for s in signals_at_end(market, n_long=2, n_short=2)}
        assert ranks["EURUSD"] == 4 and ranks["AUDUSD"] == 1

    def test_a_flat_book_is_not_traded(self):
        """A quiet dispersion is not worth six spreads. Note what this does and does not test:
        the filter floors how far apart the extremes must be — it does NOT detect "no trend",
        and a volatile, trendless book passes it readily."""
        market = build(eurusd=0.0010, gbpusd=0.0008, usdjpy=-0.0008, audusd=-0.0010)
        assert signals_at_end(market, n_long=1, n_short=1, min_dispersion=0.05) == []
        assert signals_at_end(market, n_long=1, n_short=1, min_dispersion=0.0), \
            "premise: without the floor the same book IS traded"

    def test_a_volatile_but_trendless_book_still_passes_the_dispersion_floor(self):
        """The honest limit of the filter, asserted so the docstring cannot drift from it."""
        market = build(eurusd=0.25, gbpusd=0.001, usdjpy=-0.001, audusd=-0.25)
        assert signals_at_end(market, n_long=1, n_short=1, min_dispersion=0.05), \
            "a large dispersion is taken whatever its cause — dispersion is not trend"

    def test_it_says_nothing_until_every_pair_has_history(self):
        market = build(eurusd=0.10, gbpusd=0.02)
        short_market = {s: bars[:LOOKBACK] for s, bars in market.items()}
        assert signals_at_end(short_market, n_long=1, n_short=1) == []

    def test_a_universe_smaller_than_the_book_is_not_traded(self):
        market = build(eurusd=0.10, gbpusd=0.02)
        assert signals_at_end(market, n_long=2, n_short=2) == []

    def test_rebalance_reduces_how_often_it_speaks(self):
        market = build(eurusd=0.10, gbpusd=0.02, usdjpy=-0.02, audusd=-0.10)
        s = strategy(market, n_long=1, n_short=1, rebalance_days=10)
        bars = market["EURUSD"]
        every = sum(len(s.on_bar(b, bars[: i + 1])) for i, b in enumerate(bars))
        assert every < len(bars), "a rebalance schedule must skip most bars"


def daily_series(symbol: str, total_return: float, days: int = 60,
                 start: float = 1.0000) -> list[Candle]:
    """One D1 bar per day at 22:00 UTC — 17:00/18:00 New York, where the broker stamps."""
    first = datetime(2025, 11, 1, 22, 0, tzinfo=timezone.utc)
    closes = [start * (1.0 + total_return * i / (days - 1)) for i in range(days)]
    return [Candle(symbol=symbol, timeframe=Timeframe.D1, open=c, high=c + 0.0005,
                   low=c - 0.0005, close=c, volume=100.0,
                   timestamp=first + timedelta(days=i))
            for i, c in enumerate(closes)]


class TestTheRebalanceAnchor:
    """**The schedule follows the calendar, not the history length** (D-067).

    Before this, the rule was `len(history) % rebalance_days`, so which bars rebalanced depended
    on where the series started — slicing a different window silently moved every rebalance date.
    This test is written so that the OLD rule cannot pass it: the same date is offered with two
    different run-up lengths, and the bar counts are chosen so that neither is a multiple of the
    cadence. Under the bar rule the date would produce nothing at both lengths; under the
    calendar rule it rebalances at both.
    """

    def _market(self) -> dict:
        return {"EURUSD": daily_series("EURUSD", 0.20), "GBPUSD": daily_series("GBPUSD", 0.02),
                "USDJPY": daily_series("USDJPY", -0.02), "AUDUSD": daily_series("AUDUSD", -0.20)}

    def test_the_same_date_rebalances_whatever_the_run_up_length(self):
        market = self._market()
        s = strategy(market, n_long=1, n_short=1, rebalance_days=21)
        bars = market["EURUSD"]

        due = [i for i, b in enumerate(bars)
               if i >= 5 and rebalance_due_calendar(b.timestamp, 21)]
        assert due, "premise: a 60-day span must contain a calendar rebalance day"
        i = due[0]

        full = s.on_bar(bars[i], bars[: i + 1])
        short = s.on_bar(bars[i], bars[i - 4: i + 1])

        assert full, ("the calendar rebalance day produced nothing — the schedule is not "
                      "calendar-anchored")
        assert [(x.symbol, x.direction) for x in full] == \
               [(x.symbol, x.direction) for x in short], \
               "the same date rebalanced differently under a different run-up length"
        # And the bar rule would have been silent at both lengths, which is what makes this test
        # discriminating rather than decorative.
        assert (i + 1) % 21 and 5 % 21, "the two lengths must both miss the bar-count grid"

    def test_a_non_rebalance_date_says_nothing(self):
        market = self._market()
        s = strategy(market, n_long=1, n_short=1, rebalance_days=21)
        bars = market["EURUSD"]
        quiet = [i for i, b in enumerate(bars)
                 if i >= 5 and not rebalance_due_calendar(b.timestamp, 21)]
        assert quiet and s.on_bar(bars[quiet[0]], bars[: quiet[0] + 1]) == []


class TestLookAheadSafety:
    """**The property this family is most likely to get wrong.**

    The strategy reads market data the engine never gave it, so a peek at the current bar is one
    bisect away. These assert that it cannot happen.
    """

    def test_the_ranking_at_a_past_moment_ignores_the_future(self):
        market = build(eurusd=0.10, gbpusd=0.02, usdjpy=-0.02, audusd=-0.10)
        mid = market["EURUSD"][15].timestamp

        now = strategy(market).ranking(mid)

        # Rebuild with the future violently different: a collapse appended after `mid`.
        crashed = {}
        for symbol, bars in market.items():
            future = [Candle(symbol=symbol, timeframe=Timeframe.H4, open=0.5, high=0.5,
                             low=0.5, close=0.5, volume=100.0,
                             timestamp=b.timestamp) for b in bars if b.timestamp > mid]
            crashed[symbol] = [b for b in bars if b.timestamp <= mid] + future
        after = strategy(crashed).ranking(mid)

        assert now == after, "the ranking at a past moment changed when the future was appended"

    def test_a_signal_at_a_past_moment_ignores_the_future(self):
        market = build(eurusd=0.10, gbpusd=0.02, usdjpy=-0.02, audusd=-0.10)
        s = strategy(market, n_long=1, n_short=1)
        bars = market["EURUSD"]
        i = 15
        before = s.on_bar(bars[i], bars[: i + 1])

        # The same call, with every symbol's later bars replaced by a crash.
        crashed = {}
        for symbol, series_bars in market.items():
            cut = series_bars[i].timestamp
            future = [Candle(symbol=symbol, timeframe=Timeframe.H4, open=0.1, high=0.1,
                             low=0.1, close=0.1, volume=100.0,
                             timestamp=b.timestamp) for b in series_bars if b.timestamp > cut]
            crashed[symbol] = [b for b in series_bars if b.timestamp <= cut] + future
        s2 = strategy(crashed, n_long=1, n_short=1)
        after = s2.on_bar(crashed["EURUSD"][i], crashed["EURUSD"][: i + 1])

        assert [(x.symbol, x.direction) for x in before] == \
               [(x.symbol, x.direction) for x in after]

    def test_the_close_lookup_never_reads_forward(self):
        market = build(eurusd=0.10)
        s = strategy(market)
        bars = market["EURUSD"]
        mid = bars[10].timestamp
        assert s._close_at("EURUSD", mid) == pytest.approx(bars[10].close)
        assert s._close_at("EURUSD", mid - timedelta(hours=1)) == pytest.approx(bars[9].close)
        assert s._close_at("EURUSD", START - timedelta(days=1)) is None

    def test_the_return_lookup_needs_enough_history(self):
        market = build(eurusd=0.10)
        s = strategy(market)
        bars = market["EURUSD"]
        assert s._return_over("EURUSD", bars[LOOKBACK - 1].timestamp, LOOKBACK) is None
        assert s._return_over("EURUSD", bars[LOOKBACK].timestamp, LOOKBACK) is not None

    def test_an_unknown_symbol_is_not_an_error(self):
        market = build(eurusd=0.10)
        s = strategy(market)
        assert s._close_at("NOPE", START) is None
        assert s._return_over("NOPE", START, 5) is None


class TestStops:
    def test_the_stop_and_target_are_sane(self):
        market = build(eurusd=0.10, gbpusd=0.02, usdjpy=-0.02, audusd=-0.10)
        for signal in signals_at_end(market, n_long=1, n_short=1):
            assert signal.suggested_sl > 0
            assert signal.suggested_tp > 0

    def test_the_cap_keeps_a_level_positive(self):
        """Same guard as carry: an ATR multiple can exceed the price."""
        violent = []
        for i in range(BARS):
            c = 0.60 + (0.02 if i % 2 else -0.02)
            violent.append(Candle(symbol="AUDUSD", timeframe=Timeframe.H4, open=0.60,
                                  high=0.65, low=0.55, close=c, volume=100.0,
                                  timestamp=START + timedelta(hours=4 * i)))
        market = {"AUDUSD": violent, "EURUSD": series("EURUSD", 0.10),
                  "GBPUSD": series("GBPUSD", -0.10)}
        for signal in signals_at_end(market, n_long=1, n_short=1):
            assert signal.suggested_sl > 0 and signal.suggested_tp > 0
