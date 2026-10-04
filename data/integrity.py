"""Data integrity checks.

Spec references:
  - R-9.2   detect gaps, duplicate bars, out-of-order and stale data

The FX week runs from Sunday ~21:00 UTC to Friday ~21:00 UTC, so a missing
Saturday is *expected*, not a data fault. Gaps are therefore classified rather
than merely counted — a naive gap check on forex data produces a false alarm
every single week, which trains the operator to ignore the alert.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from core.contracts import Candle, Timeframe, utcnow

__all__ = ["Gap", "IntegrityReport", "covers_a_saturday", "check_series"]

#: A gap must exceed this multiple of the bar interval to be worth reporting.
DEFAULT_GAP_FACTOR = 1.5

#: Beyond this span a gap is treated as missing data, not the weekly close.
#: The allowance above 3 days is not slop: a normal Friday-to-Sunday gap becomes
#: 3 days + 1 hour across a DST transition, because the broker/Yahoo stamps bars
#: in exchange-local time. A hard 3-day cap misclassifies two weekends a year as
#: data faults — which is how an operator learns to ignore the alert.
MAX_WEEKEND_GAP = timedelta(days=3, hours=6)


def covers_a_saturday(after: datetime, before: datetime) -> bool:
    """True when the interval (after, before) contains a Saturday.

    The FX market is closed across Saturday, so this is the signature of the
    normal weekly close rather than a data outage.
    """
    if before <= after:
        return False
    day = after.date()
    end = before.date()
    while day <= end:
        if day.weekday() == 5:  # Saturday
            return True
        day += timedelta(days=1)
    return False


@dataclass(frozen=True, slots=True)
class Gap:
    """A missing span between two consecutive bars."""

    after: datetime
    before: datetime
    missing_bars: int
    is_weekend: bool

    @property
    def span(self) -> timedelta:
        return self.before - self.after

    def __str__(self) -> str:
        kind = "weekend" if self.is_weekend else "UNEXPECTED"
        return f"{kind} gap {self.after.isoformat()} -> {self.before.isoformat()} ({self.missing_bars} bars)"


@dataclass
class IntegrityReport:
    """Result of validating one symbol/timeframe series."""

    symbol: str
    timeframe: Timeframe
    bars: int
    first: datetime | None = None
    last: datetime | None = None
    duplicates: list[datetime] = field(default_factory=list)
    out_of_order: list[datetime] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)
    staleness_seconds: float | None = None
    stale: bool = False

    @property
    def unexpected_gaps(self) -> list[Gap]:
        return [g for g in self.gaps if not g.is_weekend]

    @property
    def weekend_gaps(self) -> list[Gap]:
        return [g for g in self.gaps if g.is_weekend]

    @property
    def issues(self) -> list[str]:
        problems: list[str] = []
        if self.duplicates:
            problems.append(f"{len(self.duplicates)} duplicate timestamp(s)")
        if self.out_of_order:
            problems.append(f"{len(self.out_of_order)} out-of-order bar(s)")
        if self.unexpected_gaps:
            problems.append(f"{len(self.unexpected_gaps)} unexpected gap(s)")
        if self.stale:
            problems.append(f"stale data ({self.staleness_seconds:.0f}s since last bar)")
        return problems

    @property
    def ok(self) -> bool:
        return not self.issues

    def summary(self) -> str:
        if self.ok:
            return (
                f"{self.symbol} {self.timeframe.value}: OK — {self.bars} bars, "
                f"{len(self.weekend_gaps)} expected weekend gap(s)"
            )
        return f"{self.symbol} {self.timeframe.value}: " + "; ".join(self.issues)


def check_series(
    candles: list[Candle],
    *,
    reference_now: datetime | None = None,
    max_staleness_seconds: float | None = None,
    gap_factor: float = DEFAULT_GAP_FACTOR,
) -> IntegrityReport:
    """Validate a chronological series of candles.

    ``candles`` need not be pre-sorted; ordering faults are reported rather than
    silently repaired, because a mis-ordered series usually means an upstream bug.
    """
    if not candles:
        return IntegrityReport(symbol="", timeframe=Timeframe.H1, bars=0)

    symbol = candles[0].symbol
    timeframe = candles[0].timeframe
    expected = timedelta(seconds=timeframe.seconds)
    threshold = expected * gap_factor

    report = IntegrityReport(symbol=symbol, timeframe=timeframe, bars=len(candles))
    seen: set[datetime] = set()
    ordered = sorted(candles, key=lambda c: c.timestamp)
    report.first = ordered[0].timestamp
    report.last = ordered[-1].timestamp

    # Duplicates / out-of-order, judged on the series as supplied.
    for i, candle in enumerate(candles):
        if candle.timestamp in seen:
            report.duplicates.append(candle.timestamp)
        seen.add(candle.timestamp)
        if i > 0 and candle.timestamp < candles[i - 1].timestamp:
            report.out_of_order.append(candle.timestamp)

    # Gaps between consecutive bars in time order.
    for previous, current in zip(ordered, ordered[1:]):
        delta = current.timestamp - previous.timestamp
        if delta <= threshold:
            continue
        missing = max(1, round(delta / expected) - 1)
        is_weekend = covers_a_saturday(previous.timestamp, current.timestamp) and (
            delta <= MAX_WEEKEND_GAP
        )
        report.gaps.append(
            Gap(
                after=previous.timestamp,
                before=current.timestamp,
                missing_bars=missing,
                is_weekend=is_weekend,
            )
        )

    if reference_now is not None and max_staleness_seconds is not None:
        reference = reference_now if reference_now.tzinfo else reference_now.astimezone()
        age = (reference - ordered[-1].timestamp).total_seconds()
        report.staleness_seconds = age
        report.stale = age > max_staleness_seconds

    return report
