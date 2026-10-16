"""Incremental historical OHLCV cache.

Spec references:
  - R-9.1   local cache (SQLite) updated incrementally, serving live and backtest
  - R-9.2   integrity checks operate on what this returns
  - R-13.4  timestamps are UTC

Design notes:
  * Timestamps are stored as epoch seconds (UTC) so ordering and range queries are
    unambiguous and immune to ISO-format drift.
  * Writes are upserts keyed on (symbol, timeframe, ts), so re-fetching an
    overlapping window is idempotent — that is what makes the cache *incremental*
    rather than merely a dump.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from core.contracts import Candle, Timeframe

__all__ = ["OHLCVCache", "DEFAULT_CACHE_PATH", "DEFAULT_SOURCE", "LEGACY_SOURCE"]

DEFAULT_CACHE_PATH = "data/cache/ohlcv.sqlite"

#: The canonical source. Reads default to this, so a foreign-provider series can sit in
#: the same store without ever being silently mixed into a broker-backed backtest.
DEFAULT_SOURCE = "broker"

#: Rows from a pre-``source`` cache. Their provenance is unknown, and a Yahoo bar at
#: 00:00 UTC and a broker bar at 21:00 UTC are DIFFERENT timestamps — so they coexist
#: under a (symbol, timeframe, ts) key and read() merged them into one series with two
#: different bar grids in it. That contamination is what this column exists to prevent.
LEGACY_SOURCE = "legacy-unattributed"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ohlcv (
    symbol    TEXT    NOT NULL,
    timeframe TEXT    NOT NULL,
    source    TEXT    NOT NULL,   -- 'broker', 'yahoo', ...
    ts        INTEGER NOT NULL,   -- epoch seconds, UTC
    open      REAL    NOT NULL,
    high      REAL    NOT NULL,
    low       REAL    NOT NULL,
    close     REAL    NOT NULL,
    volume    REAL    NOT NULL,
    PRIMARY KEY (symbol, timeframe, source, ts)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_ohlcv_lookup ON ohlcv (symbol, timeframe, source, ts);
"""

#: Rebuild a pre-source cache, attributing every existing row to LEGACY_SOURCE. The rows
#: are preserved but never returned by a default read, so contaminated data cannot
#: silently reach a backtest.
_MIGRATE_V1 = f"""
DROP INDEX IF EXISTS idx_ohlcv_symbol_tf_ts;
ALTER TABLE ohlcv RENAME TO ohlcv_legacy;
CREATE TABLE ohlcv (
    symbol    TEXT    NOT NULL,
    timeframe TEXT    NOT NULL,
    source    TEXT    NOT NULL,
    ts        INTEGER NOT NULL,
    open      REAL    NOT NULL,
    high      REAL    NOT NULL,
    low       REAL    NOT NULL,
    close     REAL    NOT NULL,
    volume    REAL    NOT NULL,
    PRIMARY KEY (symbol, timeframe, source, ts)
) WITHOUT ROWID;
INSERT INTO ohlcv (symbol, timeframe, source, ts, open, high, low, close, volume)
    SELECT symbol, timeframe, '{LEGACY_SOURCE}', ts, open, high, low, close, volume
    FROM ohlcv_legacy;
DROP TABLE ohlcv_legacy;
CREATE INDEX IF NOT EXISTS idx_ohlcv_lookup ON ohlcv (symbol, timeframe, source, ts);
"""

_UPSERT = """
INSERT INTO ohlcv (symbol, timeframe, source, ts, open, high, low, close, volume)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, timeframe, source, ts) DO UPDATE SET
    open   = excluded.open,
    high   = excluded.high,
    low    = excluded.low,
    close  = excluded.close,
    volume = excluded.volume
"""


def _to_epoch(moment: datetime) -> int:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(
            f"{moment!r} must be timezone-aware; timestamps must be UTC (R-13.4)"
        )
    return int(moment.astimezone(timezone.utc).timestamp())


def _from_epoch(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


class OHLCVCache:
    """SQLite-backed OHLCV store. Safe to open, close and reopen freely."""

    def __init__(self, path: str | Path = DEFAULT_CACHE_PATH) -> None:
        self.path = Path(path)
        if self.path.parent != Path(""):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path))
        # Migration must run BEFORE the schema script: _SCHEMA's CREATE INDEX references
        # `source`, which fails outright against a pre-source table.
        self._migrate_if_needed()
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def _migrate_if_needed(self) -> None:
        """Bring a pre-``source`` cache up to the current schema.

        Detected by the absence of the column rather than a version table: the schema is
        small and the presence of the column is unambiguous. On a brand-new database
        ``table_info`` returns nothing, so this is a no-op.
        """
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(ohlcv)")}
        if not columns:
            return                      # fresh database; _SCHEMA will build it
        if "source" not in columns:
            self._conn.executescript(_MIGRATE_V1)

    # ------------------------------------------------------------------ #
    # Context manager / lifecycle
    # ------------------------------------------------------------------ #

    def __enter__(self) -> "OHLCVCache":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ #
    # Writes
    # ------------------------------------------------------------------ #

    def upsert(self, candles: list[Candle], source: str = DEFAULT_SOURCE) -> int:
        """Insert or update ``candles``. Returns the number of rows written.

        Idempotent: re-writing an overlapping window overwrites rather than
        duplicating, which is what keeps incremental updates safe to retry.

        ``source`` is required knowledge, not decoration — a series with no provenance
        cannot be checked for grid consistency.
        """
        if not candles:
            return 0
        rows = [
            (
                c.symbol,
                c.timeframe.value,
                source,
                _to_epoch(c.timestamp),
                float(c.open),
                float(c.high),
                float(c.low),
                float(c.close),
                float(c.volume),
            )
            for c in candles
        ]
        with self._conn:
            self._conn.executemany(_UPSERT, rows)
        return len(rows)

    def sources(self, symbol: str, timeframe: Timeframe) -> list[str]:
        """Every source present for a series — for diagnosing contamination."""
        return [
            row[0]
            for row in self._conn.execute(
                "SELECT DISTINCT source FROM ohlcv WHERE symbol = ? AND timeframe = ? "
                "ORDER BY source",
                (symbol.upper(), timeframe.value),
            )
        ]

    def purge(self, symbol: str, timeframe: Timeframe, source: str) -> int:
        """Delete one source's rows for a series. Returns rows deleted."""
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM ohlcv WHERE symbol = ? AND timeframe = ? AND source = ?",
                (symbol.upper(), timeframe.value, source),
            )
        return cursor.rowcount

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #

    def read(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
        source: str = DEFAULT_SOURCE,
    ) -> list[Candle]:
        """Read cached bars, oldest first, optionally within [start, end].

        Filtered by ``source`` by default. Reading a series across mixed sources is how
        two different bar grids end up interleaved in one backtest, and the result looks
        like ordinary data rather than a fault.
        """
        clauses = ["symbol = ?", "timeframe = ?", "source = ?"]
        params: list[object] = [symbol.upper(), timeframe.value, source]
        if start is not None:
            clauses.append("ts >= ?")
            params.append(_to_epoch(start))
        if end is not None:
            clauses.append("ts <= ?")
            params.append(_to_epoch(end))

        sql = (
            "SELECT ts, open, high, low, close, volume FROM ohlcv "
            f"WHERE {' AND '.join(clauses)} ORDER BY ts"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)

        return [
            Candle(
                symbol=symbol.upper(),
                timeframe=timeframe,
                open=row[1],
                high=row[2],
                low=row[3],
                close=row[4],
                volume=row[5],
                timestamp=_from_epoch(row[0]),
            )
            for row in self._conn.execute(sql, params)
        ]

    def last_timestamp(
        self, symbol: str, timeframe: Timeframe, source: str = DEFAULT_SOURCE
    ) -> datetime | None:
        """Newest cached bar time for a source — the anchor for an incremental fetch."""
        row = self._conn.execute(
            "SELECT MAX(ts) FROM ohlcv WHERE symbol = ? AND timeframe = ? AND source = ?",
            (symbol.upper(), timeframe.value, source),
        ).fetchone()
        return _from_epoch(row[0]) if row and row[0] is not None else None

    def count(self, symbol: str, timeframe: Timeframe, source: str = DEFAULT_SOURCE) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM ohlcv WHERE symbol = ? AND timeframe = ? AND source = ?",
            (symbol.upper(), timeframe.value, source),
        ).fetchone()
        return int(row[0])

    def coverage(
        self, symbol: str, timeframe: Timeframe, source: str = DEFAULT_SOURCE
    ) -> tuple[datetime | None, datetime | None, int]:
        """Return ``(first, last, bars)`` for a series."""
        row = self._conn.execute(
            "SELECT MIN(ts), MAX(ts), COUNT(*) FROM ohlcv "
            "WHERE symbol = ? AND timeframe = ? AND source = ?",
            (symbol.upper(), timeframe.value, source),
        ).fetchone()
        if not row or row[2] == 0:
            return None, None, 0
        return _from_epoch(row[0]), _from_epoch(row[1]), int(row[2])

    def symbols(self) -> list[tuple[str, str]]:
        """Distinct ``(symbol, timeframe)`` pairs held in the cache."""
        return [
            (r[0], r[1])
            for r in self._conn.execute(
                "SELECT DISTINCT symbol, timeframe FROM ohlcv ORDER BY symbol, timeframe"
            )
        ]
