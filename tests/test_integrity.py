"""Integrity-check tests (R-9.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Candle, Timeframe
from data.integrity import check_series, covers_a_saturday


def bar(when: datetime, price: float = 1.1000, timeframe: Timeframe = Timeframe.H1) -> Candle:
    return Candle(
        symbol="EURUSD", timeframe=timeframe,
        open=price, high=price + 0.0010, low=price - 0.0010, close=price + 0.0005,
        volume=100.0, timestamp=when,
    )


def clock(y, m, d, h=0, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


def hourly_series(start: datetime, count: int) -> list[Candle]:
    return [bar(start + timedelta(hours=i)) for i in range(count)]


class TestSaturdayDetection:
    def test_gap_spanning_saturday_is_detected(self):
        # 2026-10-02 is a Friday, 2026-10-04 a Sunday.
        assert covers_a_saturday(clock(2026, 10, 2, 21), clock(2026, 10, 4, 22)) is True

    def test_weekday_gap_is_not_a_saturday(self):
        # 2026-10-05 Monday -> same day later
        assert covers_a_saturday(clock(2026, 10, 5, 10), clock(2026, 10, 5, 15)) is False

    def test_reversed_interval_is_not_a_saturday(self):
        assert covers_a_saturday(clock(2026, 10, 4, 22), clock(2026, 10, 2, 21)) is False


class TestCleanSeries:
    def test_contiguous_hourly_series_is_ok(self):
        report = check_series(hourly_series(clock(2026, 3, 2, 0), 48))
        assert report.ok is True
        assert report.duplicates == []
        assert report.unexpected_gaps == []
        assert report.bars == 48
        assert report.first == clock(2026, 3, 2, 0)
        assert report.last == clock(2026, 3, 3, 23)

    def test_empty_series(self):
        report = check_series([])
        assert report.bars == 0
        assert report.ok is True


class TestFaults:
    def test_duplicate_timestamp_reported(self):
        candles = hourly_series(clock(2026, 3, 2, 0), 3)
        candles.append(bar(clock(2026, 3, 2, 1)))
        report = check_series(candles)
        assert len(report.duplicates) == 1
        assert report.ok is False

    def test_out_of_order_bar_reported_not_repaired(self):
        series = hourly_series(clock(2026, 3, 2, 0), 3)
        shuffled = [series[1], series[0], series[2]]
        report = check_series(shuffled)
        assert report.out_of_order == [series[0].timestamp]
        assert report.ok is False

    def test_unexpected_gap_reported(self):
        candles = [
            bar(clock(2026, 10, 5, 10)),   # Monday
            bar(clock(2026, 10, 5, 15)),   # Monday, 5 hours later
        ]
        report = check_series(candles)
        assert len(report.unexpected_gaps) == 1
        assert report.unexpected_gaps[0].missing_bars == 4
        assert report.ok is False

    def test_weekend_gap_is_expected_not_a_fault(self):
        candles = [
            bar(clock(2026, 10, 2, 20)),   # Friday
            bar(clock(2026, 10, 2, 21)),   # Friday close
            bar(clock(2026, 10, 4, 22)),   # Sunday open
            bar(clock(2026, 10, 4, 23)),
        ]
        report = check_series(candles)
        assert len(report.weekend_gaps) == 1
        assert report.unexpected_gaps == []
        assert report.ok is True, report.summary()
        assert "expected weekend gap" in report.summary()

    def test_long_gap_covering_saturday_is_not_excused(self):
        # A three-month hole happens to contain Saturdays but is not the weekly close.
        candles = [bar(clock(2026, 1, 5, 10)), bar(clock(2026, 4, 6, 10))]
        report = check_series(candles)
        assert report.unexpected_gaps, "a 3-month hole must not be excused as a weekend gap"
        assert report.ok is False

    def test_dst_shifted_weekend_gap_is_still_expected(self):
        # Regression, matching the real Yahoo data: across the late-October DST
        # transition the weekly gap becomes Thu 23:00 -> Mon 00:00, i.e.
        # 3 days + 1 hour, and was misclassified as unexpected data loss.
        candles = [
            bar(clock(2026, 10, 22, 23)),   # Thursday, pre-shift stamp
            bar(clock(2026, 10, 26, 0)),    # Monday, one hour past 3 days
        ]
        report = check_series(candles)
        assert (candles[1].timestamp - candles[0].timestamp) == timedelta(days=3, hours=1)
        assert report.unexpected_gaps == [], report.summary()
        assert len(report.weekend_gaps) == 1
        assert report.ok is True

    def test_gap_beyond_the_dst_allowance_is_still_a_fault(self):
        # The DST allowance must not become a blanket excuse for real holes.
        candles = [bar(clock(2026, 10, 22, 23)), bar(clock(2026, 10, 27, 0))]
        report = check_series(candles)
        assert report.unexpected_gaps, "a 4-day hole must still be reported"


class TestStaleness:
    def test_stale_series_flagged(self):
        candles = hourly_series(clock(2026, 3, 2, 0), 5)
        now = clock(2026, 3, 2, 12)
        report = check_series(candles, reference_now=now, max_staleness_seconds=3600)
        assert report.stale is True
        assert any("stale" in issue for issue in report.issues)

    def test_fresh_series_not_stale(self):
        candles = hourly_series(clock(2026, 3, 2, 0), 5)
        now = clock(2026, 3, 2, 4, 30)
        report = check_series(candles, reference_now=now, max_staleness_seconds=3600)
        assert report.stale is False
        assert report.ok is True

    def test_staleness_not_checked_without_threshold(self):
        candles = hourly_series(clock(2026, 3, 2, 0), 5)
        report = check_series(candles, reference_now=clock(2026, 3, 5, 0))
        assert report.stale is False


class TestDailyTimeframe:
    def test_daily_weekend_gap_is_expected(self):
        candles = [bar(clock(2026, 10, 2), 1.1, Timeframe.D1),
                   bar(clock(2026, 10, 5), 1.1, Timeframe.D1)]
        report = check_series(candles)
        assert len(report.weekend_gaps) == 1
        assert report.unexpected_gaps == []

    def test_daily_series_reports_daily_interval(self):
        candles = [bar(clock(2026, 10, d), 1.1, Timeframe.D1) for d in (5, 6, 7, 8)]
        report = check_series(candles)
        assert report.timeframe is Timeframe.D1
        assert report.ok is True
