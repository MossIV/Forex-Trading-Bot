"""Unit tests for D-075 5-Macro Risk-Parity Trend signal engine and rebalance planner."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone

import pytest

from broker.alpaca_client import AlpacaAsset, AlpacaPosition, AlpacaQuote
from core.contracts import Candle, Timeframe
from risk.killswitch import KillDecision, KillState
from strategies.macro_risk_parity import (
    PRESETS,
    MacroRiskParityConfig,
    build_rebalance_plan,
    compute_target_allocation,
)


def _make_series(
    symbol: str,
    start: date,
    n_days: int,
    *,
    start_price: float = 100.0,
    daily_growth: float = 0.0005,
    osc: float = 0.002,
) -> list[Candle]:
    bars: list[Candle] = []
    px = start_price
    cur = start
    i = 0
    while len(bars) < n_days:
        if cur.weekday() < 5:
            step = daily_growth + (osc if (i % 2 == 0) else -osc)
            px = max(1.0, px * (1.0 + step))
            bars.append(Candle(
                symbol=symbol,
                timeframe=Timeframe.D1,
                open=px * 0.999,
                high=px * 1.002,
                low=px * 0.998,
                close=px,
                volume=100_000.0,
                timestamp=datetime(cur.year, cur.month, cur.day, 5, 0, tzinfo=timezone.utc),
            ))
            i += 1
        cur += timedelta(days=1)
    return bars


def _fixture_universe(n_days: int = 160) -> tuple[dict[str, list[Candle]], date]:
    start = date(2026, 1, 2)
    bars = {
        "BIL": _make_series("BIL", start, n_days, start_price=90.0, daily_growth=0.00015, osc=0.00005),
        "SHY": _make_series("SHY", start, n_days, start_price=80.0, daily_growth=0.00015, osc=0.0002),
        # Strong uptrends (both 63d and 126d > BIL)
        "SPY": _make_series("SPY", start, n_days, start_price=500.0, daily_growth=0.0012, osc=0.008),
        "GLD": _make_series("GLD", start, n_days, start_price=250.0, daily_growth=0.0015, osc=0.006),
        # Downtrends (below BIL -> inactive)
        "TLT": _make_series("TLT", start, n_days, start_price=100.0, daily_growth=-0.0008, osc=0.007),
        "DBC": _make_series("DBC", start, n_days, start_price=25.0, daily_growth=-0.0005, osc=0.009),
        "UUP": _make_series("UUP", start, n_days, start_price=28.0, daily_growth=-0.0002, osc=0.004),
    }
    as_of = bars["BIL"][-1].timestamp.date()
    return bars, as_of


class TestTargetAllocation:
    def test_exact_correlation_aware_risk_parity_and_cash_remainder(self):
        bars, as_of = _fixture_universe()
        cfg = PRESETS["m3"]
        alloc = compute_target_allocation(bars, as_of, cfg)

        assert alloc.halted_to_cash is False
        assert set(alloc.weights.keys()) == {"SPY", "GLD", "BIL"}
        assert sum(alloc.weights.values()) == pytest.approx(1.0, abs=1e-9)
        # GLD has lower vol (osc=0.006 vs SPY 0.008), so GLD must get higher weight than SPY
        assert alloc.weights["GLD"] > alloc.weights["SPY"]
        assert alloc.weights["GLD"] <= cfg.max_sleeve_weight + 1e-9

        # Cross-check exact formula for n=2 active sleeves
        diag = {d.symbol: d for d in alloc.diagnostics}
        per_sleeve_vol = cfg.target_vol / math.sqrt(2 + 2 * 1 * cfg.assumed_correlation)
        assert alloc.weights["SPY"] == pytest.approx(min(cfg.max_sleeve_weight, per_sleeve_vol / diag["SPY"].vol_ann))
        assert alloc.weights["GLD"] == pytest.approx(min(cfg.max_sleeve_weight, per_sleeve_vol / diag["GLD"].vol_ann))

    def test_strict_zero_lookahead(self):
        bars, as_of = _fixture_universe(150)
        cfg = PRESETS["m3"]
        base_alloc = compute_target_allocation(bars, as_of, cfg)

        # Append violent future crash bars strictly AFTER as_of
        mutated = {s: list(v) for s, v in bars.items()}
        nxt = as_of + timedelta(days=3)
        for sym in ("SPY", "GLD", "TLT"):
            mutated[sym].append(Candle(
                symbol=sym, timeframe=Timeframe.D1,
                open=10.0, high=10.0, low=1.0, close=1.0, volume=1e6,
                timestamp=datetime(nxt.year, nxt.month, nxt.day, 5, 0, tzinfo=timezone.utc),
            ))
        after_alloc = compute_target_allocation(mutated, as_of, cfg)
        assert after_alloc.weights == base_alloc.weights

    def test_deadband_holds_minor_drift_but_never_suppresses_exit(self):
        bars, as_of = _fixture_universe()
        cfg = PRESETS["m3"]  # deadband = 0.02
        base = compute_target_allocation(bars, as_of, cfg)
        spy_w = base.weights["SPY"]

        # Current portfolio has SPY within 1% of target, and TLT (now inactive!) at 15%
        cur = {"SPY": spy_w + 0.01, "TLT": 0.15, "BIL": 0.50}
        alloc = compute_target_allocation(bars, as_of, cfg, current_weights=cur)
        assert alloc.weights["SPY"] == pytest.approx(spy_w + 0.01)  # deadband held
        assert "TLT" not in alloc.weights                           # full exit NEVER suppressed!

    def test_kill_switch_halt_rotates_100pct_to_cash_etf(self):
        bars, as_of = _fixture_universe()
        cfg = PRESETS["m3"]
        kd = KillDecision(
            state=KillState.REDUCED, size_factor=0.50,
            allow_new_entries=False, flatten=False, reason="10% soft halt",
        )
        alloc = compute_target_allocation(
            bars, as_of, cfg, current_weights={"SPY": 0.25, "GLD": 0.25}, kill_decision=kd
        )
        assert alloc.halted_to_cash is True
        assert alloc.weights == {"BIL": pytest.approx(1.0)}

    def test_refuses_insufficient_or_stale_history(self):
        bars, as_of = _fixture_universe(100)  # < 127 required
        with pytest.raises(ValueError, match="need at least 127"):
            compute_target_allocation(bars, as_of, PRESETS["m3"])

        bars_ok, as_of_ok = _fixture_universe(150)
        with pytest.raises(ValueError, match="stale"):
            compute_target_allocation(bars_ok, as_of_ok + timedelta(days=10), PRESETS["m3"])


class TestRebalancePlanner:
    def test_sell_first_full_exit_uses_qty_and_buys_respect_buffer(self):
        bars, as_of = _fixture_universe()
        cfg = PRESETS["m3"]
        alloc = compute_target_allocation(bars, as_of, cfg)

        positions = {
            "TLT": AlpacaPosition("TLT", qty=3.5, market_value=300.0, avg_entry_price=85.0, current_price=85.71, unrealized_pl=2.5),
            "BIL": AlpacaPosition("BIL", qty=10.0, market_value=900.0, avg_entry_price=90.0, current_price=90.0, unrealized_pl=0.0),
        }
        prices = {"SPY": 500.0, "TLT": 85.71, "GLD": 250.0, "DBC": 25.0, "UUP": 28.0, "BIL": 90.0}
        plan = build_rebalance_plan(
            rebal_date=date(2026, 8, 17),
            budget_usd=1860.0,
            allocation=alloc,
            positions=positions,
            prices=prices,
            cfg=cfg,
        )
        # TLT must be a full exit using exact qty (3.5), not notional
        tlt_sells = [o for o in plan.sells if o.symbol == "TLT"]
        assert len(tlt_sells) == 1
        assert tlt_sells[0].qty == pytest.approx(3.5)
        assert tlt_sells[0].notional_usd is None
        assert tlt_sells[0].client_order_id == "mrp-m3-20260817-TLT-sell-v1"

        # SPY and GLD must appear in buys with notional_usd
        buy_syms = {o.symbol for o in plan.buys}
        assert {"SPY", "GLD"}.issubset(buy_syms)

    def test_spread_guard_defers_wide_buy_but_never_blocks_halt_exit(self):
        bars, as_of = _fixture_universe()
        cfg = PRESETS["m3"]
        alloc = compute_target_allocation(bars, as_of, cfg)
        now = datetime(2026, 8, 17, 14, 35, tzinfo=timezone.utc)
        quotes = {
            "SPY": AlpacaQuote("SPY", bid=499.0, ask=502.0, timestamp=now),  # ~60 bps > 25 bps guard!
            "GLD": AlpacaQuote("GLD", bid=249.98, ask=250.02, timestamp=now),  # 1.6 bps OK
            "BIL": AlpacaQuote("BIL", bid=89.99, ask=90.01, timestamp=now),    # 2.2 bps OK
        }
        prices = {s: q.mid for s, q in quotes.items()}
        plan = build_rebalance_plan(
            rebal_date=date(2026, 8, 17), budget_usd=1860.0,
            allocation=alloc, positions={}, prices=prices, cfg=cfg, quotes=quotes,
        )
        assert "SPY" not in {o.symbol for o in plan.buys}
        assert any("SPY" in s and "spread" in s for s in plan.skipped)
        assert "GLD" in {o.symbol for o in plan.buys}

        # Under KillSwitch halt, wide spread on SPY MUST NOT block exiting SPY!
        kd = KillDecision(KillState.REDUCED, 0.5, False, False, "10% halt")
        halt_alloc = compute_target_allocation(bars, as_of, cfg, kill_decision=kd)
        halt_plan = build_rebalance_plan(
            rebal_date=date(2026, 8, 17), budget_usd=1860.0,
            allocation=halt_alloc,
            positions={"SPY": AlpacaPosition("SPY", 1.0, 500.0, 500.0, 500.0, 0.0)},
            prices=prices, cfg=cfg, quotes=quotes,
        )
        assert [o.symbol for o in halt_plan.sells] == ["SPY"]

    def test_non_fractionable_asset_falls_back_to_whole_shares(self):
        bars, as_of = _fixture_universe()
        cfg = PRESETS["m3"]
        alloc = compute_target_allocation(bars, as_of, cfg)
        assets = {
            s: AlpacaAsset(s, "active", tradable=True, fractionable=(s != "GLD"), marginable=True)
            for s in cfg.all_symbols
        }
        prices = {"SPY": 500.0, "TLT": 85.0, "GLD": 200.0, "DBC": 25.0, "UUP": 28.0, "BIL": 90.0}
        plan = build_rebalance_plan(
            rebal_date=date(2026, 8, 17), budget_usd=2000.0,
            allocation=alloc, positions={}, prices=prices, cfg=cfg, assets=assets,
        )
        gld_buy = next(o for o in plan.buys if o.symbol == "GLD")
        assert gld_buy.notional_usd is None
        assert gld_buy.qty == float(int(gld_buy.qty))
        assert gld_buy.qty >= 1.0

    def test_production_signal_matches_d075_backtest_math(self):
        # Verify production `compute_target_allocation` reproduces the exact D-075 backtest
        # `realized_vol_ann` and `trailing_return` outputs on the same daily bar series.
        from scripts.swing_head_to_head_study import realized_vol_ann, trailing_return

        bars, as_of = _fixture_universe(160)
        cfg = PRESETS["m1"]  # SHY, 0% deadband
        alloc = compute_target_allocation(bars, as_of, cfg)
        diag = {d.symbol: d for d in alloc.diagnostics}

        for sym in cfg.all_symbols:
            closes = [b.close for b in bars[sym]]
            assert diag[sym].ret_fast == pytest.approx(trailing_return(closes, 63)[-1], abs=1e-12)
            assert diag[sym].ret_slow == pytest.approx(trailing_return(closes, 126)[-1], abs=1e-12)
            assert diag[sym].vol_ann == pytest.approx(realized_vol_ann(closes, 20)[-1], abs=1e-12)
