"""When not to trade — the R-4.4 windows, defined once.

**Why a shared module.** The risk manager already vetoes these windows in live trading. If
the backtester implements its own version, the two will drift, and the failure mode is the
worst kind: the backtest trades through a window that live refuses, so the backtest looks
better than the system can achieve. One definition, imported by both.

Two windows, both from R-4.4:

* **Rollover** — the spread widens sharply here. Measured on the demo: **~9× wider** at
  21:00 UTC against calm hours, with the onset beginning **earlier for crosses** (EURJPY is
  already 2.7× by 20:00 while the USD pairs are still flat). See D-046.
* **Weekly open** — the first bars after the weekend gap, when liquidity is thin.

Both are stated as explicit parameters rather than magic numbers, so the caller declares the
policy and this module only implements it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from costs.symbol_costs import SymbolCosts

__all__ = [
    "rollover_instant",
    "is_rollover",
    "is_weekly_open",
    "seconds_since_previous",
    "is_week_open_bar",
    "is_market_open",
    "SESSION_TZ",
    "SESSION_BOUNDARY_HOUR",
]


def rollover_instant(when: datetime, costs: SymbolCosts) -> datetime:
    """The swap rollover on ``when``'s UTC day, per the broker's own ``swapTime``.

    Taken from the symbol record rather than hardcoded: it is a **fixed** minutes-past-UTC-
    midnight (measured as 1260 = 21:00 UTC), while the broker's *day boundary* moves with New
    York DST (D-034). Those two facts are in tension — recorded in D-040 — and the fixed
    field is what the broker actually charges on, so the window follows the field.
    """
    moment = when.astimezone(timezone.utc)
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(minutes=costs.swap_time_minutes_utc)


def is_rollover(
    when: datetime,
    costs: SymbolCosts,
    *,
    margin_minutes: int = 10,
    lead_minutes: int | None = None,
) -> bool:
    """True inside the rollover window around the broker's swap time.

    ``margin_minutes`` extends the window after the rollover. ``lead_minutes`` extends it
    *before*, defaulting to ``margin_minutes`` for symmetric behaviour.

    The lead exists because the widening does not begin exactly at the swap time for every
    pair: **EURJPY is already ~2.7× by 20:00 while the USD pairs are flat**, so a window
    starting precisely at 21:00 is too narrow for crosses (D-046). Whether to widen the lead
    for crosses is a policy choice the caller makes; this function only implements it.
    """
    lead = margin_minutes if lead_minutes is None else lead_minutes
    moment = when.astimezone(timezone.utc)
    delta_minutes = (moment - rollover_instant(moment, costs)).total_seconds() / 60.0
    return -lead <= delta_minutes <= margin_minutes


def seconds_since_previous(when: datetime, previous: datetime | None) -> float | None:
    """Seconds between two bars, or ``None`` if there is no previous bar."""
    if previous is None:
        return None
    return (when - previous).total_seconds()


def is_week_open_bar(
    when: datetime, previous: datetime | None, *, gap_hours: float = 48.0
) -> bool:
    """True if ``when`` is the first bar after a weekend-scale gap.

    Detected from the **data** rather than a hardcoded weekday, because the week opens at the
    broker's rollover (Sunday 17:00 New York) and that instant moves with DST (D-034).

    A ``previous`` of ``None`` is the start of the data, not a weekly open.
    """
    delta = seconds_since_previous(when, previous)
    return delta is not None and delta >= gap_hours * 3600.0


def is_weekly_open(
    when: datetime, week_open: datetime | None, *, window_minutes: int = 30
) -> bool:
    """True if ``when`` is inside the first ``window_minutes`` after ``week_open``.

    Takes the open instant rather than deriving it, because a single bar pair can only say
    *whether* a gap preceded it — not how far into the week we are. The caller records the
    open when it sees one (via :func:`is_week_open_bar`) and asks this afterwards.

    Half-open interval: the open bar itself counts, a bar exactly ``window_minutes`` later
    does not.
    """
    if week_open is None:
        return False
    minutes = (when - week_open).total_seconds() / 60.0
    return 0.0 <= minutes < window_minutes


#: The broker's session anchor. FX opens and closes at 17:00 in New York, which is why the
#: rollover moves with US DST (D-052) and why nothing here is expressed in UTC hours.
SESSION_TZ = "America/New_York"

#: The hour, local to SESSION_TZ, at which the week opens and closes.
SESSION_BOUNDARY_HOUR = 17


def is_market_open(when: datetime, *, tz: str = SESSION_TZ) -> bool:
    """Whether spot FX should be trading at ``when``.

    Determined from the **session anchor**, not from a UTC hour or a bare weekday, because the
    week opens Sunday 17:00 New York and closes Friday 17:00 New York — and both instants move
    with US DST.

    **Weekends only.** Market holidays (New Year, Christmas, Thanksgiving, and the half-days
    around them) are *not* handled: they would need a maintained calendar, and a wrong
    calendar is worse than an honest absence. A caller that gets ``True`` on Christmas Day is
    being told "not a weekend", which is true.

    This exists to let a sampler say *why* it collected nothing. Conflating a closed market
    with a broken connection is how a three-day outage reads as a quiet weekend.
    """
    local = when.astimezone(ZoneInfo(tz))
    weekday = local.weekday()          # 0 = Monday
    hour = local.hour

    if weekday == 5:                   # Saturday: closed all day
        return False
    if weekday == 6:                   # Sunday: opens at the boundary
        return hour >= SESSION_BOUNDARY_HOUR
    if weekday == 4:                   # Friday: closes at the boundary
        return hour < SESSION_BOUNDARY_HOUR
    return True                        # Monday to Thursday
