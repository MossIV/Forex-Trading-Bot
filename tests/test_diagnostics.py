"""Tests for validation/diagnostics.py — every KPI checked against hand-computed math."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backtest.engine import Trade
from core.contracts import Candle, Direction, Timeframe
from costs.model import CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from validation.diagnostics import (
    compute_portfolio_diagnostics,
    compute_trade_diagnostics,
    effective_number_of_bets,
    signal_edge_profile,
)

UTC = timezone.utc


def _eurusd_costs() -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": "EUR", "commissionType": 1, "preciseTradingCommissionRate": 0,
        "swapCalculationType": 0, "swapLong": -0.5, "swapShort": 0.1,
        "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    })


def _model() -> CostModel:
    return CostModel(
        {"EURUSD": _eurusd_costs()},
        "ecn_standard",
        FxRates("NZD", {"USD": 1.0}),   # 1:1 USD=NZD so hand arithmetic stays exact
        spread_override={"EURUSD": 1.0},
    )


def _bars(prices: list[tuple[float, float, float]], start: datetime | None = None) -> list[Candle]:
    """Build D1 candles from ``(close, high, low)`` tuples."""
    t0 = start or datetime(2025, 1, 1, tzinfo=UTC)
    out = []
    for i, (c, h, l) in enumerate(prices):
        out.append(Candle(
            symbol="EURUSD", timeframe=Timeframe.D1,
            open=c, high=h, low=l, close=c, volume=100.0,
            timestamp=t0 + timedelta(days=i),
        ))
    return out


class TestTradeDiagnostics:
    def test_r_multiples_use_initial_stop_even_when_trailing_moved_stop_mid(self):
        """When trailing stop moves stop_mid near entry, initial_stop_mid keeps 1R honest."""
        m = _model()
        t0 = datetime(2025, 1, 1, tzinfo=UTC)
        # 0.01 lot EURUSD = 1,000 units; entry 1.1000, initial stop 1.0900 -> 1R = 10.00 NZD.
        # Bar 1 spikes high to 1.1300 (MFE = +30 = 3R), dips low to 1.0950 (MAE = 5 = 0.5R).
        # Exit at 1.1200 -> gross +20, spread 1, swap 1 -> net +18 (1.8R, capture = 18/30 = 0.6).
        bars = _bars([
            (1.1000, 1.1010, 1.0990),
            (1.1150, 1.1300, 1.0950),
            (1.1200, 1.1210, 1.1100),
        ], start=t0)
        trade = Trade(
            symbol="EURUSD", strategy_id="t", direction=Direction.LONG, lots=0.01,
            entry_time=bars[0].timestamp, entry_mid=1.1000, entry_fill=1.10005,
            exit_time=bars[2].timestamp, exit_mid=1.1200, exit_fill=1.11995,
            stop_mid=1.1150,                 # moved by trailing stop!
            target_mid=1.2000, exit_reason="trailing_stop", nights_held=[0, 1],
            gross=20.0, spread=1.0, commission=0.0, swap=1.0, net=18.0,
            initial_stop_mid=1.0900,         # original 1R stop = 10 NZD
        )
        d = compute_trade_diagnostics([trade], {"EURUSD": bars}, m)
        assert d.trades == 1
        assert d.win_rate == pytest.approx(1.0)
        assert d.gross_expectancy_r == pytest.approx(2.0)
        assert d.net_expectancy_r == pytest.approx(1.8)
        assert d.cost_per_trade_r == pytest.approx(0.2)
        assert d.avg_mfe_r == pytest.approx(3.0)
        assert d.avg_mae_r == pytest.approx(0.5)
        assert d.edge_ratio == pytest.approx(6.0)
        assert d.median_capture_efficiency == pytest.approx(0.6)
        assert d.median_hold_days == pytest.approx(2.0)
        assert d.long_trades == 1 and d.short_trades == 0


class TestPortfolioDiagnosticsMTM:
    def test_mtm_drawdown_catches_unrealized_dip_that_closed_dd_misses(self):
        """A trade that dips -10% unrealized mid-hold and closes +5% has 0% closed DD
        but 10% true MTM drawdown — the exact blind spot measured on Carry."""
        m = _model()
        t0 = datetime(2025, 1, 1, tzinfo=UTC)
        # 0.10 lot EURUSD = 10,000 units; balance = 1,000.
        # Entry at 1.1000 -> dips to close 1.0900 (low 1.0880) -> recovers & exits at 1.1050 (+50).
        # Unrealized close dip = -0.0100 * 10,000 = -100 (-10.0% MTM close DD).
        # Unrealized intrabar low dip = -0.0120 * 10,000 = -120 (-12.0% MTM worst DD).
        bars = _bars([
            (1.1000, 1.1010, 1.0990),
            (1.0900, 1.0950, 1.0880),
            (1.1050, 1.1060, 1.1000),
            (1.1050, 1.1060, 1.1040),   # flat after close
        ], start=t0)
        trade = Trade(
            symbol="EURUSD", strategy_id="c", direction=Direction.LONG, lots=0.10,
            entry_time=bars[0].timestamp, entry_mid=1.1000, entry_fill=1.10005,
            exit_time=bars[2].timestamp, exit_mid=1.1050, exit_fill=1.10495,
            stop_mid=1.0500, target_mid=1.2000, exit_reason="reverse", nights_held=[0, 1],
            gross=50.0, spread=0.0, commission=0.0, swap=0.0, net=50.0,
            initial_stop_mid=1.0500,
        )
        p = compute_portfolio_diagnostics([trade], {"EURUSD": bars}, m, initial_balance=1000.0)
        assert p.closed_max_drawdown == pytest.approx(0.0)
        assert p.mtm_close_max_drawdown == pytest.approx(0.10)
        assert p.mtm_worst_max_drawdown == pytest.approx(0.12)
        assert p.time_in_market_pct == pytest.approx(2 / 4)   # open on bars 0, 1; closed at bar 2
        assert p.ulcer_index > 0.0

    def test_active_window_pct_flags_early_freeze(self):
        """A trade that stops after 10 days of a 100-day window reports active_window_pct ~ 10%."""
        m = _model()
        t0 = datetime(2025, 1, 1, tzinfo=UTC)
        bars = _bars([(1.1000, 1.1010, 1.0990)] * 101, start=t0)
        trade = Trade(
            symbol="EURUSD", strategy_id="x", direction=Direction.LONG, lots=0.01,
            entry_time=bars[0].timestamp, entry_mid=1.1000, entry_fill=1.1000,
            exit_time=bars[10].timestamp, exit_mid=1.0900, exit_fill=1.0900,
            stop_mid=1.0900, target_mid=1.1200, exit_reason="stop", nights_held=[],
            gross=-10.0, spread=0.0, commission=0.0, swap=0.0, net=-10.0,
            initial_stop_mid=1.0900,
        )
        p = compute_portfolio_diagnostics([trade], {"EURUSD": bars}, m, initial_balance=1000.0)
        assert p.active_window_pct == pytest.approx(0.10, abs=0.01)


class TestDiversificationAndSignalScan:
    def test_effective_number_of_bets(self):
        # 4 completely independent assets -> ENB = 4.0
        assert effective_number_of_bets(["A", "B", "C", "D"], {}) == pytest.approx(4.0)
        # 2 perfectly correlated assets -> 4 / (2 + 2*1) = 1.0
        assert effective_number_of_bets(["A", "B"], {("A", "B"): 1.0}) == pytest.approx(1.0)
        # Anti-correlated (-1.0) uses |r| conservatively -> 1.0
        assert effective_number_of_bets(["A", "B"], {("A", "B"): -1.0}) == pytest.approx(1.0)
        # 2 assets at corr 0.5 -> 4 / (2 + 1) = 1.333...
        assert effective_number_of_bets(["A", "B"], {("A", "B"): 0.5}) == pytest.approx(4.0 / 3.0)

    def test_signal_edge_profile_detects_trending_vs_flat_series(self):
        # Monotonic uptrend -> long entries have E-Ratio >> 1 and positive gross/net ATR.
        t0 = datetime(2025, 1, 1, tzinfo=UTC)
        bars = _bars(
            [(1.0000 + 0.0020 * i, 1.0005 + 0.0020 * i, 0.9998 + 0.0020 * i) for i in range(60)],
            start=t0,
        )
        entries = [(i, +1) for i in range(25, 50, 3)]
        prof = signal_edge_profile(bars, entries, _eurusd_costs(), spread_pips=1.0,
                                   horizons=[3], include_swap=False)
        assert len(prof) == 1
        h = prof[0]
        assert h.observations == len(entries)
        assert h.edge_ratio > 2.0
        assert h.gross_atr > 0.0
        assert h.net_atr < h.gross_atr
