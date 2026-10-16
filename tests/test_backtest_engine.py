"""The backtest engine, and **G-3**: P&L reconciled against a hand-computed trade.

Every expected number here is derived by hand in the comment beside it. A test that
restates the implementation proves nothing — that is exactly how the D-035 scaling bug
survived a green suite — so the arithmetic is written out longhand and the code must
agree with it.

The hand computation for the reference trade, in full:

    EURUSD, 1 lot, LONG
    entry bar close (mid)      1.10000
    spread                     2.0 pips  -> half = 0.00010
    entry fill (ask)           1.10000 + 0.00010 = 1.10010
    target hit (mid)           1.11000
    exit fill (bid)            1.11000 - 0.00010 = 1.10990

    units        = 100,000 base units per lot x 1 lot      = 100,000
    gross_quote  = (1.11000 - 1.10000) x 100,000           = 1,000.00 USD
    spread_quote = 2.0 pips x 10.0 USD/pip/lot x 1 lot      =    20.00 USD
    gross_acct   = (1,000.00 - 20.00) x 1.5 NZD/USD         = 1,470.00 NZD
    commission   = 2.0 USD/lot/side x 2 sides x 1 lot       =     4.00 USD = 6.00 NZD
    swap         = no rollover crossed                      =     0.00
    net                                                      = 1,464.00 NZD
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backtest.engine import (
    BacktestConfig,
    FixedLotSizing,
    Trade,
    _nights_between,
    run_backtest,
)
from core.contracts import Candle, Direction, Signal, Timeframe
from costs.model import AccountPreset, CostModel, FxRates
from costs.symbol_costs import SymbolCosts, DayOfWeek
from strategies.base import Strategy

HOUR_MS = 3600


# --------------------------------------------------------------------------- #
# Fixtures: a controlled cost model so the arithmetic is unambiguous
# --------------------------------------------------------------------------- #

def eurusd_costs() -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": "EUR",
        "commissionType": 2, "preciseTradingCommissionRate": 200_000_000,
        "preciseMinCommission": 0, "minCommissionType": 1,
        "swapCalculationType": 0, "swapLong": -0.71, "swapShort": 0.16,
        "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    })


FX = FxRates("NZD", {"USD": 1.5, "JPY": 0.011, "EUR": 1.5})

#: 2.0 pips of spread, commission taken from the symbol record (2.0 USD/lot/side).
PRESET = AccountPreset("test", "controlled fixture", commission_per_lot_per_side=None,
                       spread_pips={"EURUSD": 2.0, "USDJPY": 2.0})


def costs(symbols=("EURUSD",)) -> CostModel:
    registry = {"EURUSD": eurusd_costs()}
    if "USDJPY" in symbols:
        registry["USDJPY"] = SymbolCosts.from_symbol_record({
            "symbolName": "USDJPY", "digits": 3, "pipPosition": 2, "lotSize": 10_000_000,
            "measurementUnits": "USD", "commissionType": 1,
            "preciseTradingCommissionRate": 0, "preciseMinCommission": 0,
            "minCommissionType": 1, "swapCalculationType": 0,
            "swapLong": 0.71, "swapShort": -1.63, "swapRollover3Days": 3,
            "swapTime": 1260, "swapPeriod": 24, "chargeSwapAtWeekends": False,
        })
    return CostModel({s: registry[s] for s in symbols}, PRESET, FX)


def bar(when: datetime, o: float, h: float, l: float, c: float, symbol="EURUSD") -> Candle:
    return Candle(symbol=symbol, timeframe=Timeframe.H4, open=o, high=h, low=l, close=c,
                  volume=100.0, timestamp=when)


def at(y, m, d, h, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


class Scripted(Strategy):
    """Emits exactly one signal, on the bar whose timestamp matches."""

    name = "scripted"

    def __init__(self, on: datetime, direction=Direction.LONG,
                 sl: float = 1.0950, tp: float = 1.1100, **kw) -> None:
        super().__init__(**kw)
        self.on = on
        self.direction = direction
        self.sl = sl
        self.tp = tp

    def get_required_history_length(self) -> int:
        return 1

    def on_bar(self, candle, history):
        if candle.timestamp != self.on:
            return []
        return [self.signal(symbol=candle.symbol, direction=self.direction, strength=1.0,
                            timestamp=candle.timestamp, suggested_sl=self.sl,
                            suggested_tp=self.tp)]


def strategy(on, symbols=("EURUSD",), **kw) -> Scripted:
    return Scripted(on, symbols=list(symbols), timeframe=Timeframe.H4, **kw)


#: 1 lot, explicit. The engine defaults to 0.01 (the minimum lot) so that Phase 3's
#: output measures the arithmetic rather than an invented sizing rule; the hand
#: computations in the G-3 tests below are written for a full lot.
ONE_LOT = BacktestConfig(initial_balance=1700.0, fixed_lots=1.0)


# --------------------------------------------------------------------------- #
# G-3 — the gate
# --------------------------------------------------------------------------- #

class TestGateG3HandComputedTrade:
    """A target-hit long, reconciled line by line against the comment at the top."""

    @pytest.fixture
    def result(self):
        entry = at(2026, 6, 10, 13)
        bars = [
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),                    # entry bar
            bar(at(2026, 6, 10, 17), 1.1000, 1.1110, 1.0998, 1.1105),      # high 1.1110 >= tp
            bar(at(2026, 6, 10, 21), 1.1105, 1.1120, 1.1100, 1.1115),
        ]
        return run_backtest({"EURUSD": bars}, strategy(entry), costs(),
                            BacktestConfig(initial_balance=1700.0, fixed_lots=1.0))

    def test_exactly_one_trade(self, result):
        assert len(result.trades) == 1

    def test_fills_are_the_mid_plus_minus_half_the_spread(self, result):
        t = result.trades[0]
        # half spread = 2.0 pips x 0.0001 / 2 = 0.00010
        assert t.entry_mid == pytest.approx(1.10000)
        assert t.entry_fill == pytest.approx(1.10010)      # bought at the ask
        assert t.exit_mid == pytest.approx(1.11000)
        assert t.exit_fill == pytest.approx(1.10990)       # sold at the bid

    def test_the_trade_hit_its_target(self, result):
        assert result.trades[0].exit_reason == "target"

    def test_gross_in_account_currency(self, result):
        # `gross` is PRE-cost: (1.11000 - 1.10000) x 100,000 units = 1,000.00 USD
        # x 1.5 = 1,500.00 NZD. The spread is a separate line, so that
        # net == gross - spread - commission - swap holds exactly.
        assert result.trades[0].gross == pytest.approx(1500.00)

    def test_spread_cost_is_one_full_spread(self, result):
        # 2.0 pips x 10.0 USD/pip/lot x 1 lot = 20.00 USD ; x 1.5 = 30.00 NZD
        assert result.trades[0].spread == pytest.approx(30.00)

    def test_commission_is_charged_twice(self, result):
        # 2.0 USD/lot/side x 2 sides x 1 lot = 4.00 USD ; x 1.5 = 6.00 NZD
        assert result.trades[0].commission == pytest.approx(6.00)

    def test_no_rollover_was_crossed(self, result):
        assert result.trades[0].nights_held == []
        assert result.trades[0].swap == 0.0

    def test_net_reconciles_with_the_hand_computation(self, result):
        # 1,500.00 gross - 30.00 spread - 6.00 commission - 0.00 swap = 1,464.00 NZD
        assert result.trades[0].net == pytest.approx(1464.00)

    def test_the_identity_net_equals_gross_minus_costs(self, result):
        t = result.trades[0]
        assert t.net == pytest.approx(t.gross - t.spread - t.commission - t.swap)

    def test_the_balance_curve_agrees_with_the_trade(self, result):
        assert result.final_balance == pytest.approx(1700.0 + 1464.00)

    def test_the_result_summary_parts_add_up(self, result):
        t = result.trades[0]
        assert t.net == pytest.approx(t.gross - t.spread - t.commission - t.swap)
        assert result.net == pytest.approx(t.net)


class TestGateG3StopHit:
    def test_a_long_stopped_out_loses_the_stop_plus_one_spread(self):
        entry = at(2026, 6, 10, 13)
        bars = [
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
            bar(at(2026, 6, 10, 17), 1.1000, 1.1005, 1.0940, 1.0950),      # low <= 1.0950 sl
        ]
        result = run_backtest({"EURUSD": bars}, strategy(entry), costs(), ONE_LOT)
        t = result.trades[0]
        assert t.exit_reason == "stop"
        # gross: (1.09500 - 1.10000) x 100,000 = -500.00 USD ; x 1.5 = -750.00 NZD
        # spread 20.00 USD -> 30.00 NZD ; commission 4.00 USD -> 6.00 NZD
        assert t.gross == pytest.approx(-750.00)
        assert t.spread == pytest.approx(30.00)
        assert t.net == pytest.approx(-750.00 - 30.00 - 6.00)


class TestGateG3SwapAcrossTheTripleWednesday:
    def test_swap_and_commission_are_both_applied(self):
        # Entry Monday, exit the following Monday: 7 rollovers, one of them Wednesday.
        entry = at(2026, 6, 8, 13)                     # 2026-06-08 is a Monday
        assert entry.weekday() == 0, "fixture premise: this must be a Monday"
        exit_bar = at(2026, 6, 15, 13)
        bars = [
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
            bar(exit_bar, 1.1000, 1.1010, 1.0990, 1.1005),
        ]
        result = run_backtest({"EURUSD": bars}, strategy(entry, sl=1.0800, tp=1.1300),
                              costs(), ONE_LOT)
        t = result.trades[0]

        assert t.exit_reason == "end"
        # Rollovers at 21:00 UTC on Jun 8,9,10,11,12,13,14 — seven nights, Jun 10 is Wed.
        assert len(t.nights_held) == 7
        assert t.nights_held.count(2) == 1, "exactly one Wednesday rollover"
        # 7 nights at 1x, but one tripled -> 7 + 2 = 9 night-units
        # per night = -0.71 pips x 10 USD/pip x 1 lot = -7.10 USD -> -63.90 USD
        # x 1.5 = -95.85 NZD cashflow, i.e. +95.85 recorded as a COST (positive = out)
        assert t.swap == pytest.approx(95.85)
        # gross: (1.10050 - 1.10000) x 100,000 = 50 USD ; x 1.5 = 75.00 NZD
        assert t.gross == pytest.approx(75.00)
        assert t.net == pytest.approx(75.00 - 30.00 - 6.00 - 95.85)


# --------------------------------------------------------------------------- #
# Engine conventions — the choices that decide whether results are honest
# --------------------------------------------------------------------------- #

class TestAmbiguityResolvesToTheStop:
    def test_a_bar_touching_both_takes_the_stop(self):
        # From an H4 bar we cannot know which was reached first. Assuming the target
        # flatters every result, so the stop is taken.
        entry = at(2026, 6, 10, 13)
        bars = [
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
            bar(at(2026, 6, 10, 17), 1.1000, 1.1150, 1.0900, 1.1000),   # touches BOTH
        ]
        result = run_backtest({"EURUSD": bars}, strategy(entry), costs())
        assert result.trades[0].exit_reason == "stop"

    def test_the_convention_is_visible_in_a_warning_free_run(self):
        entry = at(2026, 6, 10, 13)
        bars = [
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
            bar(at(2026, 6, 10, 17), 1.1000, 1.1050, 1.0995, 1.1020),   # touches neither
        ]
        result = run_backtest({"EURUSD": bars}, strategy(entry), costs())
        assert result.trades[0].exit_reason == "end"


class TestOneSpreadNotTwo:
    def test_the_two_fills_differ_by_exactly_one_spread(self):
        entry = at(2026, 6, 10, 13)
        bars = [
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
            bar(at(2026, 6, 10, 17), 1.1000, 1.1110, 1.0998, 1.1105),
        ]
        result = run_backtest({"EURUSD": bars}, strategy(entry), costs(), ONE_LOT)
        t = result.trades[0]
        # ask - mid = +half, mid - bid = +half, so the round trip pays one full spread.
        assert (t.entry_fill - t.entry_mid) + (t.exit_mid - t.exit_fill) == pytest.approx(2.0 * 0.0001)
        # and that equals the spread charged once, not twice
        assert t.spread == pytest.approx(30.00)


class TestNoEntryAcrossAnArchiveGap:
    def test_a_signal_on_a_bar_after_a_long_gap_is_skipped(self):
        # 13-day hole, as found in the broker's H4 archive on all six pairs (V30).
        entry = at(2026, 6, 10, 13)
        bars = [
            bar(at(2026, 4, 4, 17), 1.0990, 1.1010, 1.0985, 1.1000),
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),      # 67 days later
        ]
        result = run_backtest({"EURUSD": bars}, strategy(entry), costs())
        assert result.trades == []
        assert result.signals_seen == 0

    def test_the_same_signal_is_taken_when_the_gap_is_normal(self):
        entry = at(2026, 6, 10, 13)
        bars = [
            bar(at(2026, 6, 10, 9), 1.0990, 1.1010, 1.0985, 1.1000),
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
        ]
        assert len(run_backtest({"EURUSD": bars}, strategy(entry), costs()).trades) == 1


class TestPositionHandling:
    def test_only_one_position_per_symbol_at_a_time(self):
        first = at(2026, 6, 10, 13)
        second = at(2026, 6, 10, 17)
        bars = [
            bar(first, 1.0990, 1.1010, 1.0985, 1.1000),
            bar(second, 1.1000, 1.1010, 1.0995, 1.1005),
            bar(at(2026, 6, 10, 21), 1.1005, 1.1115, 1.1000, 1.1110),
        ]

        class Twice(Scripted):
            def on_bar(self, candle, history):
                if candle.timestamp in (first, second):
                    return [self.signal(symbol=candle.symbol, direction=self.direction,
                                        strength=1.0, timestamp=candle.timestamp,
                                        suggested_sl=self.sl, suggested_tp=self.tp)]
                return []

        result = run_backtest({"EURUSD": bars}, Twice(first, symbols=["EURUSD"],
                                                      timeframe=Timeframe.H4), costs())
        assert len(result.trades) == 1
        assert result.balance_curve

    def test_a_position_open_at_the_end_is_closed_at_the_last_close(self):
        entry = at(2026, 6, 10, 13)
        bars = [
            bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
            bar(at(2026, 6, 10, 17), 1.1000, 1.1010, 1.0995, 1.1005),
        ]
        result = run_backtest({"EURUSD": bars}, strategy(entry), costs())
        assert result.trades[0].exit_reason == "end"
        assert result.trades[0].exit_mid == pytest.approx(1.1005)

    def test_a_symbol_without_cost_parameters_is_skipped_loudly(self):
        entry = at(2026, 6, 10, 13)
        bars = [bar(entry, 1.0990, 1.1010, 1.0985, 1.1000, symbol="NZDUSD"),
                bar(at(2026, 6, 10, 17), 1.1, 1.1, 1.1, 1.1, symbol="NZDUSD")]
        result = run_backtest({"NZDUSD": bars}, strategy(entry, symbols=["NZDUSD"]), costs())
        assert result.trades == []
        assert any("no cost parameters" in w for w in result.warnings)

    def test_a_zero_lot_size_produces_no_trade(self):
        entry = at(2026, 6, 10, 13)
        bars = [bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
                bar(at(2026, 6, 10, 17), 1.1000, 1.1110, 1.0998, 1.1105)]
        result = run_backtest({"EURUSD": bars}, strategy(entry), costs(),
                              sizing=FixedLotSizing(0.0))
        assert result.trades == []

    def test_a_stop_tighter_than_the_rail_is_skipped(self):
        entry = at(2026, 6, 10, 13)
        bars = [bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
                bar(at(2026, 6, 10, 17), 1.1000, 1.1110, 1.0998, 1.1105)]
        # a stop 0.2 pips away would imply an absurd position size
        result = run_backtest({"EURUSD": bars}, strategy(entry, sl=1.09998), costs())
        assert result.trades == []
        assert any("min_stop_pips" in w for w in result.warnings)


class TestRolloverAttribution:
    def test_nights_are_the_rollover_instants_not_elapsed_days(self):
        # Entry after the rollover, exit before the next: no night is charged.
        entry = at(2026, 6, 10, 22)          # 22:00, past the 21:00 rollover
        exit_ = at(2026, 6, 11, 20)          # 20:00, before the next rollover
        assert _nights_between(entry, exit_, 1260) == []

    def test_a_rollover_inside_the_hold_is_charged(self):
        entry = at(2026, 6, 10, 20)
        exit_ = at(2026, 6, 10, 22)          # crosses 21:00
        assert _nights_between(entry, exit_, 1260) == [at(2026, 6, 10, 21).weekday()]

    def test_the_rollover_time_shifts_which_night_is_caught(self):
        entry, exit_ = at(2026, 6, 10, 20), at(2026, 6, 10, 22)
        # a 21:00 rollover is crossed; a 23:00 one is not
        assert _nights_between(entry, exit_, 1260) != []
        assert _nights_between(entry, exit_, 1380) == []

    def test_exactly_one_wednesday_in_a_full_week(self):
        nights = _nights_between(at(2026, 6, 8, 13), at(2026, 6, 15, 13), 1260)
        assert len(nights) == 7
        assert nights.count(DayOfWeek.WEDNESDAY - 1) == 1     # Python Mon=0, so Wed=2


class TestResultSummary:
    def test_metrics_are_derived_from_the_trades(self):
        entry = at(2026, 6, 10, 13)
        bars = [bar(entry, 1.0990, 1.1010, 1.0985, 1.1000),
                bar(at(2026, 6, 10, 17), 1.1000, 1.1110, 1.0998, 1.1105)]
        result = run_backtest({"EURUSD": bars}, strategy(entry), costs())
        assert result.wins == 1
        assert result.win_rate == pytest.approx(1.0)
        assert result.net == pytest.approx(result.gross - result.costs)
        assert "trades=1" in result.summary()

    def test_an_empty_result_says_so(self):
        entry = at(2026, 6, 10, 13)
        result = run_backtest({"EURUSD": [bar(entry, 1.1, 1.1, 1.1, 1.1)]},
                              strategy(at(2030, 1, 1, 0)), costs())
        assert result.trades == []
        assert "no trades" in result.summary()
