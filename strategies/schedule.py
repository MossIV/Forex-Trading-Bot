"""When a strategy re-ranks — one module, two named rules, no third copy.

**Why this module exists.** `carry`, `tsmom` and `cross_sectional` all need the same thing
("should this bar produce a fresh ranking?") and each had written its own inline
`len(history) % rebalance_days` check. Three copies of a rule is how three strategies end up
disagreeing about what "monthly" means, and the duplication was already hiding a real problem:

**The bar-count rule anchors its phase to the DATA WINDOW, not the calendar.** `len(history)` is
the number of bars since the series began, so which bars are rebalance bars depends on where the
cached series starts. Re-fetching history further back — or slicing a different window — silently
moves every rebalance date and therefore every trade. The results are reproducible for a given
cache and not reproducible in principle.

The calendar rule fixes that by anchoring to the **trading day**, which this project already
defines: the day rolls at 17:00 New York, so it is `core.bar_grid.trading_day`, not the UTC date.
Two documented consequences, stated rather than hidden:

* **21 calendar days is not a month.** A month averages 30.4 days, so an "every 21 days" schedule
  drifts ~9 days per quarter against the calendar it is named after. The search's labels say
  `21d`, and this docstring says the same thing, because the earlier label said "monthly" and the
  rule was neither monthly nor anchored.
* The calendar rule re-ranks on a fixed set of dates **forever**, so it does not move when the
  cache changes. That is the whole point.

**Which rule each strategy uses, and why they differ.** `cross_sectional` uses the calendar rule.
`carry` and `tsmom` still pass `anchor="bars"` — deliberately, and **not** because that rule is
better: their published numbers (D-061, D-064, D-065) were produced under it, and switching them
moves every rebalance bar and therefore every trade. Unifying them is a separate, results-changing
change with its own decision entry. Until then the asymmetry is explicit here rather than
discovered later.
"""

from __future__ import annotations

from datetime import date, datetime

from core.bar_grid import trading_day

__all__ = ["rebalance_due", "rebalance_due_bars", "rebalance_due_calendar", "ANCHORS"]

#: The two anchors. A strategy declares one; nothing defaults silently.
ANCHORS = ("bars", "calendar")


def rebalance_due_bars(bar_count: int, rebalance_days: int) -> bool:
    """Due when ``bar_count`` lands on the ``rebalance_days`` grid, counted from the series start.

    ``rebalance_days <= 1`` means every bar. The phase is anchored to the first bar of whatever
    series is being replayed — see the module docstring for why that is a reproducibility hazard.
    """
    if rebalance_days <= 1:
        return True
    return bar_count % rebalance_days == 0


def rebalance_due_calendar(when: datetime, rebalance_days: int) -> bool:
    """Due on a fixed calendar cadence: the trading-day ordinal modulo ``rebalance_days``.

    Anchored to the **trading day** (rolling at 17:00 New York, per `core.bar_grid`) so the
    schedule is the same set of dates no matter which window is replayed.

    The epoch is the proleptic Gregorian ordinal, so the phase is a property of the calendar
    alone. Two bars on the same trading day always agree, which is what lets a strategy be
    called at several execution bars inside one day without re-ranking more than once.
    """
    if rebalance_days <= 1:
        return True
    return date.fromisoformat(trading_day(when)).toordinal() % rebalance_days == 0


def rebalance_due(
    *,
    anchor: str,
    when: datetime,
    bar_count: int,
    rebalance_days: int,
) -> bool:
    """Dispatch on ``anchor``. An unknown anchor raises rather than guessing.

    A silent fallback here would mean a strategy's schedule depends on a typo, which is the
    failure this module exists to prevent.
    """
    if anchor == "bars":
        return rebalance_due_bars(bar_count, rebalance_days)
    if anchor == "calendar":
        return rebalance_due_calendar(when, rebalance_days)
    raise ValueError(f"unknown rebalance anchor {anchor!r}; expected one of {ANCHORS}")
