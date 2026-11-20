"""The rebalance schedule, and the property that was missing from all three strategies.

**What was wrong.** Every strategy decided "is this a rebalance bar?" with
``len(history) % rebalance_days``. That is a function of the DATA WINDOW, not the calendar: which
bars are rebalance bars is wherever the engine's series happens to start counting. Re-fetching
history further back, or replaying a different slice of the same cache, silently moves every
rebalance date and therefore every trade — reproducible for one cache, not reproducible in
principle. `--bars` is exactly that slice.

These tests pin the difference: the bar rule's window-dependence is demonstrated rather than
asserted, and the calendar rule is shown to be independent of what precedes it — the whole reason
`cross_sectional` uses it.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from core.bar_grid import trading_day
from strategies.schedule import (
    ANCHORS,
    rebalance_due,
    rebalance_due_bars,
    rebalance_due_calendar,
)

#: 2026-06-10 22:00 UTC is 18:00 in New York — just inside the trading day that opened at 17:00,
#: which is also where the broker stamps its own D1 bar.
IN_TRADING_DAY = datetime(2026, 6, 10, 22, 0, tzinfo=timezone.utc)
#: 02:00 UTC the next calendar day is 22:00 the same New York evening: the SAME trading day.
#: Which is why a UTC date is the wrong key for anything daily in this project (D-052).
SAME_TRADING_DAY_LATER = datetime(2026, 6, 11, 2, 0, tzinfo=timezone.utc)


class TestTheBarRule:
    def test_it_fires_on_the_grid(self):
        assert rebalance_due_bars(20, 10) is True
        assert rebalance_due_bars(21, 10) is False

    def test_one_day_means_every_bar(self):
        assert all(rebalance_due_bars(n, 1) for n in range(5))

    def test_its_phase_is_a_property_of_the_window(self):
        """The documented trap, demonstrated rather than asserted.

        Two runs over the SAME calendar dates, one replayed as part of a longer history and one
        sliced to its tail (which is what `--bars` does). Over the dates they share, they
        rebalance on different days — and nothing about the market differs between them.
        """
        full = [date(2025, 1, 1) + timedelta(days=i) for i in range(400)]
        tail = full[-300:]

        fires_full = {full[n - 1] for n in range(1, len(full) + 1) if rebalance_due_bars(n, 21)}
        fires_tail = {tail[n - 1] for n in range(1, len(tail) + 1) if rebalance_due_bars(n, 21)}

        shared = set(full) & set(tail)
        assert {d for d in fires_full if d in shared} != {d for d in fires_tail if d in shared}, \
            "the same dates must rebalance differently under the two windows, or this rule " \
            "would not be window-anchored at all"


class TestTheCalendarRule:
    def test_it_ignores_the_bar_count_entirely(self):
        """The property the bar rule lacks, asserted where it can fail.

        If the count leaks back into this rule, one of these four calls disagrees — which is the
        only way to know the schedule is calendar-anchored rather than window-anchored.
        """
        decisions = {
            rebalance_due(anchor="calendar", when=IN_TRADING_DAY, bar_count=n, rebalance_days=21)
            for n in (1, 7, 30, 9_999)
        }
        assert len(decisions) == 1, f"the calendar rule consulted the bar count: {decisions}"

    def test_the_gap_between_rebalances_is_exactly_the_stated_cadence(self):
        """Strictly periodic on the calendar: every gap is 21 days, everywhere.

        A window-anchored rule cannot satisfy this — its phase moves with the data, so the gaps
        around a window change are not the cadence.
        """
        days = [date(2026, 1, 1) + timedelta(days=i) for i in range(500)]
        fired = [d for d in days
                 if rebalance_due_calendar(
                     datetime(d.year, d.month, d.day, 22, tzinfo=timezone.utc), 21)]
        gaps = {b - a for a, b in zip(fired, fired[1:])}
        assert gaps == {timedelta(days=21)}, gaps

    def test_two_bars_on_the_SAME_trading_day_agree(self):
        """What lets a strategy be called at several execution bars inside one day without
        re-ranking more than once — keyed on the 17:00-New-York roll, not the UTC date."""
        assert trading_day(SAME_TRADING_DAY_LATER) == trading_day(IN_TRADING_DAY)
        assert rebalance_due_calendar(SAME_TRADING_DAY_LATER, 21) == \
               rebalance_due_calendar(IN_TRADING_DAY, 21)

    def test_one_day_means_every_bar(self):
        assert all(rebalance_due_calendar(IN_TRADING_DAY - timedelta(days=d), 1)
                   for d in range(5))


class TestDispatch:
    def test_an_unknown_anchor_raises_rather_than_guessing(self):
        """A silent fallback would make a strategy's schedule depend on a typo."""
        with pytest.raises(ValueError):
            rebalance_due(anchor="monthly", when=IN_TRADING_DAY, bar_count=30, rebalance_days=21)

    def test_both_anchors_are_reachable(self):
        for anchor in ANCHORS:
            assert isinstance(
                rebalance_due(anchor=anchor, when=IN_TRADING_DAY, bar_count=30,
                              rebalance_days=21),
                bool)
