"""Risk-based sizing, wired into the backtester.

The property that matters is the one ``FixedLotSizing`` does not have: **the size depends on
equity.** With a flat lot every trade risks a different amount whenever stops differ in
distance, so the drawdown is a consequence of the largest stop rather than of a risk decision —
and "re-run at 0.20x" is a rescaling rather than new evidence, because the trades come out
identical and only the denominator changes.

These tests pin the properties that make risk sizing a *different experiment*: size scales with
equity, size falls as the stop widens, the lot step is respected, and a refused size is zero.
"""

from __future__ import annotations

import pytest

from core.contracts import Candle, Direction, Signal, Timeframe
from costs.model import FxRates
from costs.symbol_costs import SymbolCosts
from risk.sizing import RiskBudget, risk_budget_sizing, size_position


def costs(symbol: str = "EURUSD") -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": symbol, "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": symbol[:3], "commissionType": 1,
        "preciseTradingCommissionRate": 0, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0, "swapLong": 0.0, "swapShort": 0.0,
        "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    })


def candle(close: float = 1.1000) -> Candle:
    from datetime import datetime, timezone
    return Candle(symbol="EURUSD", timeframe=Timeframe.D1, open=close, high=close + 0.001,
                  low=close - 0.001, close=close, volume=100.0,
                  timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc))


def signal_with_stop(stop: float) -> Signal:
    from datetime import datetime, timezone
    return Signal(symbol="EURUSD", direction=Direction.LONG, strength=1.0,
                  timeframe=Timeframe.D1, strategy_id="t",
                  timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
                  suggested_sl=stop, suggested_tp=1.2000)


class TestTheEquityDependence:
    def test_size_grows_with_equity(self):
        """**The difference from FixedLotSizing.** A bigger account takes a bigger position."""
        sizing = risk_budget_sizing(RiskBudget(risk_fraction=0.01))
        small = sizing(signal_with_stop(1.0900), candle(), costs(), 50_000.0)
        large = sizing(signal_with_stop(1.0900), candle(), costs(), 500_000.0)
        assert large > small > 0, "risk sizing must scale with the account"

    def test_a_small_account_is_refused_rather_than_oversized(self):
        """The floor bites on a small balance, and refusing is the right answer.

        A 100-pip stop at 0.5% risk of 1,000 NZD implies 0.0005 lots — below the broker's
        0.01 minimum. Rounding *up* to the floor would risk 20x the budget, so the risk layer
        refuses instead. This is why a 1,700 account cannot run wide-stop strategies at all.
        """
        sizing = risk_budget_sizing(RiskBudget(risk_fraction=0.005))
        assert sizing(signal_with_stop(1.0900), candle(), costs(), 1_000.0) == 0.0

    def test_fixed_sizing_ignores_equity_entirely(self):
        """Pinned so the contrast is explicit: this is WHY a flat lot cannot be rescaled."""
        from backtest.engine import FixedLotSizing

        sizing = FixedLotSizing(0.01)
        assert sizing(signal_with_stop(1.0900), candle(), costs(), 1_000.0) == 0.01
        assert sizing(signal_with_stop(1.0900), candle(), costs(), 100_000.0) == 0.01

    def test_size_falls_as_the_stop_widens(self):
        """A wider stop risks more per lot, so fewer lots carry the same risk."""
        sizing = risk_budget_sizing(RiskBudget(risk_fraction=0.01))
        tight = sizing(signal_with_stop(1.0980), candle(), costs(), 100_000.0)
        wide = sizing(signal_with_stop(1.0800), candle(), costs(), 100_000.0)
        assert tight > wide


class TestTheBudget:
    def test_the_risk_is_the_fraction_asked_for(self):
        budget = RiskBudget(risk_fraction=0.005)
        decision = size_position(equity=100_000.0, entry_price=1.1000, stop_price=1.0900,
                                 costs=costs(), budget=budget)
        assert decision.approved
        # 0.5% of 100,000 = 500, and the rounding to a 0.01 step moves it slightly.
        assert decision.risk_amount == pytest.approx(500.0, rel=0.05)

    def test_the_lot_step_is_respected(self):
        sizing = risk_budget_sizing(RiskBudget(risk_fraction=0.01, lot_step=0.01))
        lots = sizing(signal_with_stop(1.0900), candle(), costs(), 50_000.0)
        assert lots == pytest.approx(round(lots / 0.01) * 0.01, rel=1e-9)

    def test_the_minimum_lot_is_respected(self):
        """A tiny account cannot size below the broker's floor — it rounds UP to it."""
        sizing = risk_budget_sizing(RiskBudget(risk_fraction=0.005, min_lots=0.01))
        lots = sizing(signal_with_stop(1.0900), candle(), costs(), 10.0)
        assert lots in (0.0, 0.01), "either refused or at the floor, never below it"

    def test_the_maximum_lot_is_respected(self):
        sizing = risk_budget_sizing(RiskBudget(risk_fraction=0.05, max_lots=0.50))
        lots = sizing(signal_with_stop(1.0900), candle(), costs(), 100_000_000.0)
        assert lots <= 0.50

    def test_a_refused_size_is_zero_not_an_exception(self):
        """Zero lots is the engine's "do not trade", the same convention used everywhere."""
        sizing = risk_budget_sizing()
        assert sizing(signal_with_stop(1.1000), candle(), costs(), 10_000.0) == 0.0, \
            "a zero-distance stop must refuse rather than divide by zero"


class TestTheCurrencyConversion:
    def test_without_fx_a_jpy_pair_is_mispriced(self):
        """The reason `fx` is passed at all: quote and account currencies differ."""
        jpy = costs("USDJPY")
        without = size_position(equity=100_000.0, entry_price=150.0, stop_price=149.0,
                                costs=jpy, account_rate=1.0, budget=RiskBudget())
        with_rate = size_position(equity=100_000.0, entry_price=150.0, stop_price=149.0,
                                  costs=jpy, account_rate=0.0106, budget=RiskBudget())
        assert without.lots != with_rate.lots, \
            "the account rate must change the answer, or the conversion is doing nothing"

    def test_the_adapter_passes_the_rate_through(self):
        fx = FxRates("NZD", {"USD": 0.60, "JPY": 0.0064})
        sizing = risk_budget_sizing(RiskBudget(risk_fraction=0.01), fx=fx)
        lots = sizing(signal_with_stop(1.0900), candle(), costs(), 100_000.0)
        assert lots > 0

    def test_an_invalid_risk_fraction_is_refused_at_construction(self):
        with pytest.raises(ValueError):
            RiskBudget(risk_fraction=0.5)      # 50% of equity on one trade
        with pytest.raises(ValueError):
            RiskBudget(risk_fraction=0.0)


class TestPerSymbolBrokerLotBounds:
    def test_index_cfd_enforces_0_10_lot_minimum_and_step(self):
        """BlackBull SPX500 has lotSize=100, minVolume=10, stepVolume=10 -> 0.10 min & step."""
        spx = SymbolCosts.from_symbol_record({
            "symbolName": "SPX500", "baseAsset": "SPX500", "quoteAsset": "USD",
            "digits": 2, "pipPosition": 1, "lotSize": 100, "minVolume": 10,
            "stepVolume": 10, "maxVolume": 10000, "measurementUnits": "Index",
            "commissionType": 1, "preciseTradingCommissionRate": 0,
            "swapCalculationType": 1, "swapLong": -6.45, "swapShort": 1.45,
            "swapRollover3Days": 5, "swapTime": 1320, "swapPeriod": 24,
            "chargeSwapAtWeekends": False,
        })
        # Equity 3,400 NZD, 0.5% risk = 17.00 NZD.
        # Stop = 50 pts x 1 unit/lot x 1.80 NZD/USD = 90.0 NZD/lot -> raw = 0.1889 lots -> 0.10 lots.
        ok = size_position(
            equity=3400.0, entry_price=6950.0, stop_price=6900.0,
            costs=spx, account_rate=1.80, budget=RiskBudget(risk_fraction=0.005),
        )
        assert ok.approved
        assert ok.lots == pytest.approx(0.10)

        # Wide stop = 200 pts -> 360 NZD/lot -> raw = 0.0472 lots < 0.10 min -> REFUSED
        # (even though 0.0472 >= FX's 0.01 minimum!).
        refused = size_position(
            equity=3400.0, entry_price=6950.0, stop_price=6750.0,
            costs=spx, account_rate=1.80, budget=RiskBudget(risk_fraction=0.005),
        )
        assert not refused.approved

        # Exact decimal multiple 0.30 lots (IEEE-754: 0.3 / 0.1 == 2.9999999999999996) must
        # not lose a whole step to binary float representation noise.
        exact = size_position(
            equity=6000.0, entry_price=6950.0, stop_price=6850.0,
            costs=spx, account_rate=1.0, budget=RiskBudget(risk_fraction=0.005),
        )
        assert exact.approved
        assert exact.lots == pytest.approx(0.30)
