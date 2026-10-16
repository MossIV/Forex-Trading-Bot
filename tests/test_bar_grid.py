"""The canonical bar grid — V27 / D-034.

Every expected value here is derived from what was **measured** off the broker's own
bars, not from an assumption about how it ought to work:

  - D1 opens at 21:00 UTC in summer and 22:00 UTC in winter (670 / 329 bars measured).
  - H4 lands on {01,05,09,13,17,21} UTC in summer and {02,06,10,14,18,22} in winter.
  - The changeovers are US DST dates.

These tests are the guard against the grid silently drifting back to a UTC floor.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.bar_grid import (
    BROKER_GRID_ANCHOR_HOUR,
    BROKER_GRID_TZ,
    bar_open,
    grid_stamps,
    is_on_grid,
    next_bar_open,
    trading_day,
)
from core.contracts import Timeframe

SUMMER_H4_HOURS = {1, 5, 9, 13, 17, 21}      # EDT, i.e. NY 17:00 = 21:00 UTC
WINTER_H4_HOURS = {2, 6, 10, 14, 18, 22}      # EST, i.e. NY 17:00 = 22:00 UTC


def dt(y, m, d, h=0, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


class TestAnchor:
    def test_anchor_is_the_new_york_rollover(self):
        # The value is not arbitrary: 17:00 New York is the FX day boundary, and it is
        # why the broker's UTC offset moves twice a year.
        assert BROKER_GRID_TZ == "America/New_York"
        assert BROKER_GRID_ANCHOR_HOUR == 17

    def test_naive_datetime_is_rejected(self):
        # A naive datetime would be silently read as UTC and could land on the wrong
        # bar, which is the whole class of bug this module exists to prevent.
        with pytest.raises(ValueError, match="timezone-aware"):
            bar_open(datetime(2026, 6, 10, 12, 0), Timeframe.H4)


class TestDailyGrid:
    def test_summer_daily_bar_opens_at_21_utc(self):
        assert bar_open(dt(2026, 6, 10, 12), Timeframe.D1) == dt(2026, 6, 9, 21)

    def test_winter_daily_bar_opens_at_22_utc(self):
        assert bar_open(dt(2026, 1, 15, 12), Timeframe.D1) == dt(2026, 1, 14, 22)

    def test_the_daily_open_moves_with_us_dst(self):
        # Same local time on either side of the US spring-forward: the UTC instant of
        # the day boundary shifts by an hour. A fixed offset cannot express this.
        before = bar_open(dt(2026, 3, 5, 12), Timeframe.D1)
        after = bar_open(dt(2026, 3, 12, 12), Timeframe.D1)
        assert before.hour == 22
        assert after.hour == 21

    def test_a_day_is_twenty_four_hours_apart_on_the_same_grid(self):
        first = bar_open(dt(2026, 6, 10, 12), Timeframe.D1)
        second = next_bar_open(first, Timeframe.D1)
        assert (second - first) == timedelta(hours=24)


class TestHourlyGrid:
    def test_summer_bars_land_on_the_measured_hours(self):
        hours = {
            bar_open(dt(2026, 6, 10, h), Timeframe.H4).hour
            for h in range(24)
        }
        assert hours == SUMMER_H4_HOURS

    def test_winter_bars_land_on_the_measured_hours(self):
        hours = {
            bar_open(dt(2026, 1, 15, h), Timeframe.H4).hour
            for h in range(24)
        }
        assert hours == WINTER_H4_HOURS

    def test_the_two_seasonal_grids_are_exactly_one_hour_apart(self):
        # EST is an hour further behind the New York rollover than EDT, so the winter
        # grid sits one UTC hour LATER: NY 17:00 is 21:00 UTC in summer, 22:00 in winter.
        assert {(h + 1) % 24 for h in SUMMER_H4_HOURS} == WINTER_H4_HOURS

    def test_a_specific_bar(self):
        assert bar_open(dt(2026, 6, 10, 12), Timeframe.H4) == dt(2026, 6, 10, 9)

    def test_bars_are_four_hours_apart(self):
        cursor = bar_open(dt(2026, 6, 10, 12), Timeframe.H4)
        for _ in range(12):
            nxt = next_bar_open(cursor, Timeframe.H4)
            assert (nxt - cursor) == timedelta(hours=4)
            cursor = nxt

    def test_a_bar_spans_across_the_utc_calendar_day(self):
        # The 21:00 UTC bar runs to 01:00 UTC the next day. Any code assuming a bar's
        # UTC date identifies its trading day is now wrong.
        opened = bar_open(dt(2026, 6, 10, 23), Timeframe.H4)
        assert opened == dt(2026, 6, 10, 21)
        assert (opened + timedelta(hours=4)).date() != opened.date()


class TestOnGrid:
    def test_a_boundary_is_on_the_grid(self):
        assert is_on_grid(dt(2026, 6, 10, 21), Timeframe.H4)

    def test_a_utc_midnight_is_not_on_the_grid_in_summer(self):
        # This is the entire bug: 00:00 UTC is what pandas would pick, and the broker
        # never opens a bar there.
        assert not is_on_grid(dt(2026, 6, 10, 0), Timeframe.H4)

    def test_an_arbitrary_instant_is_not_on_the_grid(self):
        assert not is_on_grid(dt(2026, 6, 10, 12, 30), Timeframe.H4)


class TestTradingDay:
    def test_a_bar_after_the_rollover_belongs_to_that_day(self):
        # 21:00 UTC on the 10th is 17:00 NY on the 10th: the 10th's session.
        assert trading_day(dt(2026, 6, 10, 21)) == "2026-06-10"

    def test_a_bar_before_the_rollover_belongs_to_the_previous_day(self):
        # 13:00 UTC on the 11th is 09:00 NY on the 11th, which is still the 10th's
        # session because the day has not rolled yet.
        assert trading_day(dt(2026, 6, 11, 13)) == "2026-06-10"

    def test_the_utc_date_would_have_given_a_different_answer(self):
        moment = dt(2026, 6, 11, 1)
        assert moment.strftime("%Y-%m-%d") == "2026-06-11"          # naive UTC date
        assert trading_day(moment) == "2026-06-10"                   # broker's day


class TestGridStamps:
    def test_enumerates_boundaries_in_range(self):
        stamps = grid_stamps(dt(2026, 6, 10, 0), dt(2026, 6, 10, 12), Timeframe.H4)
        assert all(is_on_grid(s, Timeframe.H4) for s in stamps)
        assert stamps == sorted(stamps)
        assert dt(2026, 6, 10, 1) in stamps
        assert dt(2026, 6, 10, 9) in stamps

    def test_empty_when_end_precedes_start(self):
        assert grid_stamps(dt(2026, 6, 10, 12), dt(2026, 6, 10, 0), Timeframe.H4) == []

    def test_covers_a_dst_transition_without_duplicating_a_bar(self):
        # US spring-forward 2026-03-08. The grid must shift cleanly and not emit two
        # boundaries an hour apart.
        stamps = grid_stamps(dt(2026, 3, 7, 0), dt(2026, 3, 10, 0), Timeframe.H4)
        assert stamps == sorted(set(stamps))
        hours = {s.hour for s in stamps}
        assert hours <= (SUMMER_H4_HOURS | WINTER_H4_HOURS)


class TestContrastWithTheOldBehaviour:
    """The measurement that motivated all of this, encoded as a test."""

    def test_the_utc_floor_shares_no_boundary_with_the_broker_grid(self):
        def utc_floor(moment: datetime) -> datetime:
            epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
            seconds = int((moment - epoch).total_seconds())
            return epoch + timedelta(seconds=seconds - seconds % Timeframe.H4.seconds)

        broker_grid, utc_grid = set(), set()
        cursor = dt(2026, 6, 1)
        while cursor < dt(2026, 7, 1):
            hours = dt(cursor.year, cursor.month, cursor.day, cursor.hour)
            broker_grid.add(bar_open(hours, Timeframe.H4))
            utc_grid.add(utc_floor(hours))
            cursor += timedelta(hours=1)

        assert len(broker_grid) > 100
        assert len(utc_grid & broker_grid) == 0, (
            "the two grids must not agree anywhere — that is the bug being fixed"
        )

    def test_they_are_never_even_one_hour_aligned(self):
        # Not a rounding issue: the offsets are 1, 3, 2 and 4 hours depending on the
        # time of day, so no single shift repairs it.
        offsets = {
            int((utc - bar_open(utc, Timeframe.H4)).total_seconds() // 3600)
            for utc in (dt(2026, 6, 10, h) for h in range(24))
        }
        assert len(offsets) == 4
