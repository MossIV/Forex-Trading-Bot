"""Cache provenance — the contamination that a (symbol, timeframe, ts) key allows.

The bug this guards: a Yahoo D1 bar sits at 00:00/23:00 UTC and the broker's D1 bar sits
at 21:00/22:00 UTC. **They are different timestamps**, so both fit under the old key,
and ``read()`` returned them interleaved — one series containing two different bar grids.
Measured on the real cache: EURUSD D1 read back 7,326 bars when only 6,061 had just been
written, and 1,265 of them were off the broker's grid.

Nothing errored. The series simply had two grids in it.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Candle, Timeframe
from data.cache import DEFAULT_SOURCE, LEGACY_SOURCE, OHLCVCache


def candle(day: int, hour: int, price: float, symbol="EURUSD", timeframe=Timeframe.D1) -> Candle:
    return Candle(
        symbol=symbol, timeframe=timeframe,
        open=price, high=price + 0.001, low=price - 0.001, close=price,
        volume=100.0,
        timestamp=datetime(2026, 6, day, hour, tzinfo=timezone.utc),
    )


def grid_bars(start_day: int, count: int, hour: int, price: float = 1.1, **kw) -> list[Candle]:
    return [candle(start_day + i, hour, price + i * 0.001, **kw) for i in range(count)]


class TestSourceIsolation:
    def test_the_default_source_is_the_broker(self):
        # The canonical grid is the broker's (D-034), so reads default to it.
        assert DEFAULT_SOURCE == "broker"

    def test_a_foreign_source_is_invisible_to_a_default_read(self, tmp_path):
        with OHLCVCache(tmp_path / "c.sqlite") as cache:
            cache.upsert(grid_bars(1, 5, hour=21), source="broker")
            cache.upsert(grid_bars(1, 5, hour=23), source="yahoo")

            broker_bars = cache.read("EURUSD", Timeframe.D1)
            assert len(broker_bars) == 5
            assert {b.timestamp.hour for b in broker_bars} == {21}

    def test_both_sources_are_still_stored_and_readable_explicitly(self, tmp_path):
        with OHLCVCache(tmp_path / "c.sqlite") as cache:
            cache.upsert(grid_bars(1, 5, hour=21), source="broker")
            cache.upsert(grid_bars(1, 5, hour=23), source="yahoo")
            assert cache.sources("EURUSD", Timeframe.D1) == ["broker", "yahoo"]
            assert len(cache.read("EURUSD", Timeframe.D1, source="yahoo")) == 5

    def test_the_same_timestamp_can_hold_two_sources(self, tmp_path):
        # The schema keys on (symbol, timeframe, source, ts), so an identical timestamp
        # from two providers does not overwrite — it is a different fact.
        with OHLCVCache(tmp_path / "c.sqlite") as cache:
            cache.upsert([candle(1, 21, 1.1000)], source="broker")
            cache.upsert([candle(1, 21, 1.2000)], source="yahoo")
            assert cache.read("EURUSD", Timeframe.D1)[0].close == pytest.approx(1.1000)
            assert cache.read("EURUSD", Timeframe.D1, source="yahoo")[0].close == pytest.approx(1.2000)

    def test_counts_and_coverage_are_per_source(self, tmp_path):
        with OHLCVCache(tmp_path / "c.sqlite") as cache:
            cache.upsert(grid_bars(1, 5, hour=21), source="broker")
            cache.upsert(grid_bars(1, 9, hour=23), source="yahoo")
            assert cache.count("EURUSD", Timeframe.D1) == 5
            assert cache.count("EURUSD", Timeframe.D1, source="yahoo") == 9
            assert cache.coverage("EURUSD", Timeframe.D1)[2] == 5

    def test_last_timestamp_is_per_source(self, tmp_path):
        with OHLCVCache(tmp_path / "c.sqlite") as cache:
            cache.upsert(grid_bars(1, 3, hour=21), source="broker")
            cache.upsert(grid_bars(1, 7, hour=23), source="yahoo")
            assert cache.last_timestamp("EURUSD", Timeframe.D1).day == 3
            assert cache.last_timestamp("EURUSD", Timeframe.D1, source="yahoo").day == 7

    def test_purge_removes_one_source_only(self, tmp_path):
        with OHLCVCache(tmp_path / "c.sqlite") as cache:
            cache.upsert(grid_bars(1, 5, hour=21), source="broker")
            cache.upsert(grid_bars(1, 5, hour=23), source="yahoo")
            assert cache.purge("EURUSD", Timeframe.D1, "yahoo") == 5
            assert cache.sources("EURUSD", Timeframe.D1) == ["broker"]
            assert cache.count("EURUSD", Timeframe.D1) == 5

    def test_upsert_remains_idempotent_within_a_source(self, tmp_path):
        with OHLCVCache(tmp_path / "c.sqlite") as cache:
            cache.upsert(grid_bars(1, 5, hour=21), source="broker")
            cache.upsert(grid_bars(1, 5, hour=21), source="broker")
            assert cache.count("EURUSD", Timeframe.D1) == 5


class TestLegacyMigration:
    """A pre-``source`` database must not silently feed contaminated rows to a backtest."""

    OLD_SCHEMA = """
    CREATE TABLE ohlcv (
        symbol TEXT NOT NULL, timeframe TEXT NOT NULL, ts INTEGER NOT NULL,
        open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
        close REAL NOT NULL, volume REAL NOT NULL,
        PRIMARY KEY (symbol, timeframe, ts)
    ) WITHOUT ROWID;
    CREATE INDEX idx_ohlcv_symbol_tf_ts ON ohlcv (symbol, timeframe, ts);
    """

    @pytest.fixture
    def legacy_db(self, tmp_path):
        path = tmp_path / "legacy.sqlite"
        # Two rows at DIFFERENT timestamps — exactly the realistic contamination: a
        # Yahoo-style 23:00 bar and a broker-style 21:00 bar, both for the same series.
        base = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp())
        conn = sqlite3.connect(str(path))
        conn.executescript(self.OLD_SCHEMA)
        conn.executemany(
            "INSERT INTO ohlcv VALUES (?,?,?,?,?,?,?,?)",
            [
                ("EURUSD", "D1", base, 1.1, 1.2, 1.0, 1.15, 10.0),
                ("EURUSD", "D1", base + 7200, 1.1, 1.2, 1.0, 1.15, 10.0),
            ],
        )
        conn.commit()
        conn.close()
        return path

    def test_legacy_rows_are_preserved_but_quarantined(self, legacy_db):
        with OHLCVCache(legacy_db) as cache:
            assert cache.sources("EURUSD", Timeframe.D1) == [LEGACY_SOURCE]
            assert cache.count("EURUSD", Timeframe.D1, source=LEGACY_SOURCE) == 2

    def test_legacy_rows_are_invisible_to_a_default_read(self, legacy_db):
        # The point of the migration: contaminated rows cannot reach a backtest.
        with OHLCVCache(legacy_db) as cache:
            assert cache.read("EURUSD", Timeframe.D1) == []

    def test_a_fresh_broker_write_lands_beside_the_legacy_rows(self, legacy_db):
        with OHLCVCache(legacy_db) as cache:
            cache.upsert(grid_bars(1, 3, hour=21), source="broker")
            assert cache.count("EURUSD", Timeframe.D1) == 3
            assert cache.count("EURUSD", Timeframe.D1, source=LEGACY_SOURCE) == 2
            assert set(cache.sources("EURUSD", Timeframe.D1)) == {"broker", LEGACY_SOURCE}

    def test_reopening_a_migrated_db_does_not_re_migrate(self, legacy_db):
        with OHLCVCache(legacy_db) as cache:
            cache.upsert(grid_bars(1, 3, hour=21), source="broker")
        with OHLCVCache(legacy_db) as cache:
            assert cache.count("EURUSD", Timeframe.D1) == 3
            assert cache.count("EURUSD", Timeframe.D1, source=LEGACY_SOURCE) == 2

    def test_a_fresh_database_needs_no_migration(self, tmp_path):
        with OHLCVCache(tmp_path / "new.sqlite") as cache:
            cache.upsert(grid_bars(1, 2, hour=21), source="broker")
            assert cache.sources("EURUSD", Timeframe.D1) == ["broker"]
