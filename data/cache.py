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

__all__ = ["OHLCVCache", "DEFAULT_CACHE_PATH"]

DEFAULT_CACHE_PATH = "data/cache/ohlcv.sqlite"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ohlcv (
    symbol    TEXT    NOT NULL,
    timeframe TEXT    NOT NULL,
    ts        INTEGER NOT NULL,   -- epoch seconds, UTC
    open      REAL    NOT NULL,
    high      REAL    NOT NULL,
    low       REAL    NOT NULL,
    close     REAL    NOT NULL,
    volume    REAL    NOT NULL,
    PRIMARY KEY (symbol, timeframe, ts)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_ohlcv_symbol_tf_ts ON ohlcv (symbol, timeframe, ts);
"""

_UPSERT = """
INSERT INTO ohlcv (symbol, timeframe, ts, open, high, low, close, volume)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (symbol, timeframe, ts) DO UPDATE SET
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
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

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

    def upsert(self, candles: list[Candle]) -> int:
        """Insert or update ``candles``. Returns the number of rows written.

        Idempotent: re-writing an overlapping window overwrites rather than
        duplicating, which is what keeps incremental updates safe to retry.
        """
        if not candles:
            return 0
        rows = [
            (
                c.symbol,
                c.timeframe.value,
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
    ) -> list[Candle]:
        """Read cached bars, oldest first, optionally within [start, end]."""
        clauses = ["symbol = ?", "timeframe = ?"]
        params: list[object] = [symbol.upper(), timeframe.value]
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

    def last_timestamp(self, symbol: str, timeframe: Timeframe) -> datetime | None:
        """Newest cached bar time — the anchor for an incremental fetch."""
        row = self._conn.execute(
            "SELECT MAX(ts) FROM ohlcv WHERE symbol = ? AND timeframe = ?",
            (symbol.upper(), timeframe.value),
        ).fetchone()
        return _from_epoch(row[0]) if row and row[0] is not None else None

    def count(self, symbol: str, timeframe: Timeframe) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM ohlcv WHERE symbol = ? AND timeframe = ?",
            (symbol.upper(), timeframe.value),
        ).fetchone()
        return int(row[0])

    def coverage(self, symbol: str, timeframe: Timeframe) -> tuple[datetime | None, datetime | None, int]:
        """Return ``(first, last, bars)`` for a series."""
        row = self._conn.execute(
            "SELECT MIN(ts), MAX(ts), COUNT(*) FROM ohlcv WHERE symbol = ? AND timeframe = ?",
            (symbol.upper(), timeframe.value),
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
