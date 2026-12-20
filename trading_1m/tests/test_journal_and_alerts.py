"""Unit tests for SQLite TradeJournal, AlertManager, and health heartbeat."""

from __future__ import annotations

import sqlite3

import pytest

from trading_1m.journal import TradeJournal, compute_slippage
from trading_1m.tests.conftest import make_et_dt


def test_trade_journal_wal_mode_schemas_and_writes(tmp_path) -> None:
    db_path = tmp_path / "trades.db"
    journal = TradeJournal(db_path)

    ts = make_et_dt(2026, 5, 11, 10, 5)
    assert journal.record_signal(
        ts_et=ts,
        symbol="SPY",
        signal_type="BUY_CALL",
        reason="VWAP reclaim",
        rvol=2.1,
        vwap=500.2,
        vwap_dist_sigma=0.8,
        bar_close=500.6,
        metadata={"ema_5m_trend": 1},
    ) is True

    assert journal.record_trade(
        symbol="SPY260511C00500000",
        underlying="SPY",
        contract_type="CALL",
        qty=2,
        entry_time_et=ts,
        exit_time_et=make_et_dt(2026, 5, 11, 10, 20),
        expected_mid=2.00,
        fill_price=2.02,
        exit_price=2.50,
        realized_pnl_usd=96.0,
        exit_reason="take_profit",
        mfe_pct=0.26,
        mae_pct=-0.03,
        delta=0.51,
        iv=0.19,
        dte=0,
        rvol=2.1,
        vwap_dist_sigma=0.8,
    ) is True
    journal.close()

    conn = sqlite3.connect(str(db_path))
    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(mode).lower() == "wal"

    sig_rows = conn.execute("SELECT symbol, signal_type, rvol, vwap_dist_sigma FROM signals").fetchall()
    assert len(sig_rows) == 1
    assert sig_rows[0] == ("SPY", "BUY_CALL", 2.1, 0.8)

    trade_rows = conn.execute(
        "SELECT symbol, qty, expected_mid, fill_price, slippage_usd, slippage_bps, exit_reason, delta, iv, dte FROM trades"
    ).fetchall()
    assert len(trade_rows) == 1
    assert trade_rows[0][0] == "SPY260511C00500000"
    assert trade_rows[0][1] == 2
    assert trade_rows[0][4] == pytest.approx(4.0)
    assert trade_rows[0][5] == pytest.approx(100.0)
    assert trade_rows[0][6] == "take_profit"
    assert trade_rows[0][7] == pytest.approx(0.51)
    assert trade_rows[0][8] == pytest.approx(0.19)
    assert trade_rows[0][9] == 0
    conn.close()


def test_trade_journal_write_failures_never_raise(tmp_path) -> None:
    db_path = tmp_path / "broken.db"
    journal = TradeJournal(db_path)
    # Close connection then corrupt internal handle to simulate DB write failure
    assert journal._conn is not None
    journal._conn.close()

    assert journal.record_signal(
        ts_et=make_et_dt(2026, 5, 11, 10, 5),
        symbol="SPY",
        signal_type="HOLD",
        reason="broken",
    ) is False
    assert journal.record_trade(
        symbol="SPY260511C00500000",
        underlying="SPY",
        contract_type="CALL",
        qty=1,
        entry_time_et=make_et_dt(2026, 5, 11, 10, 5),
        exit_time_et=make_et_dt(2026, 5, 11, 10, 10),
        expected_mid=2.0,
        fill_price=2.0,
        exit_price=2.1,
        realized_pnl_usd=10.0,
        exit_reason="take_profit",
    ) is False

    slip_usd, slip_bps = compute_slippage(2.00, 1.98, 2, side="sell")
    assert slip_usd == pytest.approx(4.0)
    assert slip_bps == pytest.approx(100.0)
