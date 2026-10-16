"""The canonical bar grid — the broker's, expressed once.

**Why this module exists (V27, D-034).** Measured against BlackBull's own H4 bars,
our resampling agreed with the broker on **0 of 999 bars**. Not a small offset: every
bar sat on a boundary the broker never uses. A backtest on that grid is measuring a
different market, and it would have looked perfectly plausible.

Measurements that define the grid (see ``scripts/check_bar_alignment.py``):

  - The broker's D1 bar opens at 21:00 UTC in some months and 22:00 UTC in others.
  - The changeovers are **US DST dates** — 2023-03-12, 2023-11-05, 2024-03-10,
    2024-11-03, 2025-03-09, 2025-11-02, 2026-03-08.
  - 21:00 UTC in EDT and 22:00 UTC in EST are both **17:00 New York**.

So the anchor is the **5pm New York FX rollover**, and the broker's H4 boundaries are
17:00/21:00/01:00/05:00/09:00/13:00 New York — which land on 21, 01, 05, 09, 13, 17
UTC in summer and 22, 02, 06, 10, 14, 18 in winter, exactly the two hour-sets measured.

The anchor is therefore defined in **wall-clock New York terms**, not as an offset from
UTC, and it is resolved through ``zoneinfo`` so future DST rule changes are handled by
the tz database rather than by us. A hardcoded offset would be wrong twice a year.

Deliberate consequences that callers must respect:

  - **An H4 bar crosses the calendar day.** The 21:00 UTC bar spans 21:00-01:00 UTC, so
    a bar's UTC date does not identify its trading day. Daily aggregation rolls at
    17:00 New York too.
  - **The weekend gap is 52h** (Friday 17:00 UTC -> Sunday 21:00 UTC in summer), and its
    length changes on DST weekends. Gap checks must use the grid, not a fixed tolerance.
"""

from __future__ import annotations

import os
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from core.contracts import Timeframe

__all__ = [
    "BROKER_GRID_TZ",
    "BROKER_GRID_ANCHOR_HOUR",
    "bar_open",
    "is_on_grid",
    "grid_stamps",
    "next_bar_open",
    "trading_day",
]

#: The broker's server day is anchored to the New York FX rollover.
BROKER_GRID_TZ = "America/New_York"

#: Local hour at which the broker's trading day begins (17:00 = the 5pm NY rollover).
BROKER_GRID_ANCHOR_HOUR = 17

#: Set to "1" to assert the UTC 00:00 floor instead — exists only so tests can
#: demonstrate what the old behaviour produced. Never set this in production.
_LEGACY_UTC_FLOOR = os.environ.get("BAR_GRID_LEGACY_UTC_FLOOR") == "1"


def _require_aware(moment: datetime) -> None:
    if moment.tzinfo is None:
        raise ValueError(
            "bar_open needs a timezone-aware datetime; a naive datetime would be "
            "silently interpreted as UTC and could land on the wrong bar"
        )


def bar_open(
    moment: datetime,
    timeframe: Timeframe,
    *,
    tz: str = BROKER_GRID_TZ,
    anchor_hour: int = BROKER_GRID_ANCHOR_HOUR,
) -> datetime:
    """The UTC instant at which the bar containing ``moment`` opened.

    The grid is anchored on ``anchor_hour`` in ``tz`` **wall-clock** terms, then
    converted to UTC. Wall-clock is the correct frame because the broker defines its
    day boundary in local time — which is precisely why the UTC offset moves.
    """
    _require_aware(moment)
    if _LEGACY_UTC_FLOOR:
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        seconds = int((moment.astimezone(timezone.utc) - epoch).total_seconds())
        floored = seconds - (seconds % timeframe.seconds)
        return epoch + timedelta(seconds=floored)

    local = moment.astimezone(ZoneInfo(tz))
    bar_minutes = timeframe.seconds // 60
    anchor_minutes = anchor_hour * 60

    # Minutes past the anchor, wrapped into one bar.
    offset = (local.hour * 60 + local.minute - anchor_minutes) % bar_minutes

    # Work in whole minutes since local midnight, letting divmod handle the case
    # where the bar opened on a previous local day (always true for D1, and true for
    # the 01:00 H4 bar).
    day_shift, minutes_since_midnight = divmod(local.hour * 60 + local.minute - offset, 1440)

    floored_local = (
        datetime.combine(local.date(), time(0, 0))
        + timedelta(days=day_shift, minutes=minutes_since_midnight)
    ).replace(tzinfo=ZoneInfo(tz))

    return floored_local.astimezone(timezone.utc)


def is_on_grid(
    moment: datetime,
    timeframe: Timeframe,
    *,
    tz: str = BROKER_GRID_TZ,
    anchor_hour: int = BROKER_GRID_ANCHOR_HOUR,
) -> bool:
    """True if ``moment`` is exactly a bar boundary on the broker's grid."""
    _require_aware(moment)
    return moment.astimezone(timezone.utc) == bar_open(
        moment, timeframe, tz=tz, anchor_hour=anchor_hour
    )


def next_bar_open(
    moment: datetime,
    timeframe: Timeframe,
    *,
    tz: str = BROKER_GRID_TZ,
    anchor_hour: int = BROKER_GRID_ANCHOR_HOUR,
) -> datetime:
    """The open of the bar *after* the one containing ``moment``."""
    current = bar_open(moment, timeframe, tz=tz, anchor_hour=anchor_hour)
    # Step in wall-clock local time so the next boundary is the next one the broker
    # would actually open, including across a DST change.
    local = current.astimezone(ZoneInfo(tz)) + timedelta(minutes=timeframe.seconds // 60)
    return bar_open(local, timeframe, tz=tz, anchor_hour=anchor_hour)


def grid_stamps(
    start: datetime,
    end: datetime,
    timeframe: Timeframe,
    *,
    tz: str = BROKER_GRID_TZ,
    anchor_hour: int = BROKER_GRID_ANCHOR_HOUR,
) -> list[datetime]:
    """Every bar-open instant in ``[start, end)``, in UTC, ascending.

    Bounded deliberately: this is a convenience for tests and coverage checks, not a
    way to build unbounded grids at runtime.
    """
    _require_aware(start)
    _require_aware(end)
    if end <= start:
        return []
    stamps: list[datetime] = []
    cursor = bar_open(start, timeframe, tz=tz, anchor_hour=anchor_hour)
    guard = 0
    while cursor < end:
        if cursor >= start:
            stamps.append(cursor)
        cursor = next_bar_open(cursor, timeframe, tz=tz, anchor_hour=anchor_hour)
        guard += 1
        if guard > 200_000:
            raise RuntimeError("grid_stamps runaway — check start/end ordering")
    return stamps


def trading_day(
    moment: datetime,
    *,
    tz: str = BROKER_GRID_TZ,
    anchor_hour: int = BROKER_GRID_ANCHOR_HOUR,
) -> str:
    """The broker's trading day a bar belongs to, as ``YYYY-MM-DD``.

    The day rolls at 17:00 New York, so a bar stamped 21:00 UTC belongs to that
    *local* date's session even though its UTC date may differ. Using the UTC date
    directly is the bug this function exists to prevent.
    """
    _require_aware(moment)
    tzinfo = ZoneInfo(tz)
    local = moment.astimezone(tzinfo)
    if local.hour < anchor_hour:
        local = local - timedelta(days=1)
    return local.strftime("%Y-%m-%d")
