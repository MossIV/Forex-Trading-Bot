"""The look-ahead guard, tested before anything is allowed to depend on it.

Multi-timeframe is the single easiest place to fabricate an edge. If a daily filter can see
the daily bar that is still forming, it "knows" the day's close while trading inside it — and
the backtest becomes a very convincing work of fiction. These tests exist to make that
impossible to do by accident.

The central property, asserted directly:

    **A verdict at time `t` must be identical whether the higher-timeframe series is the full
    history or truncated at `t`.**

If appending the future changes the present, the future leaked. Every other test here is
support for that one.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Candle, Timeframe
from core.timeframe_context import HigherTimeframeSeries, closes_at


def d1(stamp: str, close: float = 1.1000, symbol: str = "EURUSD") -> Candle:
    """A D1 bar opening at ``stamp`` (the broker grid puts them at 21:00 UTC)."""
    moment = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
    return Candle(symbol=symbol, timeframe=Timeframe.D1, open=close - 0.001, high=close + 0.002,
                  low=close - 0.002, close=close, volume=100.0, timestamp=moment)


def h4(stamp: str, close: float = 1.1000) -> Candle:
    moment = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
    return Candle(symbol="EURUSD", timeframe=Timeframe.H4, open=close, high=close + 0.001,
                  low=close - 0.001, close=close, volume=100.0, timestamp=moment)


class TestCloseTimes:
    def test_a_bar_finishes_after_its_stamp_not_at_it(self):
        """`Candle.timestamp` is the OPEN. Confusing the two is the whole bug class."""
        bar = d1("2026-06-09T21:00")
        assert closes_at(bar, Timeframe.D1) == datetime(2026, 6, 10, 21, tzinfo=timezone.utc)

    def test_each_timeframe_adds_its_own_length(self):
        bar = h4("2026-06-10T13:00")
        assert closes_at(bar, Timeframe.H4) == datetime(2026, 6, 10, 17, tzinfo=timezone.utc)
        assert closes_at(bar, Timeframe.H1) == datetime(2026, 6, 10, 14, tzinfo=timezone.utc)
        assert closes_at(bar, Timeframe.M15) == datetime(2026, 6, 10, 13, 15, tzinfo=timezone.utc)


class TestAsOf:
    def test_the_bar_covering_now_is_NOT_available(self):
        """The guard in its purest form.

        At H4 13:00 on 10 June the bar is still open until 17:00. The D1 bar that covers it
        (stamped 09 June 21:00, closing 10 June 21:00) has not finished, so the newest usable
        daily bar is the one stamped 08 June.
        """
        series = HigherTimeframeSeries.build(
            [d1("2026-06-08T21:00"), d1("2026-06-09T21:00"), d1("2026-06-10T21:00")],
            Timeframe.D1)
        execution_bar_closes_at = datetime(2026, 6, 10, 17, tzinfo=timezone.utc)
        available = series.as_of(execution_bar_closes_at)
        assert available is not None
        assert available.timestamp == datetime(2026, 6, 8, 21, tzinfo=timezone.utc)
        assert available.timestamp != datetime(2026, 6, 9, 21, tzinfo=timezone.utc), \
            "the in-progress daily bar leaked into the filter"

    def test_a_bar_is_available_exactly_at_its_close(self):
        series = HigherTimeframeSeries.build([d1("2026-06-09T21:00")], Timeframe.D1)
        assert series.as_of(datetime(2026, 6, 10, 20, 59, tzinfo=timezone.utc)) is None
        assert series.as_of(datetime(2026, 6, 10, 21, 0, tzinfo=timezone.utc)) is not None

    def test_before_any_close_there_is_no_opinion(self):
        """`None` is the correct answer at the start, not a default trend."""
        series = HigherTimeframeSeries.build([d1("2026-06-09T21:00")], Timeframe.D1)
        assert series.as_of(datetime(2026, 6, 1, tzinfo=timezone.utc)) is None

    def test_an_empty_series_is_not_an_error(self):
        series = HigherTimeframeSeries.build([], Timeframe.D1)
        assert series.as_of(datetime(2026, 6, 10, tzinfo=timezone.utc)) is None
        assert len(series) == 0

    def test_closes_up_to_is_ascending_and_ends_at_as_of(self):
        bars = [d1(f"2026-06-{day:02d}T21:00") for day in (8, 9, 10, 11)]
        series = HigherTimeframeSeries.build(bars, Timeframe.D1)
        moment = datetime(2026, 6, 11, 5, tzinfo=timezone.utc)
        history = series.closes_up_to(moment)
        assert history == sorted(history, key=lambda b: b.timestamp)
        assert history[-1] is series.as_of(moment)

    def test_bars_are_sorted_on_construction(self):
        shuffled = [d1("2026-06-10T21:00"), d1("2026-06-08T21:00"), d1("2026-06-09T21:00")]
        series = HigherTimeframeSeries.build(shuffled, Timeframe.D1)
        stamps = [b.timestamp for b in series.bars]
        assert stamps == sorted(stamps)

    def test_duplicate_bar_stamps_are_rejected(self):
        """Two bars opening at the same instant makes `as_of` ambiguous — a data fault.

        Note this is a *duplicate* check, not an ordering check: bars are sorted on
        construction, so closes are monotonic by definition and an ordering assertion could
        never fire.
        """
        with pytest.raises(ValueError):
            HigherTimeframeSeries.build([d1("2026-06-09T21:00"), d1("2026-06-09T21:00")],
                                        Timeframe.D1)


class TestTheGuard:
    """The property everything else depends on."""

    @staticmethod
    def _series(future_close: float) -> HigherTimeframeSeries:
        return HigherTimeframeSeries.build(
            [d1("2026-06-08T21:00", close=1.1000),
             d1("2026-06-09T21:00", close=1.1010),
             d1("2026-06-10T21:00", close=future_close)],   # the future
            Timeframe.D1)

    def test_appending_the_future_does_not_change_the_present(self):
        """The decisive test. If this fails, every result built on it is fiction."""
        moment = datetime(2026, 6, 10, 17, tzinfo=timezone.utc)     # H4 13:00 has closed
        now = self._series(future_close=1.1010).as_of(moment)
        wildly_up = self._series(future_close=1.9000).as_of(moment)
        wildly_down = self._series(future_close=0.5000).as_of(moment)

        assert now == wildly_up == wildly_down
        assert now is not None and now.timestamp == datetime(2026, 6, 8, 21, tzinfo=timezone.utc)

    def test_truncating_the_series_gives_the_same_answer(self):
        moment = datetime(2026, 6, 10, 17, tzinfo=timezone.utc)
        full = self._series(future_close=1.9000)
        truncated = HigherTimeframeSeries.build(
            [b for b in full.bars if closes_at(b, Timeframe.D1) <= moment], Timeframe.D1)
        assert full.as_of(moment) == truncated.as_of(moment)

    def test_the_history_an_indicator_sees_excludes_the_future(self):
        moment = datetime(2026, 6, 10, 17, tzinfo=timezone.utc)
        history = self._series(future_close=1.9000).closes_up_to(moment)
        assert all(closes_at(b, Timeframe.D1) <= moment for b in history)
        assert 1.9000 not in [b.close for b in history]

    def test_a_verdict_is_stable_across_the_boundary(self):
        """Stepping an execution bar forward past a daily close must change the view exactly
        once, and only then — not early, not late."""
        series = self._series(future_close=1.9000)
        before = series.as_of(datetime(2026, 6, 10, 20, 59, tzinfo=timezone.utc))
        at = series.as_of(datetime(2026, 6, 10, 21, 0, tzinfo=timezone.utc))
        assert before is not None and at is not None
        assert before.timestamp == datetime(2026, 6, 8, 21, tzinfo=timezone.utc)
        assert at.timestamp == datetime(2026, 6, 9, 21, tzinfo=timezone.utc)
        # The new bar is the *previous* day's, not the one that just closed.
        assert at.close == 1.1010
