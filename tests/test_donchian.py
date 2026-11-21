"""Tests for DonchianBreakout: channel semantics, bounded reads, and look-ahead safety."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core.contracts import Candle, Direction, Timeframe
from strategies.donchian import DonchianBreakout


def _bar(i: int, o: float, h: float, l: float, c: float, symbol: str = "EURUSD") -> Candle:
    ts = datetime(2024, 1, 1, 1, 0, tzinfo=timezone.utc) + timedelta(hours=4 * i)
    return Candle(symbol=symbol, timeframe=Timeframe.H4, timestamp=ts,
                  open=o, high=h, low=l, close=c, volume=100.0)


def _flat_bars(n: int, price: float = 1.1000, span: float = 0.0020) -> list[Candle]:
    return [_bar(i, price, price + span, price - span, price) for i in range(n)]


def test_warmup_emits_nothing() -> None:
    strat = DonchianBreakout(symbols=["EURUSD"], timeframe=Timeframe.H4,
                             params={"entry_period": 10, "atr_period": 5})
    bars = _flat_bars(strat.get_required_history_length() - 1)
    assert strat.on_bar(bars[-1], bars) == []


def test_no_signal_inside_channel() -> None:
    strat = DonchianBreakout(symbols=["EURUSD"], timeframe=Timeframe.H4,
                             params={"entry_period": 10, "atr_period": 5})
    bars = _flat_bars(20)
    assert strat.on_bar(bars[-1], bars) == []


def test_long_and_short_breakouts_use_prior_bars_only() -> None:
    strat = DonchianBreakout(symbols=["EURUSD"], timeframe=Timeframe.H4,
                             params={"entry_period": 10, "atr_period": 5, "stop_atr": 2.0, "target_atr": 6.0})
    bars = _flat_bars(20, price=1.1000, span=0.0020)

    # Close above prior 10-bar high (1.1020) -> LONG
    up = _bar(20, 1.1010, 1.1050, 1.1005, 1.1030)
    sigs_up = strat.on_bar(up, bars + [up])
    assert len(sigs_up) == 1
    assert sigs_up[0].direction is Direction.LONG
    assert sigs_up[0].suggested_sl < up.close < sigs_up[0].suggested_tp

    # Close below prior 10-bar low (1.0980) -> SHORT
    down = _bar(20, 1.0990, 1.0995, 1.0950, 1.0970)
    sigs_down = strat.on_bar(down, bars + [down])
    assert len(sigs_down) == 1
    assert sigs_down[0].direction is Direction.SHORT
    assert sigs_down[0].suggested_tp < down.close < sigs_down[0].suggested_sl


def test_bounded_history_reads_not_quadratic() -> None:
    """Guard against O(n^2) regression by counting list element reads deterministically."""
    class CountingList(list):
        def __init__(self, items):
            super().__init__(items)
            self.reads = 0

        def __getitem__(self, item):
            result = super().__getitem__(item)
            self.reads += len(result) if isinstance(item, slice) else 1
            return result

    strat = DonchianBreakout(symbols=["EURUSD"], timeframe=Timeframe.H4,
                             params={"entry_period": 10, "atr_period": 5})
    long_history = CountingList(_flat_bars(500) + [_bar(500, 1.10, 1.11, 1.10, 1.109)])
    sigs = strat.on_bar(long_history[-1], long_history)
    assert len(sigs) == 1
    # Should read only the bounded tail (~required bars), never all 501.
    assert long_history.reads <= strat.get_required_history_length() + 5


def test_max_distance_fraction_clamps_extreme_atr_without_negative_levels() -> None:
    strat = DonchianBreakout(symbols=["EURUSD"], timeframe=Timeframe.H4,
                             params={"entry_period": 5, "atr_period": 5,
                                     "stop_atr": 2.0, "target_atr": 20.0,
                                     "max_distance_fraction": 0.4})
    # Wild bars where 20*ATR exceeds the price itself
    bars = [_bar(i, 0.50, 0.70, 0.30, 0.50) for i in range(15)]
    breakout = _bar(15, 0.50, 0.75, 0.45, 0.72)
    sigs = strat.on_bar(breakout, bars + [breakout])
    assert len(sigs) == 1
    assert sigs[0].suggested_sl > 0
    assert sigs[0].suggested_tp > 0
    # R:R ratio (target_atr / stop_atr = 10) is preserved under clamping
    risk = breakout.close - sigs[0].suggested_sl
    reward = sigs[0].suggested_tp - breakout.close
    assert abs((reward / risk) - 10.0) < 1e-6
