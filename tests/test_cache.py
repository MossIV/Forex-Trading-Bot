"""Incremental cache tests (R-9.1)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Candle, Timeframe
from data.cache import OHLCVCache


def clock(y, m, d, h=0) -> datetime:
    return datetime(y, m, d, h, tzinfo=timezone.utc)


def bar(when: datetime, close: float = 1.1000, tf: Timeframe = Timeframe.H1, symbol="EURUSD") -> Candle:
    return Candle(
        symbol=symbol, timeframe=tf,
        open=close - 0.0005, high=close + 0.0010, low=close - 0.0010, close=close,
        volume=250.0, timestamp=when,
    )


def series(start: datetime, count: int, tf: Timeframe = Timeframe.H1, symbol="EURUSD") -> list[Candle]:
    step = timedelta(seconds=tf.seconds)
    return [bar(start + step * i, 1.1000 + i * 0.0001, tf, symbol) for i in range(count)]


@pytest.fixture
def cache(tmp_path) -> OHLCVCache:
    c = OHLCVCache(tmp_path / "ohlcv.sqlite")
    yield c
    c.close()


class TestRoundTrip:
    def test_upsert_then_read_preserves_values(self, cache):
        candles = series(clock(2026, 3, 2), 5)
        assert cache.upsert(candles) == 5
        read = cache.read("EURUSD", Timeframe.H1)
        assert len(read) == 5
        assert read[0].timestamp == candles[0].timestamp
        assert read[0].close == pytest.approx(candles[0].close)
        assert read[-1].timestamp == candles[-1].timestamp

    def test_read_is_oldest_first(self, cache):
        cache.upsert(list(reversed(series(clock(2026, 3, 2), 4))))
        read = cache.read("EURUSD", Timeframe.H1)
        assert [c.timestamp for c in read] == sorted(c.timestamp for c in read)

    def test_symbol_lookup_is_case_insensitive(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 2))
        assert len(cache.read("eurusd", Timeframe.H1)) == 2

    def test_timeframes_are_isolated(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 3, Timeframe.H1))
        cache.upsert(series(clock(2026, 3, 2), 2, Timeframe.D1))
        assert cache.count("EURUSD", Timeframe.H1) == 3
        assert cache.count("EURUSD", Timeframe.D1) == 2

    def test_symbols_isolated(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 2, symbol="EURUSD"))
        cache.upsert(series(clock(2026, 3, 2), 3, symbol="GBPUSD"))
        assert cache.count("EURUSD", Timeframe.H1) == 2
        assert cache.count("GBPUSD", Timeframe.H1) == 3


class TestIncrementalBehaviour:
    def test_reupserting_same_window_is_idempotent(self, cache):
        candles = series(clock(2026, 3, 2), 5)
        cache.upsert(candles)
        cache.upsert(candles)
        assert cache.count("EURUSD", Timeframe.H1) == 5

    def test_overlapping_window_updates_rather_than_duplicates(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 3))
        # Re-fetch the same window with corrected prices, then extend it.
        corrected = series(clock(2026, 3, 2), 5)
        corrected[1] = bar(clock(2026, 3, 2, 1), close=9.9999)
        cache.upsert(corrected)
        assert cache.count("EURUSD", Timeframe.H1) == 5
        stored = {c.timestamp: c for c in cache.read("EURUSD", Timeframe.H1)}
        assert stored[clock(2026, 3, 2, 1)].close == pytest.approx(9.9999)

    def test_upsert_empty_is_a_noop(self, cache):
        assert cache.upsert([]) == 0
        assert cache.count("EURUSD", Timeframe.H1) == 0


class TestRangeAndMetadata:
    def test_read_with_start_and_end(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 10))
        read = cache.read("EURUSD", Timeframe.H1, start=clock(2026, 3, 2, 3), end=clock(2026, 3, 2, 6))
        assert [c.timestamp.hour for c in read] == [3, 4, 5, 6]

    def test_read_limit(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 10))
        assert len(cache.read("EURUSD", Timeframe.H1, limit=4)) == 4

    def test_last_timestamp_empty_cache(self, cache):
        assert cache.last_timestamp("EURUSD", Timeframe.H1) is None

    def test_last_timestamp_populated(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 6))
        assert cache.last_timestamp("EURUSD", Timeframe.H1) == clock(2026, 3, 2, 5)

    def test_coverage(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 7))
        first, last, bars = cache.coverage("EURUSD", Timeframe.H1)
        assert (first, last, bars) == (clock(2026, 3, 2), clock(2026, 3, 2, 6), 7)

    def test_coverage_empty(self, cache):
        assert cache.coverage("EURUSD", Timeframe.H1) == (None, None, 0)

    def test_symbols_listing(self, cache):
        cache.upsert(series(clock(2026, 3, 2), 1, symbol="EURUSD"))
        cache.upsert(series(clock(2026, 3, 2), 1, Timeframe.D1, symbol="EURUSD"))
        cache.upsert(series(clock(2026, 3, 2), 1, symbol="GBPUSD"))
        assert cache.symbols() == [("EURUSD", "D1"), ("EURUSD", "H1"), ("GBPUSD", "H1")]


class TestTimezoneDiscipline:
    def test_naive_start_rejected(self, cache):
        with pytest.raises(ValueError, match="timezone-aware"):
            cache.read("EURUSD", Timeframe.H1, start=datetime(2026, 3, 2, 0))

    def test_persistence_across_reopen(self, tmp_path):
        path = tmp_path / "ohlcv.sqlite"
        first = OHLCVCache(path)
        first.upsert(series(clock(2026, 3, 2), 4))
        first.close()

        second = OHLCVCache(path)
        try:
            assert second.count("EURUSD", Timeframe.H1) == 4
        finally:
            second.close()
