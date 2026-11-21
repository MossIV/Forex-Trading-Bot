"""Tests for the opt-in ATR trailing stop (Chandelier exit) in backtest/engine.py."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from backtest.engine import BacktestConfig, run_backtest
from core.contracts import Candle, Direction, Signal, Timeframe
from costs.model import CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from strategies.base import Strategy


def _costs() -> CostModel:
    sc = SymbolCosts(
        symbol="EURUSD", digits=5, pip_position=4, lot_size=10_000_000,
        base_currency="EUR", quote_currency="USD",
        commission_type=2, precise_commission_rate=0,
        precise_min_commission=0, min_commission_type=1,
        swap_calculation_type=0, swap_long=0.0, swap_short=0.0,
        triple_swap_day=3, swap_time_minutes_utc=1260,
        swap_period_hours=24, charge_swap_at_weekends=False,
    )
    return CostModel({"EURUSD": sc}, "ecn_standard", FxRates("NZD", {"NZD": 1.0, "USD": 1.5}))


def _bar(i: int, o: float, h: float, l: float, c: float) -> Candle:
    ts = datetime(2024, 1, 2, 1, 0, tzinfo=timezone.utc) + timedelta(hours=4 * i)
    return Candle(symbol="EURUSD", timeframe=Timeframe.H4, timestamp=ts,
                  open=o, high=h, low=l, close=c, volume=100.0)


class _OneShotStrategy(Strategy):
    name = "oneshot"

    def __init__(self, fire_at: int, direction: Direction, sl: float, tp: float) -> None:
        super().__init__(symbols=["EURUSD"], timeframe=Timeframe.H4)
        self.fire_at = fire_at
        self.direction = direction
        self.sl = sl
        self.tp = tp

    def get_required_history_length(self) -> int:
        return 1

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        if len(history) - 1 == self.fire_at:
            return [self.signal(symbol=candle.symbol, direction=self.direction,
                                strength=1.0, timestamp=candle.timestamp,
                                suggested_sl=self.sl, suggested_tp=self.tp)]
        return []


def test_trailing_stop_ratchets_up_and_locks_profit_on_long() -> None:
    # 16 calm warm-up bars with range 0.0020 (ATR ~ 0.0020)
    bars = [_bar(i, 1.1000, 1.1010, 1.0990, 1.1000) for i in range(16)]
    # Bar 16: enter LONG at 1.1000 with wide initial SL 1.0900 and far TP 1.2000
    bars.append(_bar(16, 1.1000, 1.1010, 1.0990, 1.1000))
    # Bar 17..19: strong rally to 1.1150 -> trailing stop (2*ATR ~ 0.006) ratchets above entry
    bars.append(_bar(17, 1.1000, 1.1060, 1.1000, 1.1050))
    bars.append(_bar(18, 1.1050, 1.1110, 1.1050, 1.1100))
    bars.append(_bar(19, 1.1100, 1.1150, 1.1100, 1.1140))
    # Bar 20: pullback to 1.1020 -> hits trailed stop (well above initial SL 1.0900)
    bars.append(_bar(20, 1.1140, 1.1140, 1.1020, 1.1030))

    strat = _OneShotStrategy(16, Direction.LONG, sl=1.0900, tp=1.2000)
    res_off = run_backtest({"EURUSD": bars}, strat, _costs(),
                           BacktestConfig(initial_balance=1000.0, fixed_lots=0.01))
    res_on = run_backtest({"EURUSD": bars}, strat, _costs(),
                          BacktestConfig(initial_balance=1000.0, fixed_lots=0.01,
                                         trailing_stop_atr=2.0, trailing_atr_period=14))

    assert res_off.trades[0].exit_reason == "end"
    assert res_on.trades[0].exit_reason == "trailing_stop"
    assert res_on.trades[0].exit_mid > 1.1000  # locked in a profit above entry
    # Money-path identity holds exactly
    t = res_on.trades[0]
    assert abs(t.net - (t.gross - t.spread - t.commission - t.swap)) < 1e-9


def test_trailing_stop_has_no_intrabar_lookahead() -> None:
    """A bar that spikes up AND reverses on the same bar must be judged against the
    PREVIOUS bar's stop, not against a stop tightened from its own high."""
    bars = [_bar(i, 1.1000, 1.1010, 1.0990, 1.1000) for i in range(16)]
    # Bar 16: enter LONG at 1.1000, SL = 1.0900
    bars.append(_bar(16, 1.1000, 1.1010, 1.0990, 1.1000))
    # Bar 17: spikes to 1.1200 AND drops to 1.0950 (above 1.0900 initial SL, but below
    # what 1.1200 - 2*ATR would be if it peeked intrabar!). Must NOT stop out on bar 17.
    bars.append(_bar(17, 1.1000, 1.1200, 1.0950, 1.1150))
    # Bar 18: stays high -> closes at end
    bars.append(_bar(18, 1.1150, 1.1180, 1.1140, 1.1160))

    strat = _OneShotStrategy(16, Direction.LONG, sl=1.0900, tp=1.3000)
    res = run_backtest({"EURUSD": bars}, strat, _costs(),
                       BacktestConfig(initial_balance=1000.0, fixed_lots=0.01,
                                      trailing_stop_atr=2.0, trailing_atr_period=14))
    assert len(res.trades) == 1
    assert res.trades[0].exit_reason == "end"
    assert res.trades[0].exit_time == bars[-1].timestamp


def test_trailing_stop_never_widens_on_short() -> None:
    bars = [_bar(i, 1.1000, 1.1010, 1.0990, 1.1000) for i in range(16)]
    # Bar 16: enter SHORT at 1.1000, SL 1.1100
    bars.append(_bar(16, 1.1000, 1.1010, 1.0990, 1.1000))
    # Bar 17..18: drops to 1.0850 -> stop trails down below entry
    bars.append(_bar(17, 1.1000, 1.1000, 1.0920, 1.0930))
    bars.append(_bar(18, 1.0930, 1.0930, 1.0850, 1.0860))
    # Bar 19: bounces to 1.0980 -> hits trailed stop below entry
    bars.append(_bar(19, 1.0860, 1.0980, 1.0860, 1.0970))

    strat = _OneShotStrategy(16, Direction.SHORT, sl=1.1100, tp=1.0000)
    res = run_backtest({"EURUSD": bars}, strat, _costs(),
                       BacktestConfig(initial_balance=1000.0, fixed_lots=0.01,
                                      trailing_stop_atr=2.0, trailing_atr_period=14))
    assert res.trades[0].exit_reason == "trailing_stop"
    assert res.trades[0].exit_mid < 1.1000  # profitable short exit
