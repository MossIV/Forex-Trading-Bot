"""Executing on a shorter bar than the signal, and why D1 needed it.

Every D1 bar's stamp sits at **NY hour 17 — the rollover** — and the engine fills at the bar
close. So a D1 system tested the ordinary way enters at the worst spread of the day, and R-4.4
cannot be applied to it because every entry falls inside the window. The next D1 bar opens at
that same instant, so no reordering of D1 bars avoids it; the only way out is to execute on a
shorter bar.

These tests pin the three properties that makes work:

1. the strategy is driven by the **signal** series, fed only bars that had already **closed**;
2. the **fill** happens on an execution bar, at that bar's own moment — which is the whole
   point, and is asserted through the spread actually charged;
3. ``signals_seen`` is not inflated by re-using one signal across many execution bars.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from backtest.engine import BacktestConfig, run_backtest
from core.contracts import Candle, Direction, Signal, Timeframe
from costs.measured_spread import MeasuredSpreadLookup
from costs.model import AccountPreset, CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from strategies.base import Strategy

UTC = timezone.utc


def bar(when: datetime, tf: Timeframe, close: float = 1.1000) -> Candle:
    return Candle(symbol="EURUSD", timeframe=tf, open=close, high=close + 0.0010,
                  low=close - 0.0010, close=close, volume=100.0, timestamp=when)


def d1_series(start: str, count: int) -> list[Candle]:
    """D1 bars on the broker's grid — stamped 21:00 UTC, which is 17:00 New York."""
    base = datetime.fromisoformat(start).replace(tzinfo=UTC)
    return [bar(base + timedelta(days=i), Timeframe.D1, 1.1000 + i * 0.0005)
            for i in range(count)]


def h4_series(start: str, count: int) -> list[Candle]:
    """H4 bars on the 4-hour grid."""
    base = datetime.fromisoformat(start).replace(tzinfo=UTC)
    return [bar(base + timedelta(hours=4 * i), Timeframe.H4) for i in range(count)]


class AlwaysLong(Strategy):
    name = "always_long"

    def get_required_history_length(self) -> int:
        return 1

    def on_init(self, context=None) -> None:
        self.calls = 0
        self.seen: list[datetime] = []

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        if not hasattr(self, "calls"):
            self.calls = 0
            self.seen = []
        self.calls += 1
        self.seen.append(candle.timestamp)
        return [self.signal(symbol=candle.symbol, direction=Direction.LONG, strength=1.0,
                            timestamp=candle.timestamp,
                            suggested_sl=candle.close - 0.0100,
                            suggested_tp=candle.close + 0.0200)]


def symbol_costs() -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": "EUR", "commissionType": 1,
        "preciseTradingCommissionRate": 0, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0, "swapLong": 0.0, "swapShort": 0.0,
        "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    })


def store_with(tmp_path, rows):
    """A profile store whose rollover bucket (NY 17) is expensive and everything else is calm.

    Keyed by a counter rather than a fixed name: several tests build more than one store in the
    same ``tmp_path``, and reusing the filename fails on "table already exists".
    """
    global _STORE_SEQ
    _STORE_SEQ += 1
    path = tmp_path / f"p-{_STORE_SEQ}.sqlite"
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE spread_samples (symbol TEXT, ts INTEGER, hour INTEGER, weekday INTEGER,"
        " pips REAL, ny_hour INTEGER, ny_weekday INTEGER, PRIMARY KEY (symbol, ts))")
    for index, (ny_hour, pips) in enumerate(rows):
        connection.execute("INSERT INTO spread_samples VALUES (?,?,?,?,?,?,?)",
                           ("EURUSD", 1_000_000 + index, 0, 0, pips, ny_hour, 2))
    connection.commit()
    connection.close()
    return path


_STORE_SEQ = 0


def model(tmp_path) -> CostModel:
    # NY 17 is the rollover and is priced at 9 pips; every other hour is 1 pip.
    lookup = MeasuredSpreadLookup.from_store(
        store_with(tmp_path, [(17, 9.0)] * 5 + [(h, 1.0) for h in range(24) if h != 17] * 5))
    return CostModel({"EURUSD": symbol_costs()},
                     AccountPreset("t", "t", commission_per_lot_per_side=0.0,
                                   spread_pips={"EURUSD": 1.0}),
                     FxRates("NZD", {"USD": 1.5}), spread_lookup=lookup)


CONFIG = BacktestConfig(initial_balance=1700.0, fixed_lots=0.01)


class TestThePoint:
    def test_a_d1_entry_without_a_signal_series_pays_the_rollover_spread(self, tmp_path):
        """The problem being fixed, pinned so a regression is visible.

        Driven by D1 bars, the fill lands on a D1 close — NY 17:00 — and is charged the
        rollover spread.
        """
        result = run_backtest({"EURUSD": d1_series("2026-06-01T21:00", 4)},
                              AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1),
                              model(tmp_path), CONFIG)
        assert result.trades
        assert result.trades[0].entry_spread_pips == pytest.approx(9.0)

    def test_executing_on_h4_avoids_the_rollover_spread(self, tmp_path):
        """**The whole reason this feature exists.**

        Same D1 signals, but fills on H4 bars — so the entry lands at an ordinary hour and pays
        the ordinary spread. Nothing about the strategy changed.
        """
        strategy = AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1)
        result = run_backtest(
            {"EURUSD": h4_series("2026-06-01T01:00", 30)},
            strategy, model(tmp_path), CONFIG,
            signal_bars_by_symbol={"EURUSD": d1_series("2026-06-01T21:00", 4)})
        assert result.trades
        assert result.trades[0].entry_spread_pips == pytest.approx(1.0), \
            "the fill was charged the rollover spread even though it executed on an H4 bar"
        assert result.trades[0].entry_spread_pips < 9.0


class TestLookAheadSafety:
    def test_only_closed_signal_bars_are_fed(self, tmp_path):
        """A D1 bar still forming must be invisible — the MTF rule, applied to execution.

        The first trade must be entered at or after the first D1 bar's **close**, and the
        strategy must only ever have been handed D1 bars.
        """
        strategy = AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1)
        d1 = d1_series("2026-06-01T21:00", 4)
        result = run_backtest(
            {"EURUSD": h4_series("2026-06-01T01:00", 30)},
            strategy, model(tmp_path), CONFIG,
            signal_bars_by_symbol={"EURUSD": d1})
        assert result.trades
        first_close = d1[0].timestamp + timedelta(days=1)
        # `entry_time` is the execution bar's STAMP (its open). The fill happens at that bar's
        # CLOSE, so the close is what must not precede the signal bar's close.
        entry_bar_close = result.trades[0].entry_time + timedelta(hours=4)
        assert entry_bar_close >= first_close, \
            "the entry landed before the first signal bar had closed"
        assert set(strategy.seen) <= {c.timestamp for c in d1}, \
            "the strategy was fed a bar that is not a D1 bar"

    def test_the_strategy_is_called_once_per_signal_bar_not_per_execution_bar(self, tmp_path):
        """One D1 bar covers six H4 bars; the strategy must speak once, not six times."""
        strategy = AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1)
        d1 = d1_series("2026-06-01T21:00", 4)
        result = run_backtest(
            {"EURUSD": h4_series("2026-06-01T01:00", 30)},
            strategy, model(tmp_path), CONFIG,
            signal_bars_by_symbol={"EURUSD": d1})
        assert strategy.calls <= len(d1)
        assert result.bars_replayed > strategy.calls, "premise: more execution bars than signals"

    def test_signals_seen_counts_signal_bars_not_execution_bars(self, tmp_path):
        """Re-using one view across six fills must not report six signals."""
        d1 = d1_series("2026-06-01T21:00", 4)
        result = run_backtest(
            {"EURUSD": h4_series("2026-06-01T01:00", 30)},
            AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1),
            model(tmp_path), CONFIG,
            signal_bars_by_symbol={"EURUSD": d1})
        assert result.signals_seen <= len(d1), \
            f"signals_seen {result.signals_seen} exceeds the {len(d1)} signal bars"


class TestUnchangedByDefault:
    def test_without_a_signal_series_nothing_moves(self, tmp_path):
        """The opt-in guarantee: identical results with the parameter absent or None."""
        bars = d1_series("2026-06-01T21:00", 4)
        absent = run_backtest({"EURUSD": bars},
                              AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1),
                              model(tmp_path), CONFIG)
        explicit_none = run_backtest({"EURUSD": bars},
                                     AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1),
                                     model(tmp_path), CONFIG,
                                     signal_bars_by_symbol=None)
        assert len(absent.trades) == len(explicit_none.trades)
        assert [t.net for t in absent.trades] == [t.net for t in explicit_none.trades]

    def test_a_symbol_absent_from_the_signal_series_falls_back(self, tmp_path):
        """A missing entry must not silently drop the symbol's trading."""
        result = run_backtest({"EURUSD": d1_series("2026-06-01T21:00", 4)},
                              AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1),
                              model(tmp_path), CONFIG,
                              signal_bars_by_symbol={})
        assert result.trades, "the symbol stopped trading because the signal map was empty"

    def test_an_empty_signal_series_falls_back(self, tmp_path):
        result = run_backtest({"EURUSD": d1_series("2026-06-01T21:00", 4)},
                              AlwaysLong(symbols=["EURUSD"], timeframe=Timeframe.D1),
                              model(tmp_path), CONFIG,
                              signal_bars_by_symbol={"EURUSD": []})
        assert result.trades
