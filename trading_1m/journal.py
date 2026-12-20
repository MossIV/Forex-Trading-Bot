"""SQLite WAL trade and signal journal with non-raising write isolation."""

from __future__ import annotations

from datetime import datetime
import json
import logging
from pathlib import Path
import sqlite3
import threading
from typing import Any

from .models import to_et

logger = logging.getLogger(__name__)

_SIGNALS_DDL = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_et TEXT NOT NULL,
    session_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    reason TEXT NOT NULL,
    rvol REAL,
    vwap REAL,
    vwap_dist_sigma REAL,
    bar_close REAL,
    metadata_json TEXT
);
"""

_TRADES_DDL = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    underlying TEXT NOT NULL,
    contract_type TEXT NOT NULL,
    qty INTEGER NOT NULL,
    entry_time_et TEXT NOT NULL,
    exit_time_et TEXT NOT NULL,
    expected_mid REAL,
    fill_price REAL,
    exit_price REAL,
    slippage_usd REAL,
    slippage_bps REAL,
    realized_pnl_usd REAL,
    mfe_pct REAL,
    mae_pct REAL,
    exit_reason TEXT NOT NULL,
    delta REAL,
    iv REAL,
    dte INTEGER,
    rvol REAL,
    vwap_dist_sigma REAL
);
"""


def compute_slippage(
    expected_mid: float | None,
    fill_price: float | None,
    qty: int,
    side: str = "buy",
) -> tuple[float | None, float | None]:
    """Compute signed execution slippage (positive = paid worse than expected mid)."""
    if expected_mid is None or fill_price is None or expected_mid <= 0.0 or qty <= 0:
        return None, None
    sign = 1.0 if side.lower() == "buy" else -1.0
    diff = (fill_price - expected_mid) * sign
    slippage_usd = diff * qty * 100.0
    slippage_bps = (diff / expected_mid) * 10_000.0
    return slippage_usd, slippage_bps


class TradeJournal:
    """Thread-safe SQLite WAL journal for signals and closed trades."""

    def __init__(self, db_path: str | Path | None) -> None:
        self._db_path: Path | None = Path(db_path) if db_path else None
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        if self._db_path is not None:
            self._init_db()

    def _init_db(self) -> None:
        assert self._db_path is not None
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self._db_path),
                timeout=5.0,
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(_SIGNALS_DDL)
            conn.execute(_TRADES_DDL)
            conn.commit()
            self._conn = conn
        except Exception as exc:
            logger.error("Failed to initialize TradeJournal at %s: %s", self._db_path, exc)
            self._conn = None

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception as exc:
                    logger.error("Failed to close TradeJournal: %s", exc)
                finally:
                    self._conn = None

    def record_signal(
        self,
        *,
        ts_et: datetime,
        symbol: str,
        signal_type: str,
        reason: str,
        rvol: float | None = None,
        vwap: float | None = None,
        vwap_dist_sigma: float | None = None,
        bar_close: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Persist a signal record; logs error and returns False on failure without raising."""
        if self._conn is None:
            return False
        try:
            norm_ts = to_et(ts_et)
            meta_json = json.dumps(metadata or {}, default=str)
            with self._lock:
                if self._conn is None:
                    return False
                self._conn.execute(
                    """
                    INSERT INTO signals (
                        ts_et, session_date, symbol, signal_type, reason,
                        rvol, vwap, vwap_dist_sigma, bar_close, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm_ts.isoformat(),
                        norm_ts.date().isoformat(),
                        symbol,
                        signal_type,
                        reason,
                        rvol,
                        vwap,
                        vwap_dist_sigma,
                        bar_close,
                        meta_json,
                    ),
                )
                self._conn.commit()
            return True
        except Exception as exc:
            logger.error("TradeJournal.record_signal failed: %s", exc)
            return False

    def record_trade(
        self,
        *,
        symbol: str,
        underlying: str,
        contract_type: str,
        qty: int,
        entry_time_et: datetime,
        exit_time_et: datetime,
        expected_mid: float | None,
        fill_price: float | None,
        exit_price: float | None,
        realized_pnl_usd: float | None,
        exit_reason: str,
        mfe_pct: float | None = None,
        mae_pct: float | None = None,
        delta: float | None = None,
        iv: float | None = None,
        dte: int | None = None,
        rvol: float | None = None,
        vwap_dist_sigma: float | None = None,
        slippage_usd: float | None = None,
        slippage_bps: float | None = None,
    ) -> bool:
        """Persist a closed trade telemetry row; never raises into caller."""
        if self._conn is None:
            return False
        try:
            norm_entry = to_et(entry_time_et)
            norm_exit = to_et(exit_time_et)
            if slippage_usd is None and slippage_bps is None:
                slippage_usd, slippage_bps = compute_slippage(expected_mid, fill_price, qty, side="buy")
            with self._lock:
                if self._conn is None:
                    return False
                self._conn.execute(
                    """
                    INSERT INTO trades (
                        session_date, symbol, underlying, contract_type, qty,
                        entry_time_et, exit_time_et, expected_mid, fill_price, exit_price,
                        slippage_usd, slippage_bps, realized_pnl_usd, mfe_pct, mae_pct,
                        exit_reason, delta, iv, dte, rvol, vwap_dist_sigma
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        norm_exit.date().isoformat(),
                        symbol,
                        underlying,
                        contract_type,
                        qty,
                        norm_entry.isoformat(),
                        norm_exit.isoformat(),
                        expected_mid,
                        fill_price,
                        exit_price,
                        slippage_usd,
                        slippage_bps,
                        realized_pnl_usd,
                        mfe_pct,
                        mae_pct,
                        exit_reason,
                        delta,
                        iv,
                        dte,
                        rvol,
                        vwap_dist_sigma,
                    ),
                )
                self._conn.commit()
            return True
        except Exception as exc:
            logger.error("TradeJournal.record_trade failed: %s", exc)
            return False
