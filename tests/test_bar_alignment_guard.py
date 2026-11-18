"""The guard on the guard: `scripts/check_bar_alignment.py` must be able to FAIL.

**Why this file exists.** The script is the only thing standing between the backtester and
bars the broker never opened (V27 / D-034: the old UTC-floor grid shared **0 of 999**
boundaries with the broker and still produced a plausible equity curve). Its first version
printed the off-grid count for the broker's own series but **never asserted it** — the exit
code depended only on a 6-month Yahoo comparison against a 60% floor, which the run cleared
at 79.5% while the binary fact was `off ours: 0`. A check whose verdict is disconnected from
the number it prints is the "a check that cannot fail" shape: it would have reported PASS on
a grid sharing no boundaries at all.

So these tests assert the property directly: **an off-grid bar fails, an unreadable series
fails, an on-grid series passes.** The expectations are pinned to the anchor's own arithmetic
(`core.bar_grid`), which is the thing that defines the grid — not to a second copy of the
belief in this file.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.bar_grid import grid_stamps, is_on_grid
from core.contracts import Candle, Timeframe
from scripts.check_bar_alignment import series_failures


def _candle(stamp: datetime, timeframe: Timeframe = Timeframe.H4, close: float = 1.1000) -> Candle:
    return Candle(
        symbol="EURUSD",
        timeframe=timeframe,
        open=close,
        high=close + 0.0010,
        low=close - 0.0010,
        close=close,
        volume=100.0,
        timestamp=stamp,
    )


def _series(stamps, timeframe: Timeframe = Timeframe.H4) -> list[Candle]:
    return [_candle(s, timeframe) for s in stamps]


# --------------------------------------------------------------------------- #
# The passing case, built from the grid itself
# --------------------------------------------------------------------------- #

def test_a_series_on_the_grid_passes():
    stamps = grid_stamps(
        datetime(2024, 6, 3, tzinfo=timezone.utc),
        datetime(2024, 6, 10, tzinfo=timezone.utc),
        Timeframe.H4,
    )
    assert len(stamps) >= 20, "needs a real series, not a two-bar probe"
    assert all(is_on_grid(s, Timeframe.H4) for s in stamps), "premise: grid_stamps emits grid bars"
    assert series_failures("EURUSD H4", _series(stamps), Timeframe.H4) == []


# --------------------------------------------------------------------------- #
# ...and it CAN fail. This is the test the old version was missing.
# --------------------------------------------------------------------------- #

def test_one_off_grid_bar_fails():
    stamps = grid_stamps(
        datetime(2024, 6, 3, tzinfo=timezone.utc),
        datetime(2024, 6, 10, tzinfo=timezone.utc),
        Timeframe.H4,
    )
    nudged = list(stamps)
    nudged[3] = nudged[3].replace(minute=nudged[3].minute + 30)   # 30 min off boundary
    failures = series_failures("EURUSD H4", _series(nudged), Timeframe.H4)
    assert failures, "a bar 30 minutes off the grid MUST fail the check"
    assert "1 of" in failures[0] and "off our grid" in failures[0]


def test_a_whole_series_on_the_WRONG_grid_fails():
    """The D-034 catastrophe reproduced: a UTC-midnight floor against an H4 series."""
    stamps = [
        datetime(2024, 6, 3, 0, 0, tzinfo=timezone.utc),
        datetime(2024, 6, 3, 4, 0, tzinfo=timezone.utc),
        datetime(2024, 6, 3, 8, 0, tzinfo=timezone.utc),
        datetime(2024, 6, 3, 12, 0, tzinfo=timezone.utc),
    ]
    failures = series_failures("EURUSD H4", _series(stamps), Timeframe.H4)
    assert failures
    assert "4 of 4" in failures[0], "every bar of the wrong grid must be counted, not just one"


def test_an_empty_series_fails_rather_than_passing_by_default():
    """A fetch that returned nothing must not read as parity over a series never seen."""
    failures = series_failures("EURUSD H4", [], Timeframe.H4)
    assert failures and "no bars" in failures[0]


# --------------------------------------------------------------------------- #
# The check is per-timeframe and per-regime — not a fixed hour
# --------------------------------------------------------------------------- #

def test_a_series_is_checked_against_ITS_OWN_timeframe():
    """A D1 series on the D1 grid passes; the same stamps are not an H4 series."""
    d1 = grid_stamps(
        datetime(2024, 6, 1, tzinfo=timezone.utc),
        datetime(2024, 7, 1, tzinfo=timezone.utc),
        Timeframe.D1,
    )
    assert series_failures("EURUSD D1", _series(d1, Timeframe.D1), Timeframe.D1) == []

    midnight = [datetime(2024, 6, 3, tzinfo=timezone.utc)]
    assert series_failures("EURUSD D1", _series(midnight, Timeframe.D1), Timeframe.D1), \
        "a midnight-UTC D1 bar is not on the 17:00-New-York grid"


@pytest.mark.parametrize(
    "stamp, on_grid",
    [
        # US summer: the D1 bar opens at 21:00 UTC (17:00 New York, EDT).
        (datetime(2024, 7, 1, 21, 0, tzinfo=timezone.utc), True),
        # US winter: the same 17:00 New York is 22:00 UTC (EST) — and 21:00 is then off-grid.
        (datetime(2024, 12, 2, 22, 0, tzinfo=timezone.utc), True),
        (datetime(2024, 12, 2, 21, 0, tzinfo=timezone.utc), False),
    ],
)
def test_the_grid_follows_DST_rather_than_a_fixed_utc_hour(stamp, on_grid):
    """The anchor is wall-clock New York, so a fixed UTC hour would be wrong twice a year."""
    assert is_on_grid(stamp, Timeframe.D1) is on_grid
    failures = series_failures("EURUSD D1", _series([stamp], Timeframe.D1), Timeframe.D1)
    assert bool(failures) is (not on_grid)
