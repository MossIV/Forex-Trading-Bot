"""Spread profiles: accumulated samples, bucketed by session.

**Why a store rather than a longer run.** A single sample can only describe the moment it
was taken. The 150s reading in V29 was taken at 05:32 UTC — the Asian session, the calmest
of the day — and reported a p10/median/p90 band only 0.1 pip wide. Meanwhile the rollover
window that R-4.4 exists to avoid was **never sampled at all**.

Running for a week in one go is not possible here. What *is* possible is a store that
accepts samples from repeated short runs and aggregates them into a per-session profile, so
the picture improves every time the sampler runs. That is the difference between a
measurement and an anecdote.

Buckets are **hour-of-day in UTC**, because that is the axis along which FX liquidity
actually varies. Weekday is kept separately because the week boundary is not a weekday —
the market opens Sunday 17:00 New York (D-034) and the first bars after it behave unlike
any other hour.

**Coverage is reported, not assumed.** A profile with three of twenty-four hours sampled is
not a profile, and the API makes that visible rather than averaging over the gap.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

__all__ = ["SpreadSample", "HourProfile", "SpreadProfile", "DEFAULT_PROFILE_PATH"]

DEFAULT_PROFILE_PATH = "reports/spread_profile.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS spread_samples (
    symbol  TEXT    NOT NULL,
    ts      INTEGER NOT NULL,   -- epoch seconds, UTC
    hour    INTEGER NOT NULL,   -- 0-23 UTC
    weekday INTEGER NOT NULL,   -- 0 = Monday
    pips    REAL    NOT NULL,
    PRIMARY KEY (symbol, ts)
);
CREATE INDEX IF NOT EXISTS idx_spread_lookup ON spread_samples (symbol, hour);
"""

#: The sessions, in UTC, as (name, start_hour, end_hour_exclusive). Used only for reporting;
#: nothing is filtered on them, because a session that is quiet this month may not be next.
SESSIONS = (
    ("Sydney", 21, 24),
    ("Tokyo", 0, 8),
    ("London", 7, 16),
    ("New York", 12, 21),
    ("rollover", 20, 22),      # R-4.4's danger window, centred on 21:00 UTC
)


@dataclass(frozen=True)
class SpreadSample:
    symbol: str
    ts: int
    hour: int
    weekday: int
    pips: float

    @classmethod
    def from_moment(cls, symbol: str, when: datetime, pips: float) -> "SpreadSample":
        moment = when.astimezone(timezone.utc)
        return cls(symbol=symbol.upper(), ts=int(moment.timestamp()),
                   hour=moment.hour, weekday=moment.weekday(), pips=float(pips))


@dataclass(frozen=True)
class HourProfile:
    hour: int
    count: int
    median: float
    p10: float
    p90: float
    worst: float

    @property
    def spread_ratio(self) -> float:
        """p90 / p10 — how much the spread moves within this hour.

        A ratio near 1 means a stable hour; a large one means the hour contains both cheap
        and expensive conditions, and a single median would hide that.
        """
        return self.p90 / self.p10 if self.p10 else float("inf")

    def describe(self, baseline: float | None = None) -> str:
        delta = ""
        if baseline:
            delta = f"  {self.median / baseline:>5.2f}x"
        return (f"  {self.hour:02d}:00  n={self.count:<5} median {self.median:>5.2f}  "
                f"p10 {self.p10:>5.2f}  p90 {self.p90:>5.2f}  worst {self.worst:>5.2f}{delta}")


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


class SpreadProfile:
    """An accumulating, session-bucketed spread store."""

    def __init__(self, path: str | Path = DEFAULT_PROFILE_PATH) -> None:
        self.path = Path(path)
        if self.path.parent != Path(""):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path))
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def __enter__(self) -> "SpreadProfile":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ #
    # Writing
    # ------------------------------------------------------------------ #

    def record(self, samples: list[SpreadSample]) -> int:
        """Append samples. Idempotent on (symbol, timestamp)."""
        if not samples:
            return 0
        rows = [(s.symbol, s.ts, s.hour, s.weekday, s.pips) for s in samples]
        with self._conn:
            self._conn.executemany(
                "INSERT INTO spread_samples (symbol, ts, hour, weekday, pips) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (symbol, ts) DO UPDATE SET pips = excluded.pips",
                rows,
            )
        return len(rows)

    # ------------------------------------------------------------------ #
    # Reading
    # ------------------------------------------------------------------ #

    def symbols(self) -> list[str]:
        return [r[0] for r in self._conn.execute(
            "SELECT DISTINCT symbol FROM spread_samples ORDER BY symbol")]

    def total_samples(self) -> int:
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM spread_samples").fetchone()[0])

    def coverage(self) -> tuple[datetime | None, datetime | None, list[int]]:
        """``(first, last, hours_with_samples)`` — what the profile actually spans."""
        row = self._conn.execute("SELECT MIN(ts), MAX(ts) FROM spread_samples").fetchone()
        hours = [r[0] for r in self._conn.execute(
            "SELECT DISTINCT hour FROM spread_samples ORDER BY hour")]
        if not row or row[0] is None:
            return None, None, []
        return (datetime.fromtimestamp(row[0], tz=timezone.utc),
                datetime.fromtimestamp(row[1], tz=timezone.utc), hours)

    def hourly(self, symbol: str) -> list[HourProfile]:
        rows = self._conn.execute(
            "SELECT hour, pips FROM spread_samples WHERE symbol = ? ORDER BY hour",
            (symbol.upper(),),
        ).fetchall()
        buckets: dict[int, list[float]] = {}
        for hour, pips in rows:
            buckets.setdefault(hour, []).append(float(pips))
        return [
            HourProfile(hour=hour, count=len(values),
                        median=statistics.median(values),
                        p10=_percentile(values, 0.10), p90=_percentile(values, 0.90),
                        worst=max(values))
            for hour, values in sorted(buckets.items())
        ]

    def overall(self, symbol: str) -> HourProfile:
        rows = [float(r[0]) for r in self._conn.execute(
            "SELECT pips FROM spread_samples WHERE symbol = ?", (symbol.upper(),))]
        if not rows:
            return HourProfile(0, 0, float("nan"), float("nan"), float("nan"), float("nan"))
        return HourProfile(hour=-1, count=len(rows), median=statistics.median(rows),
                           p10=_percentile(rows, 0.10), p90=_percentile(rows, 0.90),
                           worst=max(rows))

    # ------------------------------------------------------------------ #
    # What is missing
    # ------------------------------------------------------------------ #

    def uncovered_hours(self) -> list[int]:
        _, _, covered = self.coverage()
        return [h for h in range(24) if h not in covered]

    def session_summary(self, symbol: str) -> list[tuple[str, HourProfile]]:
        """Median spread per named session, from the hours each covers."""
        by_hour = {p.hour: p for p in self.hourly(symbol)}
        out: list[tuple[str, HourProfile]] = []
        for name, start, end in SESSIONS:
            hours = [h % 24 for h in range(start, end)]
            values = [by_hour[h].median for h in hours if h in by_hour]
            if values:
                out.append((name, HourProfile(
                    hour=start, count=sum(by_hour[h].count for h in hours if h in by_hour),
                    median=statistics.median(values),
                    p10=min(by_hour[h].p10 for h in hours if h in by_hour),
                    p90=max(by_hour[h].p90 for h in hours if h in by_hour),
                    worst=max(by_hour[h].worst for h in hours if h in by_hour),
                )))
        return out

    def to_json(self) -> str:
        first, last, hours = self.coverage()
        return json.dumps({
            "samples": self.total_samples(),
            "first": first.isoformat() if first else None,
            "last": last.isoformat() if last else None,
            "hours_covered": hours,
            "hours_missing": self.uncovered_hours(),
            "symbols": {
                symbol: [
                    {"hour": p.hour, "count": p.count, "median": round(p.median, 4),
                     "p10": round(p.p10, 4), "p90": round(p.p90, 4), "worst": round(p.worst, 4)}
                    for p in self.hourly(symbol)
                ]
                for symbol in self.symbols()
            },
        }, indent=2, sort_keys=True)
