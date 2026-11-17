"""Answering "what was the spread for this symbol at this moment?" from measurements.

The cost model was flat: one spread per symbol, applied regardless of when a trade was
opened. That is wrong in a way D-046 measured — at 21:00 UTC the spread is **~9× wider**
than calm hours — and it means every backtest to date has charged calm-hour spreads to
trades that opened during the rollover.

**A round trip crosses the spread once**, paid across the entry and the exit fill (see the
engine's `_close_trade`). So the moment that matters is not "was the trade held at 21:00" but
"did it *enter or exit* at 21:00". Holding through the rollover does not re-pay the spread;
it only pays swap, which was already modelled. This module supplies the per-moment number;
the engine decides which moments to ask about.

**Unmeasured buckets fall back, they do not interpolate.** The store has 14 of 24 hours, and
some buckets hold two samples. A median of two is not a measurement, so buckets below
``min_samples`` are treated as absent and the caller's default is used instead. Hiding a gap
with an interpolation would be the same mistake as D-045 — a confident number over an
unmeasured hour.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

__all__ = ["MeasuredSpreadLookup"]

#: The broker's session anchor (D-034, D-052). Buckets are keyed in this zone, not in UTC,
#: because the rollover follows 17:00 New York and therefore moves with US DST.
SESSION_TZ = ZoneInfo("America/New_York")

#: A bucket needs at least this many samples before its median is trusted. Deliberately
#: above 1: a single observation says what the spread *was*, not what it *is*.
DEFAULT_MIN_SAMPLES = 5


def _ny_parts(when: datetime) -> tuple[int, int]:
    """``(hour, weekday)`` in the session timezone. Used to derive buckets from ``ts``."""
    local = when.astimezone(SESSION_TZ)
    return local.hour, local.weekday()


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


@dataclass(frozen=True)
class MeasuredSpreadLookup:
    """Measured spreads by (symbol, hour) and, where the data supports it, (symbol, hour,
    weekday).

    The cascade is most-specific-first:

        1. ``(symbol, hour, weekday)`` — the best answer, when that bucket has samples
        2. ``(symbol, hour)`` — every bucket in the store has at least one
        3. ``None`` — unmeasured; the caller's flat default applies

    Step 3 is a real outcome, not an error. It is the honest answer for the ten hours the
    sampler has never covered.
    """

    by_hour_weekday: Mapping[tuple[str, int, int], float] = field(default_factory=dict)
    by_hour: Mapping[tuple[str, int], float] = field(default_factory=dict)
    counts: Mapping[tuple[str, int], int] = field(default_factory=dict)

    # ------------------------------------------------------------------ #
    @classmethod
    def from_store(
        cls, path: str | Path, *, min_samples: int = DEFAULT_MIN_SAMPLES
    ) -> "MeasuredSpreadLookup":
        """Build from a spread profile store. Missing store → an empty lookup.

        **Reads both schemas.** A store written before the New York migration has no
        ``ny_hour`` column, and the first version of this function queried it unconditionally:
        the query raised, an ``except`` swallowed it, and an *empty* lookup was returned — which
        behaves exactly like "this store has no data". Three backtest runs were then labelled
        "measured" while silently using flat spreads (see D-058).

        ``ts`` is stored in every version, and the New York hour is a pure function of it, so a
        pre-migration store is **derived** rather than given up on.

        An empty lookup is still possible — an absent file, or a store with no usable rows — but
        it is now a real answer about the data rather than a swallowed exception.
        """
        store = Path(path)
        if not store.exists():
            return cls()

        connection = sqlite3.connect(str(store))
        try:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(spread_samples)")}
            if not columns:
                return cls()            # not a profile store
            if "ny_hour" in columns:
                rows = connection.execute(
                    "SELECT symbol, ny_hour, ny_weekday, pips FROM spread_samples "
                    "WHERE ny_hour IS NOT NULL"
                ).fetchall()
            else:
                # Pre-migration store: derive the bucket from `ts`.
                rows = [
                    (str(symbol), hour, weekday, float(pips))
                    for symbol, ts, pips in connection.execute(
                        "SELECT symbol, ts, pips FROM spread_samples")
                    for hour, weekday in (_ny_parts(datetime.fromtimestamp(ts, tz=timezone.utc)),)
                ]
        except sqlite3.DatabaseError:
            return cls()
        finally:
            connection.close()

        by_hour_weekday_raw: dict[tuple[str, int, int], list[float]] = {}
        by_hour_raw: dict[tuple[str, int], list[float]] = {}
        for symbol, hour, weekday, pips in rows:
            key_hw = (str(symbol).upper(), int(hour), int(weekday))
            key_h = (str(symbol).upper(), int(hour))
            by_hour_weekday_raw.setdefault(key_hw, []).append(float(pips))
            by_hour_raw.setdefault(key_h, []).append(float(pips))

        by_hour_weekday = {
            key: _median(values)
            for key, values in by_hour_weekday_raw.items()
            if len(values) >= min_samples
        }
        by_hour = {
            key: _median(values)
            for key, values in by_hour_raw.items()
            if len(values) >= min_samples
        }
        counts = {key: len(values) for key, values in by_hour_raw.items()}

        return cls(by_hour_weekday=by_hour_weekday, by_hour=by_hour, counts=counts)

    # ------------------------------------------------------------------ #
    def lookup(self, symbol: str, when: datetime) -> float | None:
        """The measured spread in pips, or ``None`` if this moment is unmeasured.

        The moment is converted to the **session timezone** before matching, because that is
        how the buckets are keyed (D-052). Matching on the UTC hour would put a 21:00-UTC
        sample taken in summer into the same bucket as a 21:00-UTC sample taken in winter —
        and the rollover sits at 21:00 UTC in one and 22:00 UTC in the other, so those are two
        different markets.
        """
        local = when.astimezone(SESSION_TZ)
        key_hw = (symbol.upper(), local.hour, local.weekday())
        if key_hw in self.by_hour_weekday:
            return self.by_hour_weekday[key_hw]
        key_h = (symbol.upper(), local.hour)
        return self.by_hour.get(key_h)

    def spread_pips(self, symbol: str, when: datetime, default: float) -> float:
        """Measured spread if available, else ``default`` unchanged."""
        measured = self.lookup(symbol, when)
        return default if measured is None else measured

    # ------------------------------------------------------------------ #
    def coverage_over(self, symbol: str, whens: Iterable[datetime]) -> float:
        """Fraction of ``whens`` that have a measured bucket for this symbol.

        **0.0 means the lookup is INERT** — every call falls back to the caller's flat default,
        so a run labelled "measured" is really the flat model wearing a better name.

        That happened silently on the D1 history (D-057): the profile covers one month, the D1
        history ends before it starts, and **0 of 6,061** bars were covered. Every cost figure
        was therefore the optimistic one while the output said "measured". The same defect
        class as D-045's headline and D-052's blended bucket — a confident label over an
        unexamined cause — and this is the check that makes it visible.
        """
        moments = list(whens)
        if not moments:
            return 0.0
        covered = sum(1 for m in moments if self.lookup(symbol, m) is not None)
        return covered / len(moments)

    # ------------------------------------------------------------------ #
    def measured_hours(self, symbol: str) -> list[int]:
        return sorted(h for (sym, h) in self.by_hour if sym == symbol.upper())

    def describe(self) -> str:
        symbols = sorted({sym for (sym, _) in self.by_hour})
        if not symbols:
            return "MeasuredSpreadLookup(empty — every lookup falls back to the flat model)"
        lines = [f"MeasuredSpreadLookup: {len(symbols)} symbols"]
        for symbol in symbols:
            hours = self.measured_hours(symbol)
            finest = sum(1 for k in self.by_hour_weekday if k[0] == symbol)
            lines.append(
                f"  {symbol:<7} {len(hours):>2}/24 hours measured, "
                f"{finest} hour+weekday buckets trusted"
            )
        return "\n".join(lines)
