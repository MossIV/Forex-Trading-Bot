"""Unit tests for session-anchored VWAP, bands, RVOL, dedup, and timezone rules."""

from __future__ import annotations

import math
from datetime import datetime, time, timedelta

import pytest

from trading_1m.config import IndicatorConfig, SessionConfig
from trading_1m.indicators import SessionIndicatorEngine, build_tod_volume_profile
from trading_1m.models import BarData, ET_TZ

from conftest import make_bar, make_et_dt, utc_dt


def test_cumulative_session_vwap_and_bands_exact_math() -> None:
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=3, rvol_min_periods=2),
        SessionConfig(),
    )

    bars = [
        make_bar(make_et_dt(2026, 5, 11, 9, 30), volume=100.0, vwap=500.0),
        make_bar(make_et_dt(2026, 5, 11, 9, 31), volume=300.0, vwap=504.0),
        make_bar(make_et_dt(2026, 5, 11, 9, 32), volume=600.0, vwap=502.0),
    ]

    snapshots = [engine.update(b) for b in bars]
    assert all(s is not None for s in snapshots)

    # Bar 1: single point -> std = 0
    s1 = snapshots[0]
    assert s1 is not None
    assert s1.vwap == pytest.approx(500.0)
    assert s1.vwap_std == pytest.approx(0.0)
    assert s1.rvol is None

    # Bar 2: (100*500 + 300*504) / 400 = 503.0
    s2 = snapshots[1]
    assert s2 is not None
    assert s2.vwap == pytest.approx(503.0)
    expected_var2 = (100 * (500 - 503) ** 2 + 300 * (504 - 503) ** 2) / 400
    expected_std2 = math.sqrt(expected_var2)
    assert s2.vwap_std == pytest.approx(expected_std2)
    assert s2.upper_1sigma == pytest.approx(503.0 + expected_std2)
    assert s2.lower_2sigma == pytest.approx(503.0 - 2 * expected_std2)
    assert s2.rvol is None  # only 1 prior bar < rvol_min_periods=2

    # Bar 3: (100*500 + 300*504 + 600*502) / 1000 = 502.4
    s3 = snapshots[2]
    assert s3 is not None
    expected_vwap3 = (50_000.0 + 151_200.0 + 301_200.0) / 1000.0
    expected_var3 = (
        100 * (500 - expected_vwap3) ** 2
        + 300 * (504 - expected_vwap3) ** 2
        + 600 * (502 - expected_vwap3) ** 2
    ) / 1000.0
    expected_std3 = math.sqrt(expected_var3)
    assert s3.vwap == pytest.approx(expected_vwap3)
    assert s3.vwap_std == pytest.approx(expected_std3)
    assert s3.upper_2sigma == pytest.approx(expected_vwap3 + 2 * expected_std3)
    assert s3.lower_1sigma == pytest.approx(expected_vwap3 - expected_std3)
    # RVOL uses prior 2 bars: avg(100, 300) = 200 -> 600 / 200 = 3.0
    assert s3.avg_volume == pytest.approx(200.0)
    assert s3.rvol == pytest.approx(3.0)


def test_rvol_rolling_window_uses_only_prior_n_bars() -> None:
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=3, rvol_min_periods=3),
        SessionConfig(),
    )
    vols = [100.0, 200.0, 300.0, 600.0, 440.0]
    results = []
    for idx, v in enumerate(vols):
        snap = engine.update(make_bar(make_et_dt(2026, 5, 11, 9, 30 + idx), volume=v, vwap=500.0))
        assert snap is not None
        results.append(snap)

    assert results[0].rvol is None
    assert results[1].rvol is None
    assert results[2].rvol is None
    # Bar 3 (vol=600): prior 3 = [100, 200, 300], avg = 200 -> rvol = 3.0
    assert results[3].rvol == pytest.approx(3.0)
    # Bar 4 (vol=440): prior 3 = [200, 300, 600], avg = 1100/3 -> rvol = 440 / (1100/3) = 1.2
    assert results[4].rvol == pytest.approx(1.2)


def test_session_vwap_and_rvol_reset_strictly_at_0930_next_day() -> None:
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=2, rvol_min_periods=2),
        SessionConfig(),
    )

    # Day 1 bars around 500
    for i in range(3):
        snap = engine.update(
            make_bar(make_et_dt(2026, 5, 11, 9, 30 + i), volume=1000.0, vwap=500.0 + i)
        )
        assert snap is not None
    assert snap.bar_index == 3
    assert snap.rvol == pytest.approx(1.0)

    # Day 2 at 09:30 ET: accumulators and RVOL must reset completely
    day2 = engine.update(make_bar(make_et_dt(2026, 5, 12, 9, 30), volume=500.0, vwap=550.0))
    assert day2 is not None
    assert day2.session_date.isoformat() == "2026-05-12"
    assert day2.bar_index == 1
    assert day2.vwap == pytest.approx(550.0)
    assert day2.vwap_std == pytest.approx(0.0)
    assert day2.cum_volume == pytest.approx(500.0)
    assert day2.rvol is None


def test_premarket_and_afterhours_filtered_unless_enabled() -> None:
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=2, rvol_min_periods=1),
        SessionConfig(include_extended_hours=False),
    )

    assert engine.update(make_bar(make_et_dt(2026, 5, 11, 9, 29), vwap=490.0)) is None
    assert engine.update(make_bar(make_et_dt(2026, 5, 11, 16, 0), vwap=510.0)) is None
    assert engine.update(make_bar(make_et_dt(2026, 5, 11, 16, 5), vwap=512.0)) is None

    in_session = engine.update(make_bar(make_et_dt(2026, 5, 11, 9, 30), vwap=500.0))
    assert in_session is not None
    assert in_session.vwap == pytest.approx(500.0)


def test_dst_utc_normalization_est_vs_edt() -> None:
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=2, rvol_min_periods=1),
        SessionConfig(),
    )
    # Winter EST (UTC-5): 09:30 ET == 14:30 UTC; 14:29 UTC is pre-market (09:29 ET).
    assert engine.update(make_bar(utc_dt(2026, 1, 15, 14, 29), vwap=480.0)) is None
    est_open = engine.update(make_bar(utc_dt(2026, 1, 15, 14, 30), vwap=481.0))
    assert est_open is not None
    assert est_open.bar.timestamp.tzinfo == ET_TZ
    assert est_open.bar.timestamp.hour == 9 and est_open.bar.timestamp.minute == 30

    # Summer EDT (UTC-4): 09:30 ET == 13:30 UTC; 13:29 UTC is pre-market (09:29 ET).
    assert engine.update(make_bar(utc_dt(2026, 7, 15, 13, 29), vwap=520.0)) is None
    edt_open = engine.update(make_bar(utc_dt(2026, 7, 15, 13, 30), vwap=521.0))
    assert edt_open is not None
    assert edt_open.bar.timestamp.hour == 9 and edt_open.bar.timestamp.minute == 30


def test_duplicate_minute_bars_and_naive_timestamps_rejected() -> None:
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=2, rvol_min_periods=1),
        SessionConfig(),
    )

    with pytest.raises(ValueError, match="timezone-aware"):
        BarData(
            symbol="SPY",
            timestamp=datetime(2026, 5, 11, 9, 30),
            open=500.0,
            high=501.0,
            low=499.0,
            close=500.0,
            volume=1000.0,
        )

    t0 = make_et_dt(2026, 5, 11, 9, 30, 0)
    first = engine.update(make_bar(t0, volume=1000.0, vwap=500.0))
    assert first is not None

    # Recalculated update for the exact same minute (even with seconds=15) must be ignored.
    dup = engine.update(make_bar(t0 + timedelta(seconds=15), volume=2500.0, vwap=505.0))
    assert dup is None

    # Typical price fallback when bar.vwap is None
    t1 = make_et_dt(2026, 5, 11, 9, 31, 0)
    second = engine.update(
        make_bar(t1, open_=501.0, high=503.0, low=500.0, close=503.0, volume=1000.0, vwap=None)
    )
    assert second is not None
    typical = (503.0 + 500.0 + 503.0) / 3.0
    assert second.vwap == pytest.approx((500.0 + typical) / 2.0)


def test_extended_hours_isolated_from_0930_vwap_accumulator() -> None:
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=3, rvol_min_periods=1),
        SessionConfig(include_extended_hours=True),
    )

    # Pre-market bar at 09:00 ET with price 100
    pre = engine.update(make_bar(make_et_dt(2026, 5, 11, 9, 0), volume=500.0, vwap=100.0))
    assert pre is not None
    assert pre.vwap == pytest.approx(100.0)

    # Regular session open at 09:30 ET with price 110 -> must reset VWAP to 110.0, NOT 105.0
    rth_open = engine.update(make_bar(make_et_dt(2026, 5, 11, 9, 30), volume=500.0, vwap=110.0))
    assert rth_open is not None
    assert rth_open.bar_index == 1
    assert rth_open.vwap == pytest.approx(110.0)
    assert rth_open.cum_volume == pytest.approx(500.0)
    assert rth_open.rvol is None

    # Post-market bar at 16:05 ET must NOT mutate regular-session VWAP
    post = engine.update(make_bar(make_et_dt(2026, 5, 11, 16, 5), volume=1000.0, vwap=150.0))
    assert post is not None
    assert post.vwap == pytest.approx(110.0)
    assert post.cum_volume == pytest.approx(500.0)


def test_post_market_bar_before_rth_baseline_returns_none() -> None:
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=3, rvol_min_periods=1),
        SessionConfig(include_extended_hours=True),
    )
    # Startup after close with no RTH bars seen -> must NOT emit vwap=0.0
    assert engine.update(make_bar(make_et_dt(2026, 5, 11, 16, 5), volume=1000.0, vwap=500.0)) is None

    # Pre-market only (no RTH bars) followed by post-market -> must NOT emit pre-market VWAP as RTH baseline
    assert engine.update(make_bar(make_et_dt(2026, 5, 12, 9, 0), volume=500.0, vwap=490.0)) is not None
    assert engine.update(make_bar(make_et_dt(2026, 5, 12, 16, 5), volume=500.0, vwap=510.0)) is None


def test_build_tod_volume_profile_median_and_window_limits() -> None:
    bars: list[BarData] = []
    # 25 trading days; days 0..4 have 999_999 volume (should be dropped by max_days=20),
    # days 5..24 have volumes 100..290 -> median of [100, 110, ..., 290] at 09:30 is 195.0.
    for d in range(25):
        day = make_et_dt(2026, 4, 1, 9, 30) + timedelta(days=d)
        vol_930 = 999_999.0 if d < 5 else float(100 + (d - 5) * 10)
        bars.append(make_bar(day, volume=vol_930, vwap=500.0))
        if d < 2:
            # Only 2 days have 09:31 -> below min_days=3
            bars.append(make_bar(day + timedelta(minutes=1), volume=500.0, vwap=500.0))

    profile = build_tod_volume_profile(bars, min_days=3, max_days=20)
    assert time(9, 30) in profile
    assert profile[time(9, 30)] == pytest.approx(195.0)
    assert time(9, 31) not in profile

    engine = SessionIndicatorEngine()
    engine.set_tod_volume_profile(profile)
    assert engine.tod_volume_profile[time(9, 30)] == pytest.approx(195.0)
    engine.reset()
    # Session reset preserves multi-day TOD profile
    assert time(9, 30) in engine.tod_volume_profile


def test_extended_snapshot_tod_rvol_atr_slope_cross_count_and_ema_trend() -> None:
    engine = SessionIndicatorEngine(IndicatorConfig(rvol_window=5, rvol_min_periods=2), SessionConfig())
    engine.set_tod_volume_profile({time(9, 30): 1000.0, time(9, 31): 500.0})

    # Feed 15 oscillating bars for ATR(14), slope(10), and VWAP cross count
    snaps = []
    for i in range(15):
        ts = make_et_dt(2026, 5, 11, 9, 30) + timedelta(minutes=i)
        close = 500.5 if i % 2 == 0 else 499.5
        s = engine.update(
            make_bar(ts, open_=500.0, high=501.0, low=499.0, close=close, volume=2000.0 if i == 0 else 1000.0, vwap=500.0)
        )
        assert s is not None
        snaps.append(s)

    assert snaps[0].tod_rvol == pytest.approx(2.0)
    assert snaps[1].tod_rvol == pytest.approx(2.0)
    assert snaps[2].tod_rvol is None  # missing bucket falls back to None
    assert snaps[12].atr_1m is None
    assert snaps[13].atr_1m == pytest.approx(2.0)  # bar 14 (0-indexed 13)
    assert snaps[14].atr_1m == pytest.approx(2.0)
    assert snaps[9].vwap_slope is None
    assert snaps[10].vwap_slope == pytest.approx(0.0)
    assert snaps[14].vwap_cross_count_30m == 14

    # Feed rising bars across 25 5-minute intervals -> ema_5m_trend == +1
    trend_engine = SessionIndicatorEngine()
    last_snap = None
    for i in range(125):
        ts = make_et_dt(2026, 5, 11, 9, 30) + timedelta(minutes=i)
        px = 500.0 + i * 0.2
        last_snap = trend_engine.update(
            make_bar(ts, open_=px - 0.1, high=px + 0.1, low=px - 0.2, close=px, volume=1000.0, vwap=px)
        )
    assert last_snap is not None
    assert last_snap.ema_5m_trend == 1
    assert last_snap.vwap_slope is not None and last_snap.vwap_slope > 0.0


def test_ema_5m_trend_bearish_and_session_reset_clears_extended_state() -> None:
    engine = SessionIndicatorEngine()
    last_snap = None
    for i in range(125):
        ts = make_et_dt(2026, 5, 11, 9, 30) + timedelta(minutes=i)
        px = 520.0 - i * 0.2
        last_snap = engine.update(
            make_bar(ts, open_=px + 0.1, high=px + 0.2, low=px - 0.1, close=px, volume=1000.0, vwap=px)
        )
    assert last_snap is not None
    assert last_snap.ema_5m_trend == -1

    # Next day resets ATR, slope, cross count, and 5m EMA trend
    next_day = engine.update(make_bar(make_et_dt(2026, 5, 12, 9, 30), volume=1000.0, vwap=500.0))
    assert next_day is not None
    assert next_day.atr_1m is None
    assert next_day.vwap_slope is None
    assert next_day.ema_5m_trend == 0
    assert next_day.vwap_cross_count_30m == 0


def test_tod_volume_profile_empty_and_post_market_safety() -> None:
    assert build_tod_volume_profile([]) == {}
    engine = SessionIndicatorEngine(
        IndicatorConfig(rvol_window=3, rvol_min_periods=1),
        SessionConfig(include_extended_hours=True),
    )
    engine.set_tod_volume_profile({time(9, 30): 500.0})
    s1 = engine.update(make_bar(make_et_dt(2026, 5, 11, 9, 30), open_=500.0, high=501.0, low=499.0, close=500.5, volume=1000.0, vwap=500.0))
    assert s1 is not None and s1.tod_rvol == pytest.approx(2.0)
    post = engine.update(make_bar(make_et_dt(2026, 5, 11, 16, 5), volume=1000.0, vwap=505.0))
    assert post is not None and post.vwap == pytest.approx(500.0)


def test_vwap_cross_count_30m_ignores_exact_vwap_touches_and_slides_window() -> None:
    engine = SessionIndicatorEngine(IndicatorConfig(rvol_window=3, rvol_min_periods=1), SessionConfig())
    last_snap = None
    # First 5 bars cross VWAP 4 times; next 30 bars stay strictly above VWAP -> cross count slides back to 0.
    for i in range(35):
        ts = make_et_dt(2026, 5, 11, 9, 30) + timedelta(minutes=i)
        if i < 5:
            close = 500.5 if i % 2 == 0 else 499.5
        elif i == 5:
            close = 500.0  # exact touch does not add spurious flip
        else:
            close = 500.5
        last_snap = engine.update(make_bar(ts, open_=500.0, high=501.0, low=499.0, close=close, volume=1000.0, vwap=500.0))
    assert last_snap is not None
    assert last_snap.vwap_cross_count_30m == 0


def test_tod_volume_profile_groups_the_same_et_minute_across_dst() -> None:
    bars = [
        make_bar(utc_dt(2026, 3, 6, 14, 30), volume=100.0),  # 09:30 EST
        make_bar(utc_dt(2026, 3, 9, 13, 30), volume=300.0),  # 09:30 EDT
        make_bar(utc_dt(2026, 3, 9, 14, 30), volume=900.0),  # 10:30 EDT
    ]

    assert build_tod_volume_profile(bars, min_days=2) == {time(9, 30): 200.0}
