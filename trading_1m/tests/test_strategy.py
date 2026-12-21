"""Unit tests for VWAP reclaim/rejection + RVOL strategy signals."""

from __future__ import annotations

from datetime import time, timedelta

import pytest

from trading_1m.config import IndicatorConfig, SessionConfig, StrategyConfig
from trading_1m.indicators import SessionIndicatorEngine
from trading_1m.models import IndicatorSnapshot, ManagedPosition, OptionSideType, SignalType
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


def test_regime_gates_chop_htf_trend_and_tod_rvol_mode() -> None:
    d = (2026, 5, 11)
    # 1. Chop session (>= 5 VWAP crosses in 30m) yields zero whipsaw entries
    engine = SessionIndicatorEngine(IndicatorConfig(rvol_window=5, rvol_min_periods=2), SessionConfig())
    strategy = VwapReclaimRejectionStrategy(
        StrategyConfig(
            rvol_threshold=1.5,
            min_bars_since_open=2,
            max_vwap_crosses_30m=4,
            require_htf_trend_alignment=True,
            rvol_mode="tod",
        )
    )
    for i in range(10):
        ts = make_et_dt(*d, 9, 30) + timedelta(minutes=i)
        bull = i % 2 == 0
        bar = make_bar(
            ts,
            open_=499.7 if bull else 500.3,
            high=500.6,
            low=499.4,
            close=500.4 if bull else 499.6,
            volume=3000.0 if i >= 6 else 1000.0,
            vwap=500.0,
        )
        snap = engine.update(bar)
        assert snap is not None
        sig = strategy.evaluate(snap, None)
        if snap.vwap_cross_count_30m > 4:
            assert sig.signal_type == SignalType.HOLD
            if i == 6:
                assert "Chop filter" in sig.reason

    # 2. HTF trend alignment blocks counter-trend BUY_CALL when ema_5m_trend == -1
    prev_bar = make_bar(make_et_dt(*d, 11, 0), open_=500.0, high=500.1, low=499.5, close=499.6, volume=1000.0, vwap=500.0)
    cur_bar = make_bar(make_et_dt(*d, 11, 1), open_=499.7, high=500.5, low=499.6, close=500.3, volume=3000.0, vwap=500.0)
    strat2 = VwapReclaimRejectionStrategy(StrategyConfig(min_bars_since_open=2, require_htf_trend_alignment=True))
    strat2.seed_snapshot(
        IndicatorSnapshot(
            bar=prev_bar,
            session_date=prev_bar.session_date,
            bar_index=20,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=1.0,
            avg_volume=1000.0,
            cum_volume=20_000.0,
            tod_rvol=1.0,
            ema_5m_trend=-1,
        )
    )
    blocked = strat2.evaluate(
        IndicatorSnapshot(
            bar=cur_bar,
            session_date=cur_bar.session_date,
            bar_index=21,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=1.0,  # rolling low
            avg_volume=1000.0,
            cum_volume=23_000.0,
            tod_rvol=2.5,  # TOD RVOL high -> satisfies TOD mode
            ema_5m_trend=-1,
        ),
        None,
    )
    assert blocked.signal_type == SignalType.HOLD

    # With ema_5m_trend == +1 and tod_rvol == 2.5 (even when rolling rvol=1.0), BUY_CALL fires
    allowed = strat2.evaluate(
        IndicatorSnapshot(
            bar=make_bar(make_et_dt(*d, 11, 2), open_=499.7, high=500.5, low=499.6, close=500.3, volume=3000.0, vwap=500.0),
            session_date=cur_bar.session_date,
            bar_index=22,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=1.0,
            avg_volume=1000.0,
            cum_volume=26_000.0,
            tod_rvol=2.5,
            ema_5m_trend=1,
        ),
        None,
    )
    assert allowed.signal_type == SignalType.BUY_CALL


def test_macro_blackout_windows_and_calendar_file_block_entries(tmp_path) -> None:
    import json

    cal_file = tmp_path / "macro.json"
    cal_file.write_text(
        json.dumps({"2026-05-11": [["13:55", "14:30"]]}),
        encoding="utf-8",
    )
    strat = VwapReclaimRejectionStrategy(
        StrategyConfig(
            min_bars_since_open=2,
            macro_blackout_windows_et=((time(10, 0), time(10, 10)),),
            macro_calendar_file=str(cal_file),
        )
    )
    b_prev = make_bar(make_et_dt(2026, 5, 11, 9, 59), open_=500.0, close=499.6, volume=1000.0, vwap=500.0)
    strat.seed_snapshot(
        IndicatorSnapshot(
            bar=b_prev,
            session_date=b_prev.session_date,
            bar_index=20,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=1.0,
            avg_volume=1000.0,
            cum_volume=20_000.0,
        )
    )
    # 10:05 ET is inside macro_blackout_windows_et
    b_win = make_bar(make_et_dt(2026, 5, 11, 10, 5), open_=499.7, close=500.4, volume=2500.0, vwap=500.0)
    sig_win = strat.evaluate(
        IndicatorSnapshot(
            bar=b_win,
            session_date=b_win.session_date,
            bar_index=21,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=2.5,
            avg_volume=1000.0,
            cum_volume=22_500.0,
        ),
        None,
    )
    assert sig_win.signal_type == SignalType.HOLD
    assert "Macro blackout" in sig_win.reason

    # 14:05 ET is inside macro_calendar_file for 2026-05-11
    b_cal_prev = make_bar(make_et_dt(2026, 5, 11, 14, 4), open_=500.0, close=499.6, volume=1000.0, vwap=500.0)
    strat.seed_snapshot(
        IndicatorSnapshot(
            bar=b_cal_prev,
            session_date=b_cal_prev.session_date,
            bar_index=50,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=1.0,
            avg_volume=1000.0,
            cum_volume=50_000.0,
        )
    )
    b_cal = make_bar(make_et_dt(2026, 5, 11, 14, 5), open_=499.7, close=500.4, volume=2500.0, vwap=500.0)
    sig_cal = strat.evaluate(
        IndicatorSnapshot(
            bar=b_cal,
            session_date=b_cal.session_date,
            bar_index=51,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=2.5,
            avg_volume=1000.0,
            cum_volume=52_500.0,
        ),
        None,
    )
    assert sig_cal.signal_type == SignalType.HOLD
    assert "Macro blackout" in sig_cal.reason


def test_atr_vwap_stop_buffer_prevents_hair_trigger_invalidation() -> None:
    strat = VwapReclaimRejectionStrategy(
        StrategyConfig(
            stop_loss_band_sigma=0.0,
            vwap_stop_atr_buffer=0.5,
        )
    )
    entry_t = make_et_dt(2026, 5, 11, 10, 0)
    pos = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=entry_t,
        current_price=1.95,
    )
    # atr_1m=1.0, buffer=0.5 -> stop at 499.50. Close=499.70 holds; close=499.40 exits.
    snap_hold = IndicatorSnapshot(
        bar=make_bar(entry_t + timedelta(minutes=1), close=499.70, vwap=500.0),
        session_date=entry_t.date(),
        bar_index=25,
        vwap=500.0,
        vwap_std=1.0,
        upper_1sigma=501.0,
        lower_1sigma=499.0,
        upper_2sigma=502.0,
        lower_2sigma=498.0,
        rvol=1.5,
        avg_volume=1000.0,
        cum_volume=25_000.0,
        atr_1m=1.0,
    )
    assert strat.evaluate(snap_hold, pos).signal_type == SignalType.HOLD

    snap_exit = IndicatorSnapshot(
        bar=make_bar(entry_t + timedelta(minutes=2), close=499.40, vwap=500.0),
        session_date=entry_t.date(),
        bar_index=26,
        vwap=500.0,
        vwap_std=1.0,
        upper_1sigma=501.0,
        lower_1sigma=499.0,
        upper_2sigma=502.0,
        lower_2sigma=498.0,
        rvol=1.5,
        avg_volume=1000.0,
        cum_volume=26_000.0,
        atr_1m=1.0,
    )
    sig_exit = strat.evaluate(snap_exit, pos)
    assert sig_exit.signal_type == SignalType.EXIT
    assert sig_exit.metadata["exit_type"] == "stop_loss"


def test_tod_rvol_falls_back_to_rolling_when_bucket_missing() -> None:
    strat = VwapReclaimRejectionStrategy(
        StrategyConfig(min_bars_since_open=2, rvol_threshold=1.5, rvol_mode="tod", require_htf_trend_alignment=False)
    )
    prev_b = make_bar(make_et_dt(2026, 5, 11, 10, 0), open_=500.0, close=499.5, volume=1000.0, vwap=500.0)
    strat.seed_snapshot(
        IndicatorSnapshot(
            bar=prev_b,
            session_date=prev_b.session_date,
            bar_index=10,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=1.0,
            avg_volume=1000.0,
            cum_volume=10_000.0,
            tod_rvol=None,
        )
    )
    cur_b = make_bar(make_et_dt(2026, 5, 11, 10, 1), open_=499.6, close=500.4, volume=2000.0, vwap=500.0)
    sig = strat.evaluate(
        IndicatorSnapshot(
            bar=cur_b,
            session_date=cur_b.session_date,
            bar_index=11,
            vwap=500.0,
            vwap_std=1.0,
            upper_1sigma=501.0,
            lower_1sigma=499.0,
            upper_2sigma=502.0,
            lower_2sigma=498.0,
            rvol=2.0,
            avg_volume=1000.0,
            cum_volume=12_000.0,
            tod_rvol=None,  # Missing TOD bucket -> falls back to rolling rvol=2.0
        ),
        None,
    )
    assert sig.signal_type == SignalType.BUY_CALL


def test_htf_trend_blocks_put_in_uptrend_and_allows_when_disabled() -> None:
    prev_b = make_bar(make_et_dt(2026, 5, 11, 11, 0), open_=500.0, close=500.4, volume=1000.0, vwap=500.0)
    cur_b = make_bar(make_et_dt(2026, 5, 11, 11, 1), open_=500.3, close=499.6, volume=2500.0, vwap=500.0)
    prev_snap = IndicatorSnapshot(
        bar=prev_b,
        session_date=prev_b.session_date,
        bar_index=30,
        vwap=500.0,
        vwap_std=1.0,
        upper_1sigma=501.0,
        lower_1sigma=499.0,
        upper_2sigma=502.0,
        lower_2sigma=498.0,
        rvol=1.0,
        avg_volume=1000.0,
        cum_volume=30_000.0,
        ema_5m_trend=1,
    )
    cur_snap = IndicatorSnapshot(
        bar=cur_b,
        session_date=cur_b.session_date,
        bar_index=31,
        vwap=500.0,
        vwap_std=1.0,
        upper_1sigma=501.0,
        lower_1sigma=499.0,
        upper_2sigma=502.0,
        lower_2sigma=498.0,
        rvol=2.5,
        avg_volume=1000.0,
        cum_volume=32_500.0,
        ema_5m_trend=1,
    )
    strat_aligned = VwapReclaimRejectionStrategy(StrategyConfig(min_bars_since_open=2, require_htf_trend_alignment=True))
    strat_aligned.seed_snapshot(prev_snap)
    assert strat_aligned.evaluate(cur_snap, None).signal_type == SignalType.HOLD

    strat_unfiltered = VwapReclaimRejectionStrategy(StrategyConfig(min_bars_since_open=2, require_htf_trend_alignment=False))
    strat_unfiltered.seed_snapshot(prev_snap)
    assert strat_unfiltered.evaluate(cur_snap, None).signal_type == SignalType.BUY_PUT


@pytest.mark.parametrize("invalid_mark", [-0.01, float("nan"), float("inf")])
def test_managed_position_invalid_mark_preserves_current_and_high_water_prices(invalid_mark) -> None:
    position = ManagedPosition(
        symbol="SPY260511C00500000",
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.00,
        entry_time=make_et_dt(2026, 5, 11, 10, 0),
    )
    position.update_mark(2.50)
    position.update_mark(2.25)

    with pytest.raises(ValueError, match="Mark price must be finite and non-negative"):
        position.update_mark(invalid_mark)

    assert position.current_price == 2.25
    assert position.high_water_mark_price == 2.50
