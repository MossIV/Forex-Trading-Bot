"""Carry: hold the side that pays.

The sign convention is the thing most likely to be wrong and the hardest to notice — a carry
strategy that trades the *charged* side instead of the *paid* side looks plausible, produces
trades, and loses exactly twice the spread. So it is asserted directly, from a record with known
swap values, in both directions.

The rest is ordinary: the better side wins when both pay, a pair that pays nothing is skipped,
and the stops are wide because carry is not a directional bet.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backtest.engine import BacktestConfig, run_backtest
from core.contracts import Candle, Direction, Timeframe
from costs.model import AccountPreset, CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from strategies.base import Strategy
from strategies.carry import CarryStrategy

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def record(symbol: str, swap_long: float, swap_short: float) -> dict:
    return {
        "symbolName": symbol, "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": symbol[:3], "commissionType": 1,
        "preciseTradingCommissionRate": 0, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0,
        "swapLong": swap_long, "swapShort": swap_short,
        "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    }


def model(symbol: str = "EURUSD", **swaps) -> CostModel:
    """A model with one symbol, whose swap sides are given as ``long=``/``short=``."""
    rec = record(symbol, swaps.get("long", -0.72), swaps.get("short", 0.17))
    return CostModel({symbol: SymbolCosts.from_symbol_record(rec)},
                     AccountPreset("t", "t", commission_per_lot_per_side=0.0,
                                   spread_pips={symbol: 1.0}),
                     FxRates("NZD", {"USD": 1.5}))


def bars(count: int) -> list[Candle]:
    return [Candle(symbol="EURUSD", timeframe=Timeframe.D1, open=1.1000,
                   high=1.1010, low=1.0990, close=1.1000, volume=100.0,
                   timestamp=START + timedelta(days=i)) for i in range(count)]


def signals_from(costs: CostModel, count: int = 30, **params) -> list:
    """Drive the strategy over ``count`` bars.

    The default is comfortably past the warm-up: ``get_required_history_length`` is
    ``atr_period + 2`` = 22, so a shorter series produces nothing and every assertion about
    signals would fail for the wrong reason.
    """
    params.setdefault("rebalance_days", 1)
    strategy = CarryStrategy(costs, symbols=["EURUSD"], timeframe=Timeframe.D1, params=params)
    series = bars(count)
    out = []
    for index in range(len(series)):
        out.extend(strategy.on_bar(series[index], series[: index + 1]))
    return out


class TestTheSignConvention:
    """Positive ``swapLong`` means the account **receives** — checked against the engine.

    The first version of the strategy negated the broker's values, so it held the *charged*
    side of every pair and lost ~2,800 NZD at a 168% drawdown. The test that was supposed to
    catch that asserted the same inverted reading, so it passed. Asserting a convention against
    the code that implements it proves nothing; it has to be asserted against the thing that
    settles it, which is the engine's own P&L arithmetic.
    """

    def test_the_convention_agrees_with_the_engine(self):
        """**The check that would have caught the inversion.**

        ``Trade.swap`` reads positive-is-money-out. So a pair whose ``swapLong`` is **positive**
        must produce a **negative** ``Trade.swap`` when held long — the account receives.
        """
        costs = model(long=0.71, short=-1.61)
        bars_ = bars(30)

        class AlwaysLong(Strategy):
            name = "always_long"

            def get_required_history_length(self) -> int:
                return 1

            def on_bar(self, candle, history):
                return [self.signal(symbol=candle.symbol, direction=Direction.LONG,
                                    strength=1.0, timestamp=candle.timestamp,
                                    suggested_sl=candle.close - 0.0100,
                                    suggested_tp=candle.close + 0.0300)]

        result = run_backtest({"EURUSD": bars_}, AlwaysLong(symbols=["EURUSD"],
                                                            timeframe=Timeframe.D1),
                              costs, BacktestConfig(initial_balance=1700.0, fixed_lots=0.01))
        assert result.trades
        trade = result.trades[0]
        assert trade.nights_held, "premise: the position was held overnight"
        assert trade.swap < 0, (
            "a POSITIVE swapLong must be money IN; the strategy read it as a charge and held "
            "the wrong side"
        )
        # And the strategy agrees with the engine.
        strategy = CarryStrategy(costs, symbols=["EURUSD"], timeframe=Timeframe.D1)
        paid_long, _ = strategy.carry_pips("EURUSD")
        assert paid_long > 0, "the strategy must call a positive swapLong 'paid'"

    def test_a_positive_swap_long_is_reported_as_paid(self):
        strategy = CarryStrategy(model(long=0.71, short=-1.61), symbols=["EURUSD"],
                                 timeframe=Timeframe.D1)
        paid_long, paid_short = strategy.carry_pips("EURUSD")
        assert paid_long == pytest.approx(0.71)
        assert paid_short == pytest.approx(-1.61)

    def test_it_goes_long_the_paid_long_side(self):
        found = signals_from(model(long=0.71, short=-1.61))
        assert found
        assert all(s.direction is Direction.LONG for s in found)

    def test_it_goes_short_the_paid_short_side(self):
        found = signals_from(model(long=-0.72, short=0.17))
        assert found
        assert all(s.direction is Direction.SHORT for s in found)

    def test_a_charged_side_is_never_taken(self):
        """Both sides charged: nothing pays, so there is nothing to hold."""
        assert signals_from(model(long=-0.72, short=-0.34)) == []

    def test_the_metadata_reports_the_carry(self):
        signal = signals_from(model(long=0.71))[0]
        assert signal.metadata["setup"] == "carry"
        assert signal.metadata["carry_pips_per_night"] == pytest.approx(0.71)
        assert signal.metadata["paid_long"] == pytest.approx(0.71)


class TestChoosingASide:
    def test_the_better_side_wins_when_both_pay(self):
        found = signals_from(model(long=0.10, short=0.90))
        assert found
        assert all(s.direction is Direction.SHORT for s in found), \
            "the short side pays 0.90 against the long's 0.10"

    def test_the_long_side_wins_when_it_pays_more(self):
        found = signals_from(model(long=0.90, short=0.10))
        assert found
        assert all(s.direction is Direction.LONG for s in found)

    def test_a_deadband_skips_a_marginal_pair(self):
        """AUDUSD's long side pays 0.01 — not carrying anything, and a spread to pay for it."""
        assert signals_from(model(long=0.01, short=-0.34), min_carry_pips=0.05) == []
        assert signals_from(model(long=0.01, short=-0.34), min_carry_pips=0.005), \
            "a lower deadband should let the marginal pair through"


class TestThePriceCap:
    """An ATR multiple is unbounded; a price is not."""

    def test_a_huge_atr_cannot_push_a_level_below_zero(self):
        """**How this surfaced.** AUDUSD in late 2008 sat near 0.60 with an ATR around 0.035,
        so 18×ATR is 0.63 — further than the price — and the target came out negative.

        `Signal` refuses a non-positive level, so the first run crashed rather than placing a
        nonsense order. Here the series is scaled so ATR is ~0.10 against a price of 0.60.
        """
        series = [
            Candle(symbol="AUDUSD", timeframe=Timeframe.D1, open=0.60, high=0.65, low=0.55,
                   close=0.60 + (0.02 if i % 2 else -0.02), volume=100.0,
                   timestamp=START + timedelta(days=i))
            for i in range(30)
        ]
        strategy = CarryStrategy(model("AUDUSD"), symbols=["AUDUSD"],
                                 timeframe=Timeframe.D1, params={"rebalance_days": 1})
        found = []
        for index in range(len(series)):
            found.extend(strategy.on_bar(series[index], series[: index + 1]))

        assert found, "the cap should keep the signal alive, not silently drop it"
        for signal in found:
            assert signal.suggested_sl > 0, "a stop at or below zero is a nonsense order"
            assert signal.suggested_tp > 0, "a target at or below zero is a nonsense order"

    def test_the_cap_preserves_the_reward_risk_ratio(self):
        """Both distances scale together, so the geometry survives the clamp."""
        series = [
            Candle(symbol="AUDUSD", timeframe=Timeframe.D1, open=0.60, high=0.65, low=0.55,
                   close=0.60 + (0.02 if i % 2 else -0.02), volume=100.0,
                   timestamp=START + timedelta(days=i))
            for i in range(30)
        ]
        strategy = CarryStrategy(model("AUDUSD"), symbols=["AUDUSD"],
                                 timeframe=Timeframe.D1,
                                 params={"rebalance_days": 1, "stop_atr": 6.0,
                                         "target_atr": 18.0})
        found = []
        for index in range(len(series)):
            found.extend(strategy.on_bar(series[index], series[: index + 1]))
        signal = found[0]
        entry = series[len(series) - 1].close
        # A LONG here: stop below, target above, and 3:1 preserved.
        stop_distance = abs(entry - signal.suggested_sl)
        target_distance = abs(signal.suggested_tp - entry)
        assert target_distance == pytest.approx(stop_distance * 3.0, rel=1e-6)

    def test_an_ordinary_atr_is_not_clamped(self):
        """The cap must not touch normal conditions — EURUSD with a small ATR is unaffected."""
        signal = signals_from(model())[0]
        entry = 1.1000
        stop_distance = abs(entry - signal.suggested_sl)
        # 6 ATR where ATR is ~0.001: far below the 0.55 cap.
        assert stop_distance < 0.5 * entry


class TestOrdinaryBehaviour:
    def test_warm_up_produces_nothing(self):
        strategy = CarryStrategy(model(), symbols=["EURUSD"], timeframe=Timeframe.D1,
                                 params={"rebalance_days": 1})
        series = bars(3)
        assert strategy.on_bar(series[0], series[:1]) == []

    def test_rebalance_reduces_how_often_it_speaks(self):
        every_bar = signals_from(model(), count=30)
        monthly = signals_from(model(), count=30, rebalance_days=10)
        assert 0 < len(monthly) < len(every_bar)

    def test_the_stop_is_wide_because_carry_is_not_directional(self):
        signal = signals_from(model())[0]
        entry = 1.1000
        stop_distance = abs(entry - signal.suggested_sl)
        target_distance = abs(signal.suggested_tp - entry)
        assert target_distance > stop_distance
        assert target_distance == pytest.approx(stop_distance * 3.0, rel=1e-6)

    def test_a_symbol_with_no_cost_record_is_skipped(self):
        """Not an error, and not a silent guess: no record means no carry to compute."""
        strategy = CarryStrategy(model(), symbols=["EURUSD"], timeframe=Timeframe.D1)
        assert strategy.carry_pips("GBPUSD") == (0.0, 0.0)

    def test_it_only_reads_the_window_it_declares(self):
        required = CarryStrategy(model(), symbols=["EURUSD"],
                                 timeframe=Timeframe.D1).get_required_history_length()
        series = bars(40)
        full = signals_from(model(), count=40)
        bounded = []
        strategy = CarryStrategy(model(), symbols=["EURUSD"], timeframe=Timeframe.D1,
                                 params={"rebalance_days": 1})
        for index in range(len(series)):
            low = max(0, index + 1 - required)
            bounded.extend(strategy.on_bar(series[index], series[low: index + 1]))
        assert [(s.direction, s.timestamp) for s in full] == \
               [(s.direction, s.timestamp) for s in bounded]
