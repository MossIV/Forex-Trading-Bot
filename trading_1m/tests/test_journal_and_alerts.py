"""Unit tests for SQLite TradeJournal, AlertManager, and health heartbeat."""

from __future__ import annotations

import asyncio
import sqlite3
import time as time_mod

import pytest

from trading_1m.alerts import AlertManager, format_daily_summary
from trading_1m.config import AlertConfig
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


@pytest.mark.asyncio
async def test_alert_manager_nonblocking_severity_filter_and_rate_limit() -> None:
    sent: list[tuple[str, dict, float]] = []

    def _slow_sender(url: str, body: dict, timeout: float) -> None:
        sent.append((url, body, timeout))

    mgr = AlertManager(
        AlertConfig(
            webhook_url="https://example.invalid/webhook",
            min_level="WARNING",
            timeout_seconds=3.0,
            rate_limit_seconds=60.0,
            max_queue_size=2,
        ),
        sender=_slow_sender,
    )
    # INFO filtered out
    assert mgr.emit("entry_fill", "INFO", "ignored info") is False
    # WARNING queued without blocking
    t0 = time_mod.perf_counter()
    assert mgr.emit("kill_switch", "CRITICAL", "daily loss breached") is True
    assert (time_mod.perf_counter() - t0) < 0.05
    # Same category throttled within 60s
    assert mgr.emit("kill_switch", "CRITICAL", "duplicate") is False
    # Different category queued
    assert mgr.emit("unresolved_order", "ERROR", "order timeout") is True

    await mgr.stop(drain_timeout=1.0)
    assert len(sent) == 2
    assert sent[0][2] <= 3.0
    assert sent[0][1]["category"] == "kill_switch"
    assert sent[1][1]["category"] == "unresolved_order"


@pytest.mark.asyncio
async def test_alert_manager_bounded_queue_drops_without_blocking_and_enforces_timeout() -> None:
    def _blocking_sender(_url: str, _body: dict, timeout: float) -> None:
        assert timeout <= 3.0
        time_mod.sleep(0.2)

    mgr = AlertManager(
        AlertConfig(
            webhook_url="https://example.invalid/hook",
            min_level="INFO",
            timeout_seconds=0.1,
            rate_limit_seconds=0.0,
            max_queue_size=2,
        ),
        sender=_blocking_sender,
    )
    # Emit without starting worker -> 3rd item drops cleanly when queue full
    assert mgr.emit("a", "INFO", "1") is True
    assert mgr.emit("b", "INFO", "2") is True
    assert mgr.emit("c", "INFO", "3") is False
    assert mgr.dropped_count == 1
    await mgr.stop(drain_timeout=0.5)

    msg = format_daily_summary(
        make_et_dt(2026, 5, 11, 15, 35).date(),
        realized_pnl_usd=125.5,
        open_positions_count=0,
        kill_switch_active=False,
    )
    assert "2026-05-11" in msg and "$125.50" in msg


def test_write_health_heartbeat_atomic_and_non_raising(tmp_path) -> None:
    import json
    from trading_1m.main import write_health_heartbeat

    hp = tmp_path / "state" / "health.json"
    ok = write_health_heartbeat(hp, {"pid": 123, "daily_pnl_usd": 45.0, "kill_switch_active": False})
    assert ok is True
    data = json.loads(hp.read_text(encoding="utf-8"))
    assert data["pid"] == 123
    assert data["daily_pnl_usd"] == 45.0
    assert write_health_heartbeat(None, {"pid": 1}) is False


@pytest.mark.asyncio
async def test_watchdog_tick_updates_health_json_and_emits_daily_summary_and_kill_switch_alerts(
    bot_config, tmp_path
) -> None:
    import json
    from datetime import date
    from trading_1m.main import TradingBot
    from trading_1m.risk_manager import RiskManager

    hp = tmp_path / "health.json"
    bot_config.health_file_path = str(hp)
    sent: list[dict] = []

    alerts = AlertManager(
        AlertConfig(webhook_url="https://example.invalid/hook", rate_limit_seconds=0.0),
        sender=lambda _u, body, _t: sent.append(body),
    )
    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    rm.trigger_kill_switch("test limit")
    rm.mark_persistence_degraded("disk warn")

    bot = TradingBot(
        bot_config,
        dry_run=True,
        risk_manager=rm,
        alerts=alerts,
        clock=lambda: make_et_dt(2026, 5, 11, 15, 35),
    )
    await bot.watchdog_tick()
    await alerts.stop(drain_timeout=1.0)

    payload = json.loads(hp.read_text(encoding="utf-8"))
    assert payload["kill_switch_active"] is True
    assert payload["persistence_degraded"] is True
    assert payload["open_positions_count"] == 0
    categories = {item["category"] for item in sent}
    assert {"kill_switch", "persistence_degraded", "daily_summary"} <= categories


@pytest.mark.asyncio
async def test_trading_bot_entry_exit_wires_journal_and_alerts_without_blocking_on_failure(
    bot_config, tmp_path
) -> None:
    from datetime import date
    from types import SimpleNamespace
    from alpaca.trading.enums import OrderSide
    from trading_1m.main import TradingBot
    from trading_1m.models import ExecutionResult, OptionContractCandidate, OptionQuote, OptionSideType
    from trading_1m.risk_manager import RiskManager
    from trading_1m.tests.conftest import make_bar

    db_path = tmp_path / "trades.db"
    journal = TradeJournal(db_path)
    sent: list[dict] = []
    alerts = AlertManager(
        AlertConfig(webhook_url="https://example.invalid/hook", rate_limit_seconds=0.0),
        sender=lambda _u, body, _t: sent.append(body),
    )

    bot_config.indicators.rvol_window = 2
    bot_config.indicators.rvol_min_periods = 2
    bot_config.strategy.min_bars_since_open = 2
    bot_config.strategy.rvol_threshold = 1.2
    bot_config.strategy.option_take_profit_pct = 0.20

    sym = "SPY260511C00500000"
    cand = OptionContractCandidate(
        symbol=sym,
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        strike_price=500.0,
        expiration_date=date(2026, 5, 11),
        open_interest=2000,
        dte=0,
    )
    entry_q = OptionQuote(
        symbol=sym,
        bid_price=1.98,
        ask_price=2.02,
        bid_size=10,
        ask_size=10,
        timestamp=make_et_dt(2026, 5, 11, 9, 32),
        delta=0.50,
        implied_volatility=0.18,
    )
    tp_q = OptionQuote(
        symbol=sym,
        bid_price=2.48,
        ask_price=2.52,
        bid_size=10,
        ask_size=10,
        timestamp=make_et_dt(2026, 5, 11, 9, 33),
    )

    class _Exec:
        has_broker_mutation = False

        def cache_covers_spot(self, _d, _s):
            return True

        async def get_session_calendar(self, _d):
            return None

        async def select_contract(self, *_a, **_kw):
            return cand, entry_q

        async def get_latest_quotes(self, _syms):
            return {sym: tp_q}

        async def execute_limit_order(self, *, symbol, qty, side, **_kw):
            px = 2.01 if side == OrderSide.BUY else 2.50
            return ExecutionResult(
                success=True,
                symbol=symbol,
                side=side.value,
                requested_qty=qty,
                filled_qty=qty,
                avg_fill_price=px,
                order_id=f"ord-{side.value}",
                status="filled",
                attempts=1,
                filled_at=make_et_dt(2026, 5, 11, 9, 32 if side == OrderSide.BUY else 9, 33),
            )

    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    cur_t = [make_et_dt(2026, 5, 11, 9, 30)]
    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=_Exec(),  # type: ignore[arg-type]
        journal=journal,
        alerts=alerts,
        clock=lambda: cur_t[0],
    )
    bot._schedule_checked_date = date(2026, 5, 11)

    for i, c in enumerate([499.8, 499.6]):
        ts = make_et_dt(2026, 5, 11, 9, 30 + i)
        cur_t[0] = ts
        await bot.handle_bar(make_bar(ts, open_=500.0, high=500.1, low=499.5, close=c, volume=1000.0, vwap=500.0))

    # Entry bar
    cur_t[0] = make_et_dt(2026, 5, 11, 9, 32)
    await bot.handle_bar(make_bar(cur_t[0], open_=499.7, high=500.3, low=499.6, close=500.2, volume=2000.0, vwap=500.0))
    assert sym in rm.open_positions

    # Exit bar (+25% TP)
    cur_t[0] = make_et_dt(2026, 5, 11, 9, 33)
    await bot.handle_bar(make_bar(cur_t[0], open_=500.2, high=500.5, low=500.1, close=500.4, volume=1000.0, vwap=500.1))
    assert sym not in rm.open_positions

    await alerts.stop(drain_timeout=1.0)
    journal.close()

    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 1
    row = conn.execute("SELECT symbol, expected_mid, fill_price, exit_price, delta, iv, dte FROM trades").fetchone()
    conn.close()
    assert row is not None
    assert row[0] == sym
    assert row[1] == pytest.approx(2.00)
    assert row[2] == pytest.approx(2.01)
    assert row[3] == pytest.approx(2.50)
    assert row[4] == pytest.approx(0.50)
    assert row[5] == pytest.approx(0.18)
    assert row[6] == 0
    assert [s["category"] for s in sent] == ["entry_fill", "exit_fill"]


@pytest.mark.asyncio
async def test_journal_failure_during_handle_bar_never_blocks_flatten(bot_config, tmp_path) -> None:
    from datetime import date
    from trading_1m.main import TradingBot
    from trading_1m.models import ManagedPosition, OptionSideType
    from trading_1m.risk_manager import RiskManager
    from trading_1m.tests.conftest import make_bar

    journal = TradeJournal(tmp_path / "fail.db")
    assert journal._conn is not None
    journal._conn.close()  # Force SQLite errors

    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    rm.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    bot = TradingBot(
        bot_config,
        dry_run=True,
        risk_manager=rm,
        journal=journal,
        clock=lambda: make_et_dt(2026, 5, 11, 15, 30),
    )
    await bot.handle_bar(make_bar(make_et_dt(2026, 5, 11, 15, 30), close=500.0))
    assert rm.flattened_today is True
    assert rm.open_positions == {}


async def test_alert_delivery_failure_does_not_drop_the_next_queued_alert() -> None:
    attempted = []

    def sender(_url, body, _timeout):
        attempted.append(body["category"])
        if body["category"] == "failed":
            raise OSError("webhook unavailable")

    alerts = AlertManager(AlertConfig(webhook_url="https://example.invalid/webhook"), sender=sender)

    assert alerts.emit("failed", "ERROR", "first alert")
    assert alerts.emit("recovered", "INFO", "second alert")
    await alerts.stop()

    assert attempted == ["failed", "recovered"]
    assert alerts.dropped_count == 0


def test_heartbeat_keeps_last_snapshot_if_atomic_replace_fails(tmp_path, monkeypatch) -> None:
    from trading_1m import bot_runtime

    path = tmp_path / "health.json"
    assert bot_runtime.write_health_heartbeat(path, {"open_positions_count": 1})
    previous = path.read_bytes()

    def fail_replace(_source, _target):
        raise OSError("simulated rename failure")

    with monkeypatch.context() as patch:
        patch.setattr(bot_runtime.os, "replace", fail_replace)
        assert not bot_runtime.write_health_heartbeat(path, {"open_positions_count": 0})

    assert path.read_bytes() == previous
    assert bot_runtime.write_health_heartbeat(path, {"open_positions_count": 0})
    assert path.read_bytes() != previous
