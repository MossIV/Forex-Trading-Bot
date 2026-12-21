"""Unit tests for RiskManager daily loss, sizing, cooldown, kill-switch, and 15:30 ET flatten."""

from __future__ import annotations

from datetime import date

import pytest

from trading_1m.config import BrokerConfig, RiskConfig, SessionConfig
from trading_1m.models import ExecutionResult, ManagedPosition, OptionSideType
from trading_1m.risk_manager import RiskManager, build_state_context

from conftest import make_et_dt, utc_dt


class _FakeFlattenableExecutor:
    def __init__(self, *, succeed: bool = True) -> None:
        self.succeed = succeed
        self.calls = 0

    async def flatten_all_positions(self) -> tuple[bool, list[ExecutionResult]]:
        self.calls += 1
        if self.succeed:
            return True, [
                ExecutionResult(
                    success=True,
                    symbol="SPY260511C00500000",
                    side="sell",
                    requested_qty=2,
                    filled_qty=2,
                    avg_fill_price=1.80,
                    order_id="flat-1",
                    status="filled",
                    attempts=1,
                )
            ]
        return False, []


def test_1530_et_flatten_trigger_across_est_and_edt_dst() -> None:
    rm = RiskManager(RiskConfig(), SessionConfig())

    # EDT (UTC-4): 15:30 ET == 19:30 UTC
    assert rm.should_flatten(utc_dt(2026, 7, 15, 19, 29, 59)) is False
    assert rm.should_flatten(utc_dt(2026, 7, 15, 19, 30, 0)) is True

    # EST (UTC-5): 15:30 ET == 20:30 UTC
    assert rm.should_flatten(utc_dt(2026, 1, 15, 20, 29, 59)) is False
    assert rm.should_flatten(utc_dt(2026, 1, 15, 20, 30, 0)) is True


@pytest.mark.asyncio
async def test_enforce_flatten_idempotent_and_retries_on_failure() -> None:
    rm = RiskManager(RiskConfig(), SessionConfig())
    rm.reset_session(date(2026, 5, 11))
    rm.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=2,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
            current_price=1.80,
        )
    )

    failing_exec = _FakeFlattenableExecutor(succeed=False)
    assert await rm.enforce_flatten_if_due(make_et_dt(2026, 5, 11, 15, 30), failing_exec) is False
    assert rm.flattened_today is False
    assert len(rm.open_positions) == 1

    passing_exec = _FakeFlattenableExecutor(succeed=True)
    assert await rm.enforce_flatten_if_due(make_et_dt(2026, 5, 11, 15, 30, 5), passing_exec) is True
    assert rm.flattened_today is True
    assert len(rm.open_positions) == 0
    assert rm.realized_pnl_usd == pytest.approx(-40.0)  # (1.80 - 2.00) * 2 * 100

    # Subsequent calls on same day are idempotent no-ops
    assert await rm.enforce_flatten_if_due(make_et_dt(2026, 5, 11, 15, 31), passing_exec) is True
    assert passing_exec.calls == 1


def test_position_sizing_cutoff_cooldown_and_daily_loss_kill_switch() -> None:
    rm = RiskManager(
        RiskConfig(
            max_daily_loss_usd=300.0,
            max_position_size_usd=1000.0,
            max_concurrent_positions=1,
            cooldown_after_stopout_seconds=300,
            max_consecutive_api_errors=3,
        ),
        SessionConfig(),
    )

    t_ok = make_et_dt(2026, 5, 11, 10, 15)
    # $2.40 option -> $240/contract -> floor(1000 / 240) = 4 contracts
    allowed, qty, _ = rm.check_entry_allowed(t_ok, 2.40)
    assert allowed is True
    assert qty == 4

    # Option too expensive for max_position_size_usd
    allowed_exp, qty_exp, reason_exp = rm.check_entry_allowed(t_ok, 12.00)
    assert allowed_exp is False
    assert qty_exp == 0
    assert "exceeds" in reason_exp

    # Entry cutoff at 15:15 ET
    allowed_late, _, _ = rm.check_entry_allowed(make_et_dt(2026, 5, 11, 15, 15), 2.00)
    assert allowed_late is False

    # Stop-out cooldown + daily loss limit
    pos = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=2,
        entry_price=2.50,
        entry_time=t_ok,
    )
    rm.record_position_opened(pos)
    # Blocked by max concurrent positions
    allowed_conc, _, _ = rm.check_entry_allowed(make_et_dt(2026, 5, 11, 10, 16), 2.00)
    assert allowed_conc is False

    # Close at $1.50 -> -$200 realized + stop-out cooldown (300s)
    pnl1 = rm.record_position_closed(
        pos.symbol,
        exit_price=1.50,
        exit_time=make_et_dt(2026, 5, 11, 10, 20),
        is_stop_out=True,
    )
    assert pnl1 == pytest.approx(-200.0)
    assert rm.kill_switch_active is False

    # During cooldown -> blocked
    allowed_cd, _, reason_cd = rm.check_entry_allowed(make_et_dt(2026, 5, 11, 10, 22), 2.00)
    assert allowed_cd is False
    assert "cooldown" in reason_cd.lower()

    # After cooldown -> allowed
    allowed_post_cd, _, _ = rm.check_entry_allowed(make_et_dt(2026, 5, 11, 10, 26), 2.00)
    assert allowed_post_cd is True

    # Another -$120 loss pushes realized PnL to -$320 <= -$300 -> trips kill switch
    pos2 = ManagedPosition(
        symbol="SPY260511P00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.PUT,
        qty=2,
        entry_price=2.00,
        entry_time=make_et_dt(2026, 5, 11, 10, 27),
    )
    rm.record_position_opened(pos2)
    rm.record_position_closed(
        pos2.symbol,
        exit_price=1.40,
        exit_time=make_et_dt(2026, 5, 11, 10, 30),
        is_stop_out=True,
    )
    assert rm.kill_switch_active is True
    allowed_ks, _, _ = rm.check_entry_allowed(make_et_dt(2026, 5, 11, 11, 0), 2.00)
    assert allowed_ks is False


def test_consecutive_api_errors_trip_kill_switch() -> None:
    rm = RiskManager(RiskConfig(max_consecutive_api_errors=3), SessionConfig())
    assert rm.record_api_error("quote") is False
    assert rm.record_api_error("quote") is False
    rm.record_api_success()
    assert rm.consecutive_api_errors == 0
    assert rm.record_api_error("submit") is False
    assert rm.record_api_error("submit") is False
    assert rm.record_api_error("submit") is True
    assert rm.kill_switch_active is True


def test_same_day_restart_restores_pnl_kill_switch_and_unresolved_orders(tmp_path) -> None:
    state_path = tmp_path / "risk_state.json"
    cfg = RiskConfig(
        max_daily_loss_usd=300.0,
        max_position_size_usd=1000.0,
        state_file=str(state_path),
    )

    rm1 = RiskManager(cfg, SessionConfig())
    rm1.reset_session(date(2026, 5, 11))
    pos = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=2,
        entry_price=2.50,
        entry_time=make_et_dt(2026, 5, 11, 10, 0),
    )
    rm1.record_position_opened(pos)
    rm1.record_position_closed(
        pos.symbol,
        exit_price=0.90,
        exit_time=make_et_dt(2026, 5, 11, 10, 15),
        is_stop_out=True,
    )
    assert rm1.realized_pnl_usd == pytest.approx(-320.0)
    assert rm1.kill_switch_active is True

    # Simulate same-day process restart
    rm2 = RiskManager(cfg, SessionConfig())
    rm2.reset_session(date(2026, 5, 11))
    assert rm2.realized_pnl_usd == pytest.approx(-320.0)
    assert rm2.kill_switch_active is True
    allowed, _, _ = rm2.check_entry_allowed(make_et_dt(2026, 5, 11, 11, 0), 1.50)
    assert allowed is False

    # Unresolved orders also block new entries across restarts
    rm3 = RiskManager(RiskConfig(state_file=str(tmp_path / "risk_state_2.json")), SessionConfig())
    rm3.reset_session(date(2026, 5, 11))
    rm3.register_unresolved_order("ord-99", symbol="SPY260511C00500000", side="buy", qty=1)
    rm3_reloaded = RiskManager(RiskConfig(state_file=str(tmp_path / "risk_state_2.json")), SessionConfig())
    allowed_unres, _, reason_unres = rm3_reloaded.check_entry_allowed(make_et_dt(2026, 5, 11, 11, 5), 1.50)
    assert allowed_unres is False
    assert "unresolved" in reason_unres.lower()

    # Next trading day resets intraday realized PnL (while explicit clear_kill_switch clears kill switch)
    rm2.reset_session(date(2026, 5, 12), clear_kill_switch=True)
    assert rm2.realized_pnl_usd == pytest.approx(0.0)
    assert rm2.kill_switch_active is False


@pytest.mark.asyncio
async def test_live_flatten_does_not_book_fill_at_mark_when_avg_price_missing(tmp_path) -> None:
    rm = RiskManager(
        RiskConfig(state_file=str(tmp_path / "state.json")),
        SessionConfig(),
    )
    rm.reset_session(date(2026, 5, 11))
    rm.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=2,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
            current_price=1.80,
        )
    )

    class _UnpricedFillExec:
        async def flatten_all_positions(self):
            return True, [
                ExecutionResult(
                    success=True,
                    symbol="SPY260511C00500000",
                    side="sell",
                    requested_qty=2,
                    filled_qty=2,
                    avg_fill_price=None,
                    order_id="flat-unpriced",
                    status="filled",
                    attempts=1,
                )
            ]

    done = await rm.enforce_flatten_if_due(make_et_dt(2026, 5, 11, 15, 30), _UnpricedFillExec())
    assert done is False
    assert rm.flattened_today is False
    assert rm.realized_pnl_usd == pytest.approx(0.0)
    assert rm.has_unresolved_orders is True


def test_short_position_pnl_sign_and_record_fill_pnl() -> None:
    rm = RiskManager(RiskConfig(cooldown_after_stopout_seconds=300), SessionConfig())
    rm.reset_session(date(2026, 5, 11))
    rm.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
            direction=-1,
        )
    )
    # Buying back short at $3.00 -> -$100 loss
    pnl = rm.record_position_closed(
        "SPY260511C00500000",
        exit_price=3.00,
        exit_time=make_et_dt(2026, 5, 11, 10, 10),
        is_stop_out=False,
    )
    assert pnl == pytest.approx(-100.0)

    # Reconciled delayed fill books PnL + stop-out cooldown even when position is already removed
    pnl2 = rm.record_fill_pnl(
        "SPY260511P00495000",
        filled_qty=2,
        fill_price=1.50,
        entry_price=2.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 10, 20),
        is_stop_out=True,
    )
    assert pnl2 == pytest.approx(-100.0)
    assert rm.cooldown_until == make_et_dt(2026, 5, 11, 10, 25)


def test_scoped_unresolved_matching_atomic_reconcile_and_prior_session_fill_isolation(tmp_path) -> None:
    state_path = tmp_path / "risk_atomic.json"
    cfg = RiskConfig(
        max_daily_loss_usd=300.0,
        max_position_size_usd=1000.0,
        state_file=str(state_path),
    )
    rm = RiskManager(cfg, SessionConfig())
    rm.reset_session(date(2026, 5, 11))

    # Metadata preservation + scoped unknown side should only block contract A, never contract B
    rm.register_unresolved_order(
        "ord-a",
        symbol="SPY260511C00500000",
        side="sell",
        qty=2,
        order_id="ord-a",
        is_stop_out=True,
        entry_price=2.50,
        direction=1,
        is_exit=True,
    )
    rm.register_unresolved_order(
        "ord-a",
        symbol="SPY",
        side="unknown",
        qty=0,
        order_id="ord-a",
        unscoped=True,
    )
    info_a = rm.unresolved_orders["ord-a"]
    assert info_a["symbol"] == "SPY260511C00500000"
    assert info_a["side"] == "sell"
    assert info_a["entry_price"] == pytest.approx(2.50)
    assert info_a["unscoped"] is False
    assert rm.has_unresolved_order_for_symbol("SPY260511C00500000") is True
    assert rm.has_unresolved_order_for_symbol("SPY260511P00495000") is False

    # Atomic key removal + PnL booking + idempotent replay on reload
    realized = rm.record_fill_pnl(
        "SPY260511C00500000",
        filled_qty=2,
        fill_price=2.00,
        entry_price=2.50,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 11, 0),
        is_stop_out=True,
        clear_order_key="ord-a",
    )
    assert realized == pytest.approx(-100.0)
    assert "ord-a" not in rm.unresolved_orders

    rm_reloaded = RiskManager(cfg, SessionConfig())
    rm_reloaded.reset_session(date(2026, 5, 11))
    replay = rm_reloaded.record_fill_pnl(
        "SPY260511C00500000",
        filled_qty=2,
        fill_price=2.00,
        entry_price=2.50,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 11, 0),
        is_stop_out=True,
        clear_order_key="ord-a",
    )
    assert replay == pytest.approx(0.0)
    assert rm_reloaded.realized_pnl_usd == pytest.approx(-100.0)

    # Prior-session (Monday) fill reconciled on Tuesday does NOT count against Tuesday's loss limit
    rm_reloaded.reset_session(date(2026, 5, 12))
    rm_reloaded.register_unresolved_order(
        "ord-mon",
        symbol="SPY260511C00500000",
        side="sell",
        qty=2,
        order_id="ord-mon",
        entry_price=3.00,
        direction=1,
        is_exit=True,
    )
    mon_pnl = rm_reloaded.record_fill_pnl(
        "SPY260511C00500000",
        filled_qty=2,
        fill_price=1.00,
        entry_price=3.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 15, 20),
        is_stop_out=True,
        clear_order_key="ord-mon",
    )
    assert mon_pnl == pytest.approx(-400.0)
    assert rm_reloaded.realized_pnl_usd == pytest.approx(0.0)
    assert rm_reloaded.kill_switch_active is False
    assert "ord-mon" not in rm_reloaded.unresolved_orders


@pytest.mark.asyncio
async def test_risk_manager_alias_coalescing_broker_dedup_and_untracked_flatten_fills(tmp_path) -> None:
    state_path = tmp_path / "risk_alias.json"
    cfg = RiskConfig(
        max_daily_loss_usd=300.0,
        max_position_size_usd=1000.0,
        state_file=str(state_path),
    )
    rm = RiskManager(cfg, SessionConfig())
    rm.reset_session(date(2026, 5, 11))

    # 1. Alias coalescing in register_unresolved_order & broker_order_ids dedup in record_fill_pnl
    rm.register_unresolved_order(
        "t1m-exit-1",
        symbol="SPY260511C00500000",
        side="sell",
        qty=3,
        client_order_id="t1m-exit-1",
        order_id="ord-shared",
        is_stop_out=True,
        entry_price=3.00,
        direction=1,
        is_exit=True,
    )
    # Second registration under broker ID shares order_id -> coalesces into canonical key
    rm.register_unresolved_order(
        "ord-shared",
        symbol="SPY260511C00500000",
        side="sell",
        qty=0,
        order_id="ord-shared",
    )
    assert len(rm.unresolved_orders) == 1
    assert "t1m-exit-1" in rm.unresolved_orders

    # Booking under primary key + broker_order_ids clears alias and prevents duplicate booking under another key
    pnl1 = rm.record_fill_pnl(
        "SPY260511C00500000",
        filled_qty=1,
        fill_price=2.00,
        entry_price=3.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 12, 0),
        is_stop_out=True,
        clear_order_key="t1m-exit-1",
        broker_order_ids=["ord-shared"],
    )
    assert pnl1 == pytest.approx(-100.0)
    assert rm.realized_pnl_usd == pytest.approx(-100.0)
    # Replay under broker alias key is a strict no-op
    pnl2 = rm.record_fill_pnl(
        "SPY260511C00500000",
        filled_qty=1,
        fill_price=2.00,
        entry_price=3.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 12, 0),
        is_stop_out=True,
        clear_order_key="ord-shared",
        broker_order_ids=["ord-shared"],
    )
    assert pnl2 == pytest.approx(0.0)
    assert rm.realized_pnl_usd == pytest.approx(-100.0)

    # 2. Untracked flatten fill (position absent from _open_positions):
    #    - unpriced fill stays pending and blocks flattened_today
    #    - priced fill uses ExecutionResult.position_entry_price & position_direction
    rm2 = RiskManager(RiskConfig(state_file=str(tmp_path / "risk_untracked.json")), SessionConfig())
    rm2.reset_session(date(2026, 5, 11))

    class _UntrackedUnpricedFlatten:
        async def flatten_all_positions(self):
            return True, [
                ExecutionResult(
                    success=True,
                    symbol="SPY260511P00495000",
                    side="sell",
                    requested_qty=2,
                    filled_qty=2,
                    avg_fill_price=None,
                    order_id="flat-u1",
                    status="filled",
                    attempts=1,
                    position_entry_price=2.40,
                    position_direction=1,
                )
            ]

    done1 = await rm2.enforce_flatten_if_due(make_et_dt(2026, 5, 11, 15, 30), _UntrackedUnpricedFlatten())
    assert done1 is False
    assert rm2.flattened_today is False
    assert "pending-price-flat-u1" in rm2.unresolved_orders
    assert rm2.unresolved_orders["pending-price-flat-u1"]["entry_price"] == pytest.approx(2.40)

    rm2.clear_unresolved_order("pending-price-flat-u1")

    class _UntrackedPricedFlatten:
        async def flatten_all_positions(self):
            return True, [
                ExecutionResult(
                    success=True,
                    symbol="SPY260511P00495000",
                    side="sell",
                    requested_qty=2,
                    filled_qty=2,
                    avg_fill_price=2.65,
                    order_id="flat-u2",
                    status="filled",
                    attempts=1,
                    position_entry_price=2.40,
                    position_direction=1,
                )
            ]

    done2 = await rm2.enforce_flatten_if_due(make_et_dt(2026, 5, 11, 15, 31), _UntrackedPricedFlatten())
    assert done2 is True
    assert rm2.flattened_today is True
    assert rm2.realized_pnl_usd == pytest.approx(50.0)


@pytest.mark.asyncio
async def test_ownership_lifecycle_and_state_context_isolation(tmp_path) -> None:
    import json

    # 1. Ambiguous/unfilled BUY does not grant permanent ownership once cleared
    sym = "SPY260511C00500000"
    rm_buy = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_buy.json")), SessionConfig())
    rm_buy.reset_session(date(2026, 5, 11))
    rm_buy.register_unresolved_order("coid-buy-cancel", symbol=sym, side="buy", qty=1, is_exit=False)
    assert rm_buy.is_owned_position(sym) is True
    rm_buy.clear_unresolved_order("coid-buy-cancel")
    assert rm_buy.is_owned_position(sym) is False
    assert rm_buy.owned_position_qty(sym) == 0

    # 2a. Partial fill with no local ManagedPosition keeps symbol owned & decrements owned_position_qty
    state_partial = tmp_path / "rm_partial.json"
    rm_p = RiskManager(RiskConfig(state_file=str(state_partial)), SessionConfig())
    rm_p.reset_session(date(2026, 5, 11))
    rm_p.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=2,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    rm_p_reload = RiskManager(RiskConfig(state_file=str(state_partial)), SessionConfig())
    assert rm_p_reload.open_positions == {}
    assert rm_p_reload.is_owned_position(sym) is True
    assert rm_p_reload.owned_position_qty(sym) == 2

    rm_p_reload.record_fill_pnl(
        sym,
        filled_qty=1,
        fill_price=2.50,
        entry_price=2.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 15, 30),
        is_stop_out=False,
    )
    assert rm_p_reload.is_owned_position(sym) is True
    assert rm_p_reload.owned_position_qty(sym) == 1

    # 2b. Legacy state lacking owned_position_qtys retains ownership on untracked partial flatten fill
    legacy_path = tmp_path / "rm_legacy.json"
    legacy_path.write_text(
        json.dumps(
            {
                "session_date": "2026-05-11",
                "owned_position_symbols": ["SPY260511P00495000"],
            }
        ),
        encoding="utf-8",
    )
    rm_legacy = RiskManager(RiskConfig(state_file=str(legacy_path)), SessionConfig())

    class _PartialUntrackedFlatten:
        async def flatten_all_positions(self):
            return False, [
                ExecutionResult(
                    success=False,
                    symbol="SPY260511P00495000",
                    side="sell",
                    requested_qty=2,
                    filled_qty=1,
                    avg_fill_price=2.10,
                    order_id="flat-legacy-1",
                    status="canceled",
                    attempts=1,
                )
            ]

    flat_done = await rm_legacy.enforce_flatten_if_due(
        make_et_dt(2026, 5, 11, 15, 30),
        _PartialUntrackedFlatten(),
    )
    assert flat_done is False
    assert rm_legacy.is_owned_position("SPY260511P00495000") is True

    # 3. Persisted state is isolated by non-secret state_context fingerprint
    ctx_path = tmp_path / "rm_ctx.json"
    paper_ctx = build_state_context(BrokerConfig(api_key_id="raw-key-alpha", api_secret_key="sec-alpha", paper=True))
    live_ctx = build_state_context(BrokerConfig(api_key_id="raw-key-alpha", api_secret_key="sec-alpha", paper=False, allow_live_trading=True))
    other_acct_ctx = build_state_context(BrokerConfig(api_key_id="raw-key-beta", api_secret_key="sec-beta", paper=True))

    rm_paper = RiskManager(RiskConfig(state_file=str(ctx_path)), SessionConfig(), state_context=paper_ctx)
    rm_paper.reset_session(date(2026, 5, 11))
    rm_paper.record_fill_pnl(
        sym,
        filled_qty=1,
        fill_price=7.00,
        entry_price=2.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 11, 0),
        is_stop_out=False,
    )
    assert rm_paper.realized_pnl_usd == pytest.approx(500.0)
    assert "raw-key-alpha" not in ctx_path.read_text(encoding="utf-8")

    # Switching PAPER->LIVE or switching API key ignores paper gains/flatten flags
    rm_live = RiskManager(RiskConfig(state_file=str(ctx_path)), SessionConfig(), state_context=live_ctx)
    assert rm_live.realized_pnl_usd == pytest.approx(0.0)
    rm_other = RiskManager(RiskConfig(state_file=str(ctx_path)), SessionConfig(), state_context=other_acct_ctx)
    assert rm_other.realized_pnl_usd == pytest.approx(0.0)
    # Matching paper context restores state cleanly
    rm_same = RiskManager(RiskConfig(state_file=str(ctx_path)), SessionConfig(), state_context=paper_ctx)
    assert rm_same.realized_pnl_usd == pytest.approx(500.0)

    # 4. Separate keyed storage: writing live state does NOT clobber sibling paper context
    rm_live.reset_session(date(2026, 5, 11))
    rm_live.register_unresolved_order("live-ord-1", symbol=sym, side="buy", qty=1, is_exit=False)
    rm_paper_again = RiskManager(RiskConfig(state_file=str(ctx_path)), SessionConfig(), state_context=paper_ctx)
    assert rm_paper_again.realized_pnl_usd == pytest.approx(500.0)
    assert rm_paper_again.unresolved_orders == {}

    # 5. Persisted bot-owned entry price & direction survive restart even after live open_positions cleared
    own_path = tmp_path / "rm_owned_basis.json"
    rm_basis = RiskManager(RiskConfig(state_file=str(own_path)), SessionConfig())
    rm_basis.reset_session(date(2026, 5, 11))
    rm_basis.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
            direction=-1,
        )
    )
    rm_basis_reloaded = RiskManager(RiskConfig(state_file=str(own_path)), SessionConfig())
    assert rm_basis_reloaded.get_owned_entry_price(sym) == pytest.approx(2.00)
    assert rm_basis_reloaded.get_owned_direction(sym) == -1

    # 6. Transactional rollback in record_fill_pnl when _save_state fails -> retry books PnL once
    fail_path = tmp_path / "rm_tx.json"
    rm_tx = RiskManager(RiskConfig(state_file=str(fail_path)), SessionConfig())
    rm_tx.reset_session(date(2026, 5, 11))
    rm_tx.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    rm_tx.register_unresolved_order(
        "tx-exit-1",
        symbol=sym,
        side="sell",
        qty=1,
        order_id="ord-tx-1",
        entry_price=2.00,
        direction=1,
        is_exit=True,
    )
    orig_save = rm_tx._save_state

    def _boom_save() -> None:
        raise OSError("disk full")

    rm_tx._save_state = _boom_save  # type: ignore[method-assign]
    with pytest.raises(OSError, match="disk full"):
        rm_tx.record_fill_pnl(
            sym,
            filled_qty=1,
            fill_price=3.00,
            entry_price=2.00,
            direction=1,
            exit_time=make_et_dt(2026, 5, 11, 11, 0),
            is_stop_out=False,
            clear_order_key="tx-exit-1",
            broker_order_ids=["ord-tx-1"],
        )
    # Full rollback verified: PnL still 0, position & unresolved order still intact
    assert rm_tx.realized_pnl_usd == pytest.approx(0.0)
    assert sym in rm_tx.open_positions
    assert "tx-exit-1" in rm_tx.unresolved_orders

    rm_tx._save_state = orig_save  # type: ignore[method-assign]
    pnl_ok = rm_tx.record_fill_pnl(
        sym,
        filled_qty=1,
        fill_price=3.00,
        entry_price=2.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 11, 0),
        is_stop_out=False,
        clear_order_key="tx-exit-1",
        broker_order_ids=["ord-tx-1"],
    )
    assert pnl_ok == pytest.approx(100.0)
    assert rm_tx.realized_pnl_usd == pytest.approx(100.0)
    # Replay after successful save stays idempotent (0.0)
    assert (
        rm_tx.record_fill_pnl(
            sym,
            filled_qty=1,
            fill_price=3.00,
            entry_price=2.00,
            direction=1,
            exit_time=make_et_dt(2026, 5, 11, 11, 0),
            is_stop_out=False,
            clear_order_key="tx-exit-1",
            broker_order_ids=["ord-tx-1"],
        )
        == pytest.approx(0.0)
    )

    # 7. Multi-context lock-protected writes preserve sibling records and merge client_order_ids
    lock_path = tmp_path / "rm_locked_multi.json"
    rm_a = RiskManager(RiskConfig(state_file=str(lock_path)), SessionConfig(), state_context="paper:SPY:ctxA")
    rm_b = RiskManager(RiskConfig(state_file=str(lock_path)), SessionConfig(), state_context="live:SPY:ctxB")
    rm_a.reset_session(date(2026, 5, 11))
    rm_b.reset_session(date(2026, 5, 11))
    rm_a.register_unresolved_order(
        "k-a",
        symbol=sym,
        side="buy",
        qty=1,
        client_order_id="t1m-c1",
        client_order_ids=["t1m-c1", "t1m-c2"],
        is_exit=False,
    )
    rm_b.record_fill_pnl(
        sym,
        filled_qty=1,
        fill_price=3.00,
        entry_price=2.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 11, 5),
        is_stop_out=False,
    )
    rm_a_reloaded = RiskManager(RiskConfig(state_file=str(lock_path)), SessionConfig(), state_context="paper:SPY:ctxA")
    rm_b_reloaded = RiskManager(RiskConfig(state_file=str(lock_path)), SessionConfig(), state_context="live:SPY:ctxB")
    assert rm_a_reloaded.unresolved_orders["k-a"]["client_order_ids"] == ["t1m-c1", "t1m-c2"]
    assert rm_b_reloaded.realized_pnl_usd == pytest.approx(100.0)

    # 8. Corrupt existing state file aborts _save_state without clobbering the file
    corrupt_path = tmp_path / "rm_corrupt.json"
    corrupt_path.write_text("{not-valid-json", encoding="utf-8")
    rm_corrupt = RiskManager(RiskConfig(state_file=str(corrupt_path)), SessionConfig(), state_context="paper:SPY:ctxC")
    with pytest.raises(Exception):
        rm_corrupt.trigger_kill_switch("should abort save")
    assert corrupt_path.read_text(encoding="utf-8") == "{not-valid-json"

    # 9. Early-close schedule < flatten_lead clamps cleanly to open_floor without midnight wrap
    from datetime import time

    rm_early = RiskManager(RiskConfig(), SessionConfig())
    rm_early.set_session_schedule(date(2026, 5, 11), market_open=time(9, 30), market_close=time(9, 45))
    assert rm_early.effective_flatten_time(make_et_dt(2026, 5, 11, 9, 35)) == time(9, 30)
    assert rm_early.effective_entry_cutoff_time(make_et_dt(2026, 5, 11, 9, 35)) == time(9, 30)

    # 10. Recovered BUY settlement merges prior owned qty and weighted basis into ManagedPosition
    merge_path = tmp_path / "rm_merge_prior.json"
    rm_m1 = RiskManager(RiskConfig(state_file=str(merge_path)), SessionConfig())
    rm_m1.reset_session(date(2026, 5, 11))
    rm_m1.record_position_opened(
        ManagedPosition(symbol=sym, underlying_symbol="SPY", contract_type=OptionSideType.CALL, qty=1, entry_price=2.00, entry_time=make_et_dt(2026, 5, 11, 9, 45))
    )
    rm_m2 = RiskManager(RiskConfig(state_file=str(merge_path)), SessionConfig())
    rm_m2.record_or_merge_position(
        ManagedPosition(symbol=sym, underlying_symbol="SPY", contract_type=OptionSideType.CALL, qty=2, entry_price=3.50, entry_time=make_et_dt(2026, 5, 11, 10, 0)),
        clear_order_key="merge-buy-1",
        broker_order_ids=["ord-merge-1"],
    )
    assert rm_m2.open_positions[sym].qty == 3
    assert rm_m2.open_positions[sym].entry_price == pytest.approx(3.00)

    # 11. build_state_context remains stable across custom client_order_id_prefix configs
    from trading_1m.config import BrokerConfig as _BC

    assert build_state_context(_BC(api_key_id="k1", api_secret_key="s1", client_order_id_prefix="t1m-")) == build_state_context(
        _BC(api_key_id="k1", api_secret_key="s1", client_order_id_prefix="custom-")
    )

    # 12. Unpriced exit fill immediately reduces position qty and later priced reconciliation does not double-decrement
    rm_unp = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_unp_qty.json")), SessionConfig())
    rm_unp.reset_session(date(2026, 5, 11))
    rm_unp.record_position_opened(
        ManagedPosition(symbol=sym, underlying_symbol="SPY", contract_type=OptionSideType.CALL, qty=2, entry_price=2.00, entry_time=make_et_dt(2026, 5, 11, 10, 0))
    )
    rm_unp.record_unpriced_exit_fill(
        sym,
        order_key="pending-price-ord-u1",
        side="sell",
        filled_qty=1,
        order_id="ord-u1",
        is_stop_out=False,
        entry_price=2.00,
        direction=1,
        order_chain=["ord-u1"],
    )
    assert rm_unp.open_positions[sym].qty == 1
    assert rm_unp.owned_position_qty(sym) == 1
    pnl_unp = rm_unp.record_fill_pnl(
        sym,
        filled_qty=1,
        fill_price=2.50,
        entry_price=2.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 10, 5),
        is_stop_out=False,
        clear_order_key="pending-price-ord-u1",
        broker_order_ids=["ord-u1"],
        qty_already_applied=True,
    )
    assert pnl_unp == pytest.approx(50.0)
    assert rm_unp.open_positions[sym].qty == 1


def test_degraded_retention_atomic_intent_retirement_and_legacy_context_handoff(tmp_path) -> None:
    import json

    sym = "SPY260511C00500000"

    def _open(rm: RiskManager, qty: int = 2) -> None:
        rm.record_position_opened(
            ManagedPosition(
                symbol=sym,
                underlying_symbol="SPY",
                contract_type=OptionSideType.CALL,
                qty=qty,
                entry_price=2.00,
                entry_time=make_et_dt(2026, 5, 11, 10, 0),
            )
        )

    def _boom() -> None:
        raise OSError("disk full")

    unpriced = dict(
        order_key="pending-price-o1",
        side="sell",
        filled_qty=2,
        order_id="o1",
        is_stop_out=False,
        entry_price=2.00,
        direction=1,
    )

    # 1. Degraded persistence keeps the confirmed unpriced fill in memory; healthy persistence rolls back
    rm_deg = RiskManager(RiskConfig(state_file=str(tmp_path / "deg.json")), SessionConfig())
    rm_deg.reset_session(date(2026, 5, 11))
    _open(rm_deg)
    rm_deg.mark_persistence_degraded("test")
    rm_deg._save_state = _boom  # type: ignore[method-assign]
    with pytest.raises(OSError):
        rm_deg.record_unpriced_exit_fill(sym, **unpriced)
    assert sym not in rm_deg.open_positions
    assert "pending-price-o1" in rm_deg.unresolved_orders

    rm_ok = RiskManager(RiskConfig(state_file=str(tmp_path / "ok.json")), SessionConfig())
    rm_ok.reset_session(date(2026, 5, 11))
    _open(rm_ok)
    rm_ok._save_state = _boom  # type: ignore[method-assign]
    with pytest.raises(OSError):
        rm_ok.record_unpriced_exit_fill(sym, **unpriced)
    assert rm_ok.open_positions[sym].qty == 2
    assert rm_ok.unresolved_orders == {}

    # 2. Order intent requires durable state and is retired atomically with the fill record
    assert RiskManager(RiskConfig(), SessionConfig()).record_order_intent("k", symbol=sym, side="buy", qty=1) is False
    intent_path = tmp_path / "intent.json"
    rm_i = RiskManager(RiskConfig(state_file=str(intent_path)), SessionConfig())
    rm_i.reset_session(date(2026, 5, 11))
    _open(rm_i, qty=1)
    assert rm_i.record_order_intent("t1m-x", symbol=sym, side="sell", qty=1, client_order_id="t1m-x") is True
    assert "t1m-x" in RiskManager(RiskConfig(state_file=str(intent_path)), SessionConfig()).active_order_identities
    rm_i.record_position_closed(
        sym,
        exit_price=2.50,
        exit_time=make_et_dt(2026, 5, 11, 10, 5),
        is_stop_out=False,
        clear_intent_key="t1m-x",
    )
    reloaded_i = RiskManager(RiskConfig(state_file=str(intent_path)), SessionConfig())
    assert reloaded_i.active_order_identities == {}
    assert reloaded_i.realized_pnl_usd == pytest.approx(50.0)
    assert reloaded_i.is_owned_position(sym) is False
    assert reloaded_i.owned_position_qty(sym) == 0

    # 3. Legacy prefix-scoped snapshot migrates; conflicting snapshots fail closed with safeguards unioned
    cur = "paper:SPY:abc"
    legacy = f"{cur}:bot-"
    one_path = tmp_path / "handoff_one.json"
    one_path.write_text(
        json.dumps(
            {
                "version": 2,
                "contexts": {
                    legacy: {
                        "session_date": "2026-05-11",
                        "realized_pnl_usd": -120.0,
                        "kill_switch_active": True,
                        "kill_switch_reason": "loss",
                        "unresolved_orders": {"k1": {"symbol": sym, "side": "buy", "qty": 1}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rm_h = RiskManager(
        RiskConfig(state_file=str(one_path)), SessionConfig(), state_context=cur, legacy_state_context=legacy
    )
    assert rm_h.realized_pnl_usd == pytest.approx(-120.0)
    assert rm_h.kill_switch_active is True
    assert "k1" in rm_h.unresolved_orders
    rm_h.trigger_kill_switch("persist migrated ledger")
    saved = json.loads(one_path.read_text(encoding="utf-8"))
    assert cur in saved["contexts"]
    assert saved["contexts"][legacy]["mirrored_to"] == cur
    # Reloading again with rollback mirror present must NOT trigger a conflict
    rm_h_again = RiskManager(
        RiskConfig(state_file=str(one_path)), SessionConfig(), state_context=cur, legacy_state_context=legacy
    )
    assert rm_h_again.kill_switch_reason == "persist migrated ledger"

    # Conflicting ledgers: quarantine disputed ownership (min agreed qty), parse fields independently,
    # and preserve legacy ledger intact on disk
    sym2 = "SPY260511P00495000"
    both_path = tmp_path / "handoff_both.json"
    both_path.write_text(
        json.dumps(
            {
                "version": 2,
                "contexts": {
                    cur: {
                        "session_date": "2026-05-11",
                        "realized_pnl_usd": -10.0,
                        "owned_position_symbols": [sym],
                        "owned_position_qtys": {sym: 1},
                    },
                    legacy: {
                        "session_date": "2026-05-11",
                        "realized_pnl_usd": "corrupt-pnl",
                        "unresolved_orders": {"k2": {"symbol": sym, "side": "buy", "qty": 1}},
                        "owned_position_symbols": [sym, sym2],
                        "owned_position_qtys": {sym: 2, sym2: 2},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    rm_b = RiskManager(
        RiskConfig(state_file=str(both_path)), SessionConfig(), state_context=cur, legacy_state_context=legacy
    )
    assert rm_b.kill_switch_active is True
    assert "k2" in rm_b.unresolved_orders
    assert rm_b.owned_position_qty(sym) == 1
    assert rm_b.is_owned_position(sym2) is False
    assert rm_b.owned_position_qty(sym2) == 0
    rm_b.record_api_error("preserve_legacy_check")
    saved_both = json.loads(both_path.read_text(encoding="utf-8"))
    assert legacy in saved_both["contexts"]
    assert saved_both["contexts"][legacy]["realized_pnl_usd"] == "corrupt-pnl"


def test_risk_to_stop_sizing_across_option_prices_within_15pct() -> None:
    rm = RiskManager(
        RiskConfig(
            sizing_mode="risk_to_stop",
            risk_per_trade_usd=150.0,
            max_position_size_usd=1000.0,
            max_daily_loss_usd=500.0,
        ),
        SessionConfig(),
    )
    rm.reset_session(date(2026, 5, 11))
    sl_pct = 0.15
    for px in (0.50, 2.00, 5.00):
        qty = rm.compute_contract_qty(px, stop_loss_pct=sl_pct)
        dollar_risk = qty * px * 100.0 * sl_pct
        assert qty >= 1
        assert abs(dollar_risk - 150.0) <= 150.0 * 0.15


def test_risk_to_stop_clamped_by_notional_cap() -> None:
    rm = RiskManager(
        RiskConfig(
            sizing_mode="risk_to_stop",
            risk_per_trade_usd=500.0,
            max_position_size_usd=1000.0,
            max_daily_loss_usd=2000.0,
        ),
        SessionConfig(),
    )
    rm.reset_session(date(2026, 5, 11))
    # Risk formula alone wants floor(500 / (2.50 * 0.15 * 100)) = 13, but $1000 notional caps at 4
    assert rm.compute_contract_qty(2.50, stop_loss_pct=0.15) == 4


def test_risk_to_stop_clamped_by_daily_loss_headroom() -> None:
    rm = RiskManager(
        RiskConfig(
            sizing_mode="risk_to_stop",
            risk_per_trade_usd=100.0,
            max_position_size_usd=5000.0,
            max_daily_loss_usd=300.0,
        ),
        SessionConfig(),
    )
    rm.reset_session(date(2026, 5, 11))
    # Lose $250 -> only $50 daily loss headroom remains. At $2.00 and 15% SL ($30 risk/contract) -> max 1 contract
    rm.record_fill_pnl(
        "SPY260511C00500000",
        filled_qty=1,
        fill_price=1.00,
        entry_price=3.50,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 10, 10),
        is_stop_out=False,
    )
    assert rm.compute_contract_qty(2.00, stop_loss_pct=0.15) == 1


def test_notional_sizing_mode_ignores_stop_loss_pct() -> None:
    rm = RiskManager(
        RiskConfig(
            sizing_mode="notional",
            risk_per_trade_usd=50.0,
            max_position_size_usd=1000.0,
        ),
        SessionConfig(),
    )
    rm.reset_session(date(2026, 5, 11))
    assert rm.compute_contract_qty(2.00, stop_loss_pct=0.15) == 5


def test_check_entry_allowed_blocks_when_risk_to_stop_qty_is_zero() -> None:
    rm = RiskManager(
        RiskConfig(
            sizing_mode="risk_to_stop",
            risk_per_trade_usd=50.0,
            max_position_size_usd=1000.0,
            max_daily_loss_usd=300.0,
        ),
        SessionConfig(),
    )
    rm.reset_session(date(2026, 5, 11))
    # $5.00 * 0.15 * 100 = $75 > $50 risk budget -> qty=0 -> blocked
    allowed, qty, reason = rm.check_entry_allowed(
        make_et_dt(2026, 5, 11, 10, 30),
        5.00,
        stop_loss_pct=0.15,
    )
    assert allowed is False
    assert qty == 0
    assert "risk budget" in reason


@pytest.mark.parametrize(("mark", "expected_qty"), [(2.50, 1), (2.49, 0)], ids=["at-headroom", "below-headroom"])
def test_risk_to_stop_sizing_counts_unrealized_losses(mark, expected_qty) -> None:
    now = make_et_dt(2026, 5, 11, 10, 30)
    rm = RiskManager(
        RiskConfig(
            sizing_mode="risk_to_stop",
            risk_per_trade_usd=100.0,
            max_position_size_usd=1000.0,
            max_daily_loss_usd=125.0,
        ),
        SessionConfig(),
    )
    rm.reset_session(now.date())
    position = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=3.50,
        entry_time=now,
    )
    rm.record_position_opened(position)
    position.update_mark(mark)

    # The proposed contract risks $25. The open position leaves $25 or $24 of headroom.
    assert rm.compute_contract_qty(2.00, stop_loss_pct=0.125) == expected_qty
