"""Unit tests for VWAP reclaim/rejection + RVOL strategy signals."""

from __future__ import annotations

from datetime import timedelta

import pytest

from trading_1m.config import IndicatorConfig, SessionConfig, StrategyConfig
from trading_1m.indicators import SessionIndicatorEngine
from trading_1m.models import ManagedPosition, OptionSideType, SignalType
from trading_1m.strategy import VwapReclaimRejectionStrategy

from conftest import make_bar, make_et_dt


def _feed_warmup(
    engine: SessionIndicatorEngine,
    strategy: VwapReclaimRejectionStrategy,
    day: tuple[int, int, int] = (2026, 5, 11),
    count: int = 20,
    vwap: float = 500.0,
    close: float = 499.5,
) -> None:
    y, m, d = day
    for i in range(count):
        # Alternate slightly around vwap so session VWAP standard deviation is non-degenerate.
        bar_vwap = vwap + (0.4 if i % 2 == 0 else -0.4)
        snap = engine.update(
            make_bar(
                make_et_dt(y, m, d, 9, 30 + i),
                open_=close - 0.1,
                high=close + 0.2,
                low=close - 0.2,
                close=close,
                volume=1000.0,
                vwap=bar_vwap,
            )
        )
        assert snap is not None
        sig = strategy.evaluate(snap, None)
        assert sig.signal_type == SignalType.HOLD


def test_vwap_reclaim_with_rvol_spike_emits_buy_call() -> None:
    engine = SessionIndicatorEngine(IndicatorConfig(rvol_window=20, rvol_min_periods=20), SessionConfig())
    strategy = VwapReclaimRejectionStrategy(
        StrategyConfig(rvol_threshold=1.5, min_bars_since_open=20)
    )
    _feed_warmup(engine, strategy, close=499.5, vwap=500.0)

    # Bar 21: bullish candle reclaiming above VWAP with 2.0x RVOL -> BUY_CALL
    reclaim_snap = engine.update(
        make_bar(
            make_et_dt(2026, 5, 11, 9, 50),
            open_=499.6,
            high=500.8,
            low=499.5,
            close=500.6,
            volume=2000.0,
            vwap=500.1,
        )
    )
    assert reclaim_snap is not None
    sig = strategy.evaluate(reclaim_snap, None)
    assert sig.signal_type == SignalType.BUY_CALL


def test_vwap_rejection_with_rvol_spike_emits_buy_put() -> None:
    engine = SessionIndicatorEngine(IndicatorConfig(rvol_window=20, rvol_min_periods=20), SessionConfig())
    strategy = VwapReclaimRejectionStrategy(
        StrategyConfig(rvol_threshold=1.5, min_bars_since_open=20)
    )
    _feed_warmup(engine, strategy, close=500.5, vwap=500.0)

    # Bar 21: bearish candle rejecting below VWAP with 2.0x RVOL -> BUY_PUT
    reject_snap = engine.update(
        make_bar(
            make_et_dt(2026, 5, 11, 9, 50),
            open_=500.4,
            high=500.5,
            low=499.2,
            close=499.4,
            volume=2000.0,
            vwap=499.9,
        )
    )
    assert reject_snap is not None
    sig = strategy.evaluate(reject_snap, None)
    assert sig.signal_type == SignalType.BUY_PUT


def test_low_rvol_blocks_reclaim_signal() -> None:
    engine = SessionIndicatorEngine(IndicatorConfig(rvol_window=20, rvol_min_periods=20), SessionConfig())
    strategy = VwapReclaimRejectionStrategy(
        StrategyConfig(rvol_threshold=1.5, min_bars_since_open=20)
    )
    _feed_warmup(engine, strategy, close=499.5, vwap=500.0)

    low_vol_snap = engine.update(
        make_bar(
            make_et_dt(2026, 5, 11, 9, 50),
            open_=499.6,
            high=500.8,
            low=499.5,
            close=500.6,
            volume=1100.0,  # RVOL = 1.1 < 1.5
            vwap=500.1,
        )
    )
    assert low_vol_snap is not None
    sig = strategy.evaluate(low_vol_snap, None)
    assert sig.signal_type == SignalType.HOLD


def test_exit_triggers_for_option_sl_tp_time_and_vwap_invalidation() -> None:
    engine = SessionIndicatorEngine(IndicatorConfig(rvol_window=5, rvol_min_periods=5), SessionConfig())
    strategy = VwapReclaimRejectionStrategy(
        StrategyConfig(
            rvol_threshold=1.2,
            min_bars_since_open=5,
            option_stop_loss_pct=0.15,
            option_take_profit_pct=0.25,
            max_hold_minutes=15,
        )
    )
    _feed_warmup(engine, strategy, count=5, close=500.5, vwap=500.0)

    entry_t = make_et_dt(2026, 5, 11, 9, 35)
    snap = engine.update(
        make_bar(entry_t, open_=500.4, high=500.8, low=500.3, close=500.7, volume=1000.0, vwap=500.2)
    )
    assert snap is not None

    # 1. Option stop-loss
    pos_sl = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=2,
        entry_price=2.00,
        entry_time=entry_t - timedelta(minutes=2),
        current_price=1.65,  # -17.5% <= -15%
    )
    sig_sl = strategy.evaluate(snap, pos_sl)
    assert sig_sl.signal_type == SignalType.EXIT
    assert sig_sl.metadata["exit_type"] == "stop_loss"

    # 2. Option take-profit
    pos_tp = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=2,
        entry_price=2.00,
        entry_time=entry_t - timedelta(minutes=2),
        current_price=2.55,  # +27.5% >= +25%
    )
    sig_tp = strategy.evaluate(snap, pos_tp)
    assert sig_tp.signal_type == SignalType.EXIT
    assert sig_tp.metadata["exit_type"] == "take_profit"

    # 3. Max hold time
    pos_time = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=2,
        entry_price=2.00,
        entry_time=entry_t - timedelta(minutes=20),
        current_price=2.05,
    )
    sig_time = strategy.evaluate(snap, pos_time)
    assert sig_time.signal_type == SignalType.EXIT
    assert sig_time.metadata["exit_type"] == "time_stop"

    # 4. Underlying VWAP invalidation
    inv_snap = engine.update(
        make_bar(
            entry_t + timedelta(minutes=1),
            open_=500.3,
            high=500.4,
            low=499.4,
            close=499.5,
            volume=1000.0,
            vwap=500.1,
        )
    )
    assert inv_snap is not None
    pos_hold = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=2,
        entry_price=2.00,
        entry_time=entry_t,
        current_price=1.95,
    )
    sig_inv = strategy.evaluate(inv_snap, pos_hold)
    assert sig_inv.signal_type == SignalType.EXIT
    assert sig_inv.metadata["exit_type"] == "stop_loss"

    # 5. Exact -15% float boundary ($2.40 -> $2.04 produces -0.14999999999999997 in IEEE-754)
    pos_exact_sl = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.40,
        entry_time=entry_t,
        current_price=2.04,
    )
    sig_exact_sl = strategy.evaluate(snap, pos_exact_sl)
    assert sig_exact_sl.signal_type == SignalType.EXIT
    assert sig_exact_sl.metadata["exit_type"] == "stop_loss"

    # 6. Hold timer evaluates against explicit now_et (broker fill time -> evaluation clock)
    pos_fill_timer = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=entry_t - timedelta(minutes=14),
        current_price=2.05,
    )
    assert (
        strategy.evaluate(snap, pos_fill_timer, now_et=entry_t + timedelta(seconds=30)).signal_type
        == SignalType.HOLD
    )
    assert (
        strategy.evaluate(snap, pos_fill_timer, now_et=entry_t + timedelta(minutes=1)).signal_type
        == SignalType.EXIT
    )


def test_managed_position_high_water_mark_ratchets() -> None:
    import pytest

    entry_t = make_et_dt(2026, 5, 11, 10, 0)
    pos = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=entry_t,
    )
    assert pos.high_water_mark_price == pytest.approx(2.00)
    pos.update_mark(2.30)
    assert pos.current_price == pytest.approx(2.30)
    assert pos.high_water_mark_price == pytest.approx(2.30)
    pos.update_mark(2.10)
    assert pos.current_price == pytest.approx(2.10)
    assert pos.high_water_mark_price == pytest.approx(2.30)
    with pytest.raises(ValueError, match="finite and non-negative"):
        pos.update_mark(-0.5)


def test_evaluate_position_risk_breakeven_and_trailing_stops() -> None:
    entry_t = make_et_dt(2026, 5, 11, 10, 0)
    strategy = VwapReclaimRejectionStrategy(
        StrategyConfig(
            option_stop_loss_pct=0.15,
            option_take_profit_pct=0.35,
            breakeven_trigger_pct=0.12,
            trailing_stop_activation_pct=0.18,
            trailing_stop_distance_pct=0.08,
            max_hold_minutes=30,
        )
    )

    # 1. Breakeven ratchet: hits +13% then returns to entry (0%)
    pos_be = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=entry_t,
    )
    pos_be.update_mark(2.26)  # +13% >= 12%
    assert strategy.evaluate_position_risk(pos_be, entry_t + timedelta(seconds=30)) is None
    assert pos_be.trailing_stop_active is False
    pos_be.update_mark(2.00)  # back to breakeven
    sig_be = strategy.evaluate_position_risk(pos_be, entry_t + timedelta(seconds=45))
    assert sig_be is not None
    assert sig_be.signal_type == SignalType.EXIT
    assert sig_be.metadata["exit_type"] == "breakeven_stop"

    # 2. Trailing stop: hits +20% (activates trailing), pulls back 9% from HWM -> exits
    pos_tr = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=entry_t,
    )
    pos_tr.update_mark(2.40)  # +20% >= 18%
    assert strategy.evaluate_position_risk(pos_tr, entry_t + timedelta(seconds=20)) is None
    assert pos_tr.trailing_stop_active is True
    pos_tr.update_mark(2.25)  # -6.25% from HWM < 8% -> hold
    assert strategy.evaluate_position_risk(pos_tr, entry_t + timedelta(seconds=30)) is None
    pos_tr.update_mark(2.18)  # -9.17% from HWM >= 8% -> exit
    sig_tr = strategy.evaluate_position_risk(pos_tr, entry_t + timedelta(seconds=35))
    assert sig_tr is not None
    assert sig_tr.signal_type == SignalType.EXIT
    assert sig_tr.metadata["exit_type"] == "trailing_stop"


def test_position_risk_breakeven_and_trailing_disabled_when_zero() -> None:
    entry_t = make_et_dt(2026, 5, 11, 10, 0)
    strategy = VwapReclaimRejectionStrategy(
        StrategyConfig(
            option_stop_loss_pct=0.15,
            option_take_profit_pct=0.35,
            breakeven_trigger_pct=0.0,
            trailing_stop_activation_pct=0.0,
            max_hold_minutes=30,
        )
    )
    pos = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=entry_t,
    )
    pos.update_mark(2.50)  # +25%
    pos.update_mark(2.00)  # back to 0%, neither BE nor trailing active
    assert pos.trailing_stop_active is False
    assert strategy.evaluate_position_risk(pos, entry_t + timedelta(minutes=1)) is None


def test_position_risk_short_direction_hwm_and_trailing() -> None:
    entry_t = make_et_dt(2026, 5, 11, 10, 0)
    strategy = VwapReclaimRejectionStrategy(
        StrategyConfig(
            option_stop_loss_pct=0.20,
            option_take_profit_pct=0.40,
            breakeven_trigger_pct=0.12,
            trailing_stop_activation_pct=0.18,
            trailing_stop_distance_pct=0.08,
        )
    )
    pos = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=entry_t,
        direction=-1,
    )
    pos.update_mark(1.60)  # +20% for short
    assert pos.high_water_mark_price == pytest.approx(1.60)
    assert strategy.evaluate_position_risk(pos, entry_t + timedelta(seconds=10)) is None
    assert pos.trailing_stop_active is True
    pos.update_mark(1.75)  # +9.375% adverse move from 1.60 HWM
    sig = strategy.evaluate_position_risk(pos, entry_t + timedelta(seconds=20))
    assert sig is not None
    assert sig.metadata["exit_type"] == "trailing_stop"


def test_position_risk_time_stop_without_current_price() -> None:
    entry_t = make_et_dt(2026, 5, 11, 10, 0)
    strategy = VwapReclaimRejectionStrategy(StrategyConfig(max_hold_minutes=10))
    pos = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=entry_t,
        current_price=None,
    )
    assert strategy.evaluate_position_risk(pos, entry_t + timedelta(minutes=9, seconds=59)) is None
    sig = strategy.evaluate_position_risk(pos, entry_t + timedelta(minutes=10))
    assert sig is not None
    assert sig.metadata["exit_type"] == "time_stop"
