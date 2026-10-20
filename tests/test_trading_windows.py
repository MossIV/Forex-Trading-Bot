"""R-4.4 trading windows, and the engine respecting them.

Two things are being protected here:

1. **The rule is defined once.** The risk manager vetoes these windows live; the backtester
   now refuses them too. If they drifted, the backtest would trade through a window live
   refuses — making the backtest look better than the system can actually achieve.
2. **The default is unchanged.** `avoid_rollover` is off by default, so every existing
   Phase 3/4 result stays reproducible until the change is deliberately adopted.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backtest.engine import BacktestConfig, run_backtest
from core.contracts import Candle, Direction, Signal, Timeframe
from core.trading_windows import (
    is_rollover,
    is_week_open_bar,
    is_weekly_open,
    rollover_instant,
)
from costs.model import AccountPreset, CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from risk.manager import RiskLimits, RiskManager
from strategies.base import Strategy

#: EURUSD carries swapTime = 1260, i.e. 21:00 UTC — the measured value used throughout.
SWAP_MINUTES = 1260


def eurusd() -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": "EUR", "commissionType": 2,
        "preciseTradingCommissionRate": 200_000_000, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0, "swapLong": -0.71,
        "swapShort": 0.16, "swapRollover3Days": 3, "swapTime": SWAP_MINUTES,
        "swapPeriod": 24, "chargeSwapAtWeekends": False,
    })


def at(h, m=0, day=10) -> datetime:
    return datetime(2026, 6, day, h, m, tzinfo=timezone.utc)


class TestRolloverWindow:
    def test_the_rollover_is_the_brokers_swap_time(self):
        assert rollover_instant(at(12), eurusd()) == at(21)

    def test_inside_the_margin(self):
        assert is_rollover(at(21), eurusd(), margin_minutes=10)
        assert is_rollover(at(21, 5), eurusd(), margin_minutes=10)
        assert is_rollover(at(21, 10), eurusd(), margin_minutes=10)

    def test_outside_the_margin(self):
        assert not is_rollover(at(21, 11), eurusd(), margin_minutes=10)
        assert not is_rollover(at(19), eurusd(), margin_minutes=10)

    def test_the_margin_is_symmetric_by_default(self):
        assert is_rollover(at(20, 50), eurusd(), margin_minutes=10)
        assert not is_rollover(at(20, 49), eurusd(), margin_minutes=10)

    def test_a_longer_lead_reaches_earlier_without_moving_the_tail(self):
        """The lead exists because crosses widen before the USD pairs do (D-046)."""
        costs = eurusd()
        # an hour before the rollover: outside a 10-minute lead, inside a 60-minute one
        assert not is_rollover(at(20), costs, margin_minutes=10, lead_minutes=10)
        assert is_rollover(at(20), costs, margin_minutes=10, lead_minutes=60)
        # the tail is unchanged by the lead
        assert is_rollover(at(21, 10), costs, margin_minutes=10, lead_minutes=60)
        assert not is_rollover(at(21, 11), costs, margin_minutes=10, lead_minutes=60)

    def test_the_window_follows_the_symbols_own_swap_time(self):
        # Not a hardcoded 21:00 — a symbol with a different swapTime gets a different window.
        other = SymbolCosts.from_symbol_record({
            "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
            "measurementUnits": "EUR", "commissionType": 1,
            "preciseTradingCommissionRate": 0, "preciseMinCommission": 0,
            "minCommissionType": 1, "swapCalculationType": 0, "swapLong": 0.0,
            "swapShort": 0.0, "swapRollover3Days": 3, "swapTime": 0,
            "swapPeriod": 24, "chargeSwapAtWeekends": False,
        })
        assert rollover_instant(at(12), other) == at(0)


class TestWeeklyOpen:
    def test_the_first_bar_after_a_long_gap_is_the_open(self):
        assert is_week_open_bar(at(21, day=12), at(17, day=10), gap_hours=48)

    def test_a_normal_bar_gap_is_not_a_week_open(self):
        assert not is_week_open_bar(at(1, day=12), at(21, day=11), gap_hours=48)

    def test_no_previous_bar_is_not_a_week_open(self):
        # The start of the data is not a weekly open; treating it as one would silently
        # refuse the first entry of every run.
        assert not is_week_open_bar(at(22), None)

    def test_exactly_at_the_gap_threshold_counts(self):
        assert is_week_open_bar(at(21, day=12), at(21, day=10), gap_hours=48)

    def test_the_window_is_half_open(self):
        week_open = at(21, day=12)
        assert is_weekly_open(week_open, week_open, window_minutes=30)
        assert is_weekly_open(week_open + timedelta(minutes=29), week_open, window_minutes=30)
        assert not is_weekly_open(week_open + timedelta(minutes=30), week_open, window_minutes=30)

    def test_before_the_open_is_not_inside(self):
        week_open = at(21, day=12)
        assert not is_weekly_open(week_open - timedelta(minutes=1), week_open, window_minutes=30)

    def test_no_known_open_is_false(self):
        assert not is_weekly_open(at(22), None, window_minutes=30)


class TestOneDefinition:
    """The risk manager and the engine must agree, or live and backtest diverge."""

    def test_the_manager_delegates_to_the_shared_rule(self):
        rm = RiskManager(cost_model=CostModel(
            {"EURUSD": eurusd()},
            AccountPreset("t", "t", 0.0, {"EURUSD": 1.0}), FxRates("NZD", {"USD": 1.5})),
            limits=RiskLimits(rollover_minutes=10))
        costs = eurusd()
        for moment in (at(21), at(21, 5), at(20, 55), at(21, 20), at(12)):
            assert (rm.in_rollover_window(moment, costs)
                    == is_rollover(moment, costs, margin_minutes=10)), moment

    def test_the_manager_agrees_on_the_weekly_open(self):
        rm = RiskManager(cost_model=CostModel(
            {"EURUSD": eurusd()},
            AccountPreset("t", "t", 0.0, {"EURUSD": 1.0}), FxRates("NZD", {"USD": 1.5})),
            limits=RiskLimits(week_gap_hours=48))
        assert rm.in_weekly_open_window(at(21, day=12), at(17, day=10))
        assert not rm.in_weekly_open_window(at(21, day=12), at(17, day=11))


# --------------------------------------------------------------------------- #
# The engine actually respects them
# --------------------------------------------------------------------------- #

def model() -> CostModel:
    return CostModel({"EURUSD": eurusd()},
                     AccountPreset("t", "t", commission_per_lot_per_side=2.0,
                                   spread_pips={"EURUSD": 1.0}),
                     FxRates("NZD", {"USD": 1.5}))


def h4(hour: int, close: float = 1.1000, symbol="EURUSD", day=10) -> Candle:
    return Candle(symbol=symbol, timeframe=Timeframe.H4, open=close, high=close + 0.001,
                  low=close - 0.001, close=close, volume=100.0,
                  timestamp=datetime(2026, 6, day, hour, tzinfo=timezone.utc))


class Always(Strategy):
    """Signals on every bar, so any refusal is the window's doing and not the strategy's."""

    name = "always"

    def get_required_history_length(self) -> int:
        return 1

    def _signal(self, candle: Candle) -> Signal:
        return self.signal(symbol=candle.symbol, direction=Direction.LONG, strength=1.0,
                           timestamp=candle.timestamp,
                           suggested_sl=candle.close - 0.0100,
                           suggested_tp=candle.close + 0.0200)

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        return [self._signal(candle)]


class QuietFirst(Always):
    """Silent for the first ``skip`` bars.

    Needed because the engine holds one position per symbol at a time, and the window check
    sits behind that guard — so a signal on bar 0 opens a trade and every later bar is
    skipped as "already in position" before the window is ever consulted. A test that wants
    to exercise a LATER bar's window must not trade on the earlier one.

    That ordering is correct: R-4.4 forbids *opening* in the window, not holding through it.
    """

    name = "quiet_first"
    skip: int = 1

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        if len(history) <= self.skip:
            return []
        return [self._signal(candle)]


class FirstOnly(Always):
    """Signals on the first bar and never again.

    This is the sharpest way to tell cancellation from deferral apart. With a strategy that
    signals every bar, the next bar supplies a fresh signal anyway and the two modes look
    identical — the difference only shows when the window bar carries the *only* signal.
    """

    name = "first_only"

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        return [self._signal(candle)] if len(history) == 1 else []


def run(bars, config: BacktestConfig, strategy: Strategy | None = None):
    return run_backtest({"EURUSD": bars},
                        strategy or Always(symbols=["EURUSD"], timeframe=Timeframe.H4),
                        model(), config)


class TestEngineRespectsWindows:
    def test_default_is_off_so_existing_results_reproduce(self):
        bars = [h4(17), h4(21), h4(1, day=11)]
        result = run(bars, BacktestConfig())
        assert result.windows_blocked == 0
        assert len(result.trades) >= 1

    def test_the_rollover_bar_is_refused_when_enabled(self):
        # 21:00 UTC is a valid H4 boundary on the broker's grid, and is the bar the window
        # must catch. Put it first so the position guard cannot mask the check.
        bars = [h4(21), h4(1, day=11)]
        assert run(bars, BacktestConfig()).windows_blocked == 0
        assert run(bars, BacktestConfig(avoid_rollover=True)).windows_blocked >= 1

    def test_a_calm_bar_still_trades_when_the_filter_is_on(self):
        bars = [h4(9), h4(13), h4(17)]
        result = run(bars, BacktestConfig(avoid_rollover=True))
        assert result.windows_blocked == 0
        assert len(result.trades) >= 1

    def test_a_wide_lead_refuses_bars_a_narrow_one_allows(self):
        # On an H4 grid the bar before the rollover is 4 hours earlier, so a lead only
        # reaches it at 240 minutes — which is exactly why the lead is a separate knob.
        bars = [h4(17), h4(21), h4(1, day=11)]
        narrow = run(bars, BacktestConfig(avoid_rollover=True, rollover_lead_minutes=10))
        wide = run(bars, BacktestConfig(avoid_rollover=True, rollover_lead_minutes=240))
        assert narrow.windows_blocked == 0, "17:00 is 4h before the rollover"
        assert wide.windows_blocked >= 1, "a 240-minute lead must reach the 17:00 bar"

    def test_the_weekly_open_is_refused_when_enabled(self):
        # A 52-hour gap, as the broker's week actually has (Friday 17:00 -> Sunday 21:00).
        bars = [h4(17, day=10), h4(21, day=12)]
        quiet = QuietFirst(symbols=["EURUSD"], timeframe=Timeframe.H4, params={"skip": 1})
        assert run(bars, BacktestConfig(), quiet).windows_blocked == 0
        assert run(bars, BacktestConfig(avoid_weekly_open=True), quiet).windows_blocked >= 1

    def test_a_normal_bar_gap_is_not_a_weekly_open(self):
        bars = [h4(17, day=10), h4(21, day=10)]
        quiet = QuietFirst(symbols=["EURUSD"], timeframe=Timeframe.H4, params={"skip": 1})
        assert run(bars, BacktestConfig(avoid_weekly_open=True), quiet).windows_blocked == 0

    def test_blocking_windows_never_adds_trades(self):
        bars = [h4(17), h4(21), h4(1, day=11), h4(5, day=11)]
        without = run(bars, BacktestConfig())
        with_ = run(bars, BacktestConfig(avoid_rollover=True, avoid_weekly_open=True))
        assert len(with_.trades) <= len(without.trades)


class TestDeferral:
    """R-4.4 forbids sending an ORDER in the window — not taking the trade.

    Discarding the signal instead is what made the filter a net loss (D-047): a crossover
    that fires at 21:00 would wait days for the next one. Deferral keeps the thesis and moves
    only the order.
    """

    def test_a_deferred_signal_enters_on_the_next_bar(self):
        bars = [h4(21, day=10), h4(1, day=11)]
        config = BacktestConfig(avoid_rollover=True, defer_rollover=True)
        result = run(bars, config)
        assert result.windows_blocked >= 1, "the order was still refused in the window"
        assert result.deferred_entries == 1
        assert len(result.trades) == 1
        assert result.trades[0].entry_time == bars[1].timestamp, "entered AFTER the window"

    def test_without_deferral_the_trade_is_simply_missed(self):
        """Cancellation loses the trade; the window bar carried the only signal."""
        bars = [h4(21, day=10), h4(1, day=11)]
        first = FirstOnly(symbols=["EURUSD"], timeframe=Timeframe.H4)
        result = run(bars, BacktestConfig(avoid_rollover=True), first)
        assert result.deferred_entries == 0
        assert result.trades == [], "the signal was discarded, so there is no trade"

    def test_deferral_saves_the_trade_cancellation_loses(self):
        """The same bars and the same strategy — only the policy differs."""
        bars = [h4(21, day=10), h4(1, day=11)]
        first = FirstOnly(symbols=["EURUSD"], timeframe=Timeframe.H4)
        deferred = run(bars, BacktestConfig(avoid_rollover=True, defer_rollover=True), first)
        assert len(deferred.trades) == 1, "the trade survived the window"
        assert deferred.trades[0].entry_time == bars[1].timestamp
        assert deferred.deferred_entries == 1

    def test_a_stale_deferred_signal_is_abandoned(self):
        # A signal that cannot enter for several bars must not be entered a day later — that
        # is no longer the trade that was signalled. Needs a window WIDE enough that the
        # deferral actually waits, which a 10-minute window on an H4 grid never is.
        # FirstOnly keeps a single signal alive, so the re-stashing that an every-bar
        # strategy does cannot mask whether the expiry fired.
        bars = [h4(17, day=10), h4(21, day=10), h4(1, day=11), h4(5, day=11)]
        config = BacktestConfig(avoid_rollover=True, defer_rollover=True,
                                rollover_lead_minutes=240, rollover_defer_bars=0)
        first = FirstOnly(symbols=["EURUSD"], timeframe=Timeframe.H4)
        result = run(bars, config, first)
        assert result.windows_blocked >= 1
        assert result.deferred_expired >= 1, "a signal that waited too long must be dropped"
        assert result.deferred_entries == 0
        assert result.trades == [], "an expired signal must not trade"

    def test_no_deferred_trade_enters_inside_a_window(self):
        """The rule's whole purpose: whatever else happens, no order lands in the window."""
        bars = [h4(21, day=10), h4(1, day=11), h4(5, day=11)]
        result = run(bars, BacktestConfig(avoid_rollover=True, defer_rollover=True))
        assert result.trades, "deferral should still take the trade"
        for trade in result.trades:
            assert trade.entry_time.hour != 21, "an entry landed inside the window"

    def test_deferral_is_off_by_default(self):
        bars = [h4(21, day=10), h4(1, day=11)]
        result = run(bars, BacktestConfig(avoid_rollover=True))
        assert result.deferred_entries == 0 and result.deferred_expired == 0
