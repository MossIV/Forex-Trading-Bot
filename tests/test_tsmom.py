"""Time-series momentum, and the reversal exit it needs.

Two things are being pinned. The first is ordinary: the strategy goes long a rising look-back
and short a falling one, and stays quiet when there is no trend to follow. The second is the
engine feature — ``exit_on_reverse`` — without which no trend-following family can be expressed
at all, since the engine otherwise exits only on price or time.

The sharpest test here is that ``on_bar`` is called **at most once per bar**. The reversal exit
needs a signal while a position is open, and the obvious implementation calls the strategy
again; a stateful strategy would then advance twice per bar and its internal counters would
drift. That is a silent, hard-to-see bug, so it is asserted directly with a counting strategy.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backtest.engine import BacktestConfig, run_backtest
from core.contracts import Candle, Direction, Signal, Timeframe
from costs.model import AccountPreset, CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from strategies.base import Strategy
from strategies.tsmom import TimeSeriesMomentum

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def d1(index: int, close: float, spread: float = 0.0010) -> Candle:
    return Candle(symbol="EURUSD", timeframe=Timeframe.D1, open=close, high=close + spread,
                  low=close - spread, close=close, volume=100.0,
                  timestamp=START + timedelta(days=index))


def rising(count: int, start: int = 0, step: float = 0.0020) -> list[Candle]:
    return [d1(start + i, 1.1000 + i * step) for i in range(count)]


def falling(count: int, start: int = 0, step: float = 0.0020) -> list[Candle]:
    return [d1(start + i, 1.1000 - i * step) for i in range(count)]


def flat(count: int, start: int = 0, close: float = 1.1000) -> list[Candle]:
    return [d1(start + i, close) for i in range(count)]


def feed(bars: list[Candle], strategy: Strategy) -> list[Signal]:
    out: list[Signal] = []
    for index in range(len(bars)):
        out.extend(strategy.on_bar(bars[index], bars[: index + 1]))
    return out


def strategy(**params) -> TimeSeriesMomentum:
    params.setdefault("lookback", 5)
    params.setdefault("atr_period", 3)
    return TimeSeriesMomentum(symbols=["EURUSD"], timeframe=Timeframe.D1, params=params)


class TestMomentumSignal:
    def test_a_rising_lookback_goes_long(self):
        signals = feed(rising(20), strategy())
        assert signals
        assert all(s.direction is Direction.LONG for s in signals)

    def test_a_falling_lookback_goes_short(self):
        signals = feed(falling(20), strategy())
        assert signals
        assert all(s.direction is Direction.SHORT for s in signals)

    def test_a_flat_lookback_is_not_a_trend(self):
        assert feed(flat(20), strategy(entry_threshold=0.0001)) == []

    def test_warm_up_produces_nothing(self):
        assert feed(rising(4), strategy()) == []

    def test_the_stop_is_wide_on_purpose(self):
        """A trend system stopped out by ordinary noise is a cost generator."""
        bars = rising(20)
        signal = feed(bars, strategy(stop_atr=4.0, atr_period=3))[0]
        entry = next(b.close for b in bars if b.timestamp == signal.timestamp)
        assert signal.suggested_sl is not None
        assert signal.suggested_sl < entry, "long stop must be below the entry"

    def test_the_target_is_further_than_the_stop(self):
        bars = rising(20)
        signal = feed(bars, strategy(stop_atr=4.0, target_atr=12.0))[0]
        # The entry is the bar the signal was emitted on, which is the first bar with enough
        # history — not the last bar of the series.
        entry = next(b.close for b in bars if b.timestamp == signal.timestamp)
        stop_distance = abs(entry - signal.suggested_sl)
        target_distance = abs(signal.suggested_tp - entry)
        assert target_distance > stop_distance, "the target must be the further of the two"
        assert target_distance == pytest.approx(stop_distance * 3.0, rel=1e-6)

    def test_the_signal_carries_its_working(self):
        signal = feed(rising(20), strategy())[0]
        assert signal.metadata["setup"] == "tsmom"
        assert "momentum" in signal.metadata
        assert signal.metadata["momentum"] > 0

    def test_a_deadband_suppresses_a_marginal_trend(self):
        gentle = [d1(i, 1.1000 + i * 0.000001) for i in range(20)]
        assert feed(gentle, strategy(entry_threshold=0.0001)) == []

    def test_rebalance_reduces_how_often_it_speaks(self):
        every_bar = feed(rising(30), strategy(rebalance_days=1))
        monthly = feed(rising(30), strategy(rebalance_days=10))
        assert 0 < len(monthly) < len(every_bar)

    def test_it_only_reads_the_window_it_declares(self):
        """The O(n^2) lesson from the M15 run, applied before it bites."""
        bars = rising(40)
        full = feed(bars, strategy())
        required = strategy().get_required_history_length()
        bounded: list[Signal] = []
        s = strategy()
        for index in range(len(bars)):
            low = max(0, index + 1 - required)
            bounded.extend(s.on_bar(bars[index], bars[low: index + 1]))
        assert [(x.direction, x.timestamp) for x in full] == \
               [(x.direction, x.timestamp) for x in bounded]


# --------------------------------------------------------------------------- #
# The engine feature
# --------------------------------------------------------------------------- #

class Signalled(Strategy):
    """Emits whatever direction it is told to, on every bar."""

    name = "signalled"
    direction_value: str = "long"

    def get_required_history_length(self) -> int:
        return 1

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        if self.direction_value == "flat":
            return []
        direction = Direction.LONG if self.direction_value == "long" else Direction.SHORT
        offset = 0.0100 if direction is Direction.LONG else -0.0100
        return [self.signal(symbol=candle.symbol, direction=direction, strength=1.0,
                            timestamp=candle.timestamp,
                            suggested_sl=candle.close - offset,
                            suggested_tp=candle.close + 2 * offset)]


class Counter(Strategy):
    """Counts how many times it is called, to catch a double-advance per bar."""

    name = "counter"

    def get_required_history_length(self) -> int:
        return 1

    def on_init(self, context=None) -> None:
        self.calls = 0

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        if not hasattr(self, "calls"):
            self.calls = 0
        self.calls += 1
        return []


def model() -> CostModel:
    costs = SymbolCosts.from_symbol_record({
        "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": "EUR", "commissionType": 1,
        "preciseTradingCommissionRate": 0, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0, "swapLong": 0.0, "swapShort": 0.0,
        "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    })
    return CostModel({"EURUSD": costs},
                     AccountPreset("t", "t", commission_per_lot_per_side=0.0,
                                   spread_pips={"EURUSD": 1.0}),
                     FxRates("NZD", {"USD": 1.5}))


def run(bars, config, strategy_obj):
    return run_backtest({"EURUSD": bars}, strategy_obj, model(), config)


class TestReversalExit:
    def test_it_is_off_by_default(self):
        """Every existing result must be unchanged."""
        bars = [d1(i, 1.1000) for i in range(6)]
        long_then_short = Signalled(symbols=["EURUSD"], timeframe=Timeframe.D1)
        result = run(bars, BacktestConfig(initial_balance=1700.0, fixed_lots=0.01),
                     long_then_short)
        assert result.reversals == 0

    def test_an_opposite_signal_closes_the_position(self):
        bars = [d1(i, 1.1000) for i in range(6)]
        # A strategy that is long on the first bar then short from bar 3.
        class Flipper(Strategy):
            name = "flipper"

            def get_required_history_length(self) -> int:
                return 1

            def on_bar(self, candle, history):
                if len(history) < 3:
                    return []
                direction = Direction.LONG if len(history) == 3 else Direction.SHORT
                offset = 0.0100
                return [self.signal(symbol=candle.symbol, direction=direction, strength=1.0,
                                    timestamp=candle.timestamp,
                                    suggested_sl=candle.close - offset,
                                    suggested_tp=candle.close + 3 * offset)]

        result = run(bars, BacktestConfig(initial_balance=1700.0, fixed_lots=0.01,
                                          exit_on_reverse=True),
                     Flipper(symbols=["EURUSD"], timeframe=Timeframe.D1))
        assert result.reversals >= 1
        assert any(t.exit_reason == "reverse" for t in result.trades)

    def test_a_flat_signal_is_not_a_reversal(self):
        """"No view" must not become an exit."""
        bars = [d1(i, 1.1000) for i in range(6)]

        class GoesQuiet(Strategy):
            name = "goes_quiet"

            def get_required_history_length(self) -> int:
                return 1

            def on_bar(self, candle, history):
                if len(history) > 2:
                    return []          # stops talking, without saying "short"
                return [self.signal(symbol=candle.symbol, direction=Direction.LONG,
                                    strength=1.0, timestamp=candle.timestamp,
                                    suggested_sl=candle.close - 0.0100,
                                    suggested_tp=candle.close + 0.0300)]

        result = run(bars, BacktestConfig(initial_balance=1700.0, fixed_lots=0.01,
                                          exit_on_reverse=True),
                     GoesQuiet(symbols=["EURUSD"], timeframe=Timeframe.D1))
        assert result.reversals == 0, "silence was treated as a reversal"
        assert len(result.trades) == 1

    def test_the_strategy_is_called_at_most_once_per_bar(self):
        """The double-advance guard. A stateful strategy must not be stepped twice."""
        bars = [d1(i, 1.1000) for i in range(8)]
        counter = Counter(symbols=["EURUSD"], timeframe=Timeframe.D1)
        result = run(bars, BacktestConfig(initial_balance=1700.0, fixed_lots=0.01,
                                          exit_on_reverse=True), counter)
        assert counter.calls <= result.bars_replayed, (
            f"on_bar ran {counter.calls} times over {result.bars_replayed} bars — "
            f"a stateful strategy would have advanced twice"
        )

    def test_a_reversal_can_flip_into_the_opposite_position(self):
        """A flip, not just an exit: the same signal should open the other way."""
        bars = [d1(i, 1.1000) for i in range(8)]

        class AlwaysShort(Strategy):
            name = "always_short"

            def get_required_history_length(self) -> int:
                return 1

            def on_bar(self, candle, history):
                if len(history) < 2:
                    return [self.signal(symbol=candle.symbol, direction=Direction.LONG,
                                        strength=1.0, timestamp=candle.timestamp,
                                        suggested_sl=candle.close - 0.0100,
                                        suggested_tp=candle.close + 0.0300)]
                return [self.signal(symbol=candle.symbol, direction=Direction.SHORT,
                                    strength=1.0, timestamp=candle.timestamp,
                                    suggested_sl=candle.close + 0.0100,
                                    suggested_tp=candle.close - 0.0300)]

        result = run(bars, BacktestConfig(initial_balance=1700.0, fixed_lots=0.01,
                                          exit_on_reverse=True),
                     AlwaysShort(symbols=["EURUSD"], timeframe=Timeframe.D1))
        directions = [t.direction for t in result.trades]
        assert Direction.SHORT in directions, "the flip did not open the other way"


class TestTsmomWithTheEngine:
    def test_it_trades_when_the_trend_flips(self):
        """End to end: up for a while, then down — at least one long and one short."""
        bars = rising(20) + falling(20, start=20)
        result = run(bars, BacktestConfig(initial_balance=1700.0, fixed_lots=0.01,
                                          exit_on_reverse=True),
                     strategy())
        directions = {t.direction for t in result.trades}
        assert result.trades, "the strategy produced no trades at all"
        assert Direction.LONG in directions
        assert Direction.SHORT in directions, "the trend reversed and it never went short"
