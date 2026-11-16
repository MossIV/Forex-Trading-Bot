"""Time-aware spreads — measured where we have samples, flat where we do not.

The property that matters most is the **fallback**: with no lookup attached, every number
must be identical to the flat model, or every result from Phase 3 onward silently changes
meaning. That is asserted directly.

The second property is honesty about gaps. The store covers 14 of 24 hours and some buckets
hold two samples; a bucket below ``min_samples`` is treated as **unmeasured** rather than
trusted, because a median of two is not a measurement. Interpolating across a gap would
repeat D-045's error — a confident number over an hour we never sampled.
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


def at(hour: int, day: int = 10) -> datetime:
    """A moment on 2026-06-10 (a Wednesday) — weekday 2."""
    return datetime(2026, 6, day, hour, tzinfo=timezone.utc)


def eurusd() -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": "EUR", "commissionType": 2,
        "preciseTradingCommissionRate": 200_000_000, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0, "swapLong": -0.71,
        "swapShort": 0.16, "swapRollover3Days": 3, "swapTime": 1260,
        "swapPeriod": 24, "chargeSwapAtWeekends": False,
    })


#: 2026-06-08 is a Monday, which is the anchor the fixtures count weekdays from.
_MONDAY = datetime(2026, 6, 8, tzinfo=timezone.utc)


def _moment(utc_hour: int, weekday: int) -> datetime:
    """A UTC instant on the requested weekday at ``utc_hour``."""
    return _MONDAY + timedelta(days=weekday, hours=utc_hour)


def store_with(tmp_path, rows: list[tuple[str, int, int, float]]):
    """A real sqlite profile store, in the real schema, in its own file per call.

    Rows are ``(symbol, utc_hour, weekday, pips)`` — "a sample taken at HH:00 UTC on that
    weekday" — and the fixture derives the New York bucket from a real instant, which is what
    the store is now keyed on (D-052). Writing the UTC hour straight into the bucket would
    reintroduce exactly the bug the change exists to fix.
    """
    global _STORE_SEQ
    _STORE_SEQ += 1
    path = tmp_path / f"profile-{_STORE_SEQ}.sqlite"
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE spread_samples (symbol TEXT, ts INTEGER, hour INTEGER, "
        "weekday INTEGER, pips REAL, ny_hour INTEGER, ny_weekday INTEGER, "
        "PRIMARY KEY (symbol, ts))"
    )
    for index, (symbol, hour, weekday, pips) in enumerate(rows):
        moment = _moment(hour, weekday)
        local = moment.astimezone(ZoneInfo("America/New_York"))
        connection.execute(
            "INSERT INTO spread_samples VALUES (?,?,?,?,?,?,?)",
            (symbol, 1_000_000 + index, moment.hour, moment.weekday(), pips,
             local.hour, local.weekday()),
        )
    connection.commit()
    connection.close()
    return path


#: Stores are keyed by a counter, not by tmp_path, because several tests build more than one.
_STORE_SEQ = 0


class TestFallback:
    """No lookup → the flat model, exactly as before."""

    def test_no_lookup_is_flat(self):
        model = CostModel({"EURUSD": eurusd()}, "ecn_standard",
                          FxRates("NZD", {"USD": 1.5}))
        assert model.spread_pips("EURUSD") == model.spread_pips("EURUSD", at(21))
        assert model.spread_lookup is None

    def test_a_missing_store_yields_an_empty_lookup(self, tmp_path):
        lookup = MeasuredSpreadLookup.from_store(tmp_path / "nope.sqlite")
        assert lookup.by_hour == {}
        assert lookup.spread_pips("EURUSD", at(21), default=1.1) == 1.1
        assert "empty" in lookup.describe()

    def test_a_non_profile_file_yields_an_empty_lookup(self, tmp_path):
        junk = tmp_path / "junk.sqlite"
        connection = sqlite3.connect(str(junk))
        connection.execute("CREATE TABLE something_else (x INTEGER)")
        connection.commit()
        connection.close()
        lookup = MeasuredSpreadLookup.from_store(junk)
        assert lookup.by_hour == {}

    def test_an_unmeasured_hour_falls_back_not_interpolates(self, tmp_path):
        # Only hour 21 measured. Hour 22 is adjacent and NOT measured, so it must fall back
        # to the flat value rather than borrowing hour 21's — that would invent a number.
        path = store_with(tmp_path, [("EURUSD", 21, 2, 11.90)] * 8)
        lookup = MeasuredSpreadLookup.from_store(path)
        assert lookup.spread_pips("EURUSD", at(21), default=1.1) == pytest.approx(11.90)
        assert lookup.spread_pips("EURUSD", at(22), default=1.1) == 1.1

    def test_an_unknown_symbol_falls_back(self, tmp_path):
        path = store_with(tmp_path, [("EURUSD", 21, 2, 11.90)] * 8)
        lookup = MeasuredSpreadLookup.from_store(path)
        assert lookup.spread_pips("GBPUSD", at(21), default=1.2) == 1.2


class TestMinSamples:
    def test_a_thin_bucket_is_not_trusted(self, tmp_path):
        """Two samples is not a measurement — D-046's USDCAD rollover bucket had n=2."""
        path = store_with(tmp_path, [("EURUSD", 21, 2, 13.70)] * 2)
        lookup = MeasuredSpreadLookup.from_store(path, min_samples=5)
        assert lookup.lookup("EURUSD", at(21)) is None
        assert lookup.spread_pips("EURUSD", at(21), default=1.1) == 1.1

    def test_the_same_bucket_is_used_once_it_is_thick_enough(self, tmp_path):
        path = store_with(tmp_path, [("EURUSD", 21, 2, 13.70)] * 5)
        lookup = MeasuredSpreadLookup.from_store(path, min_samples=5)
        assert lookup.spread_pips("EURUSD", at(21), default=1.1) == pytest.approx(13.70)

    def test_the_threshold_is_the_callers_choice(self, tmp_path):
        path = store_with(tmp_path, [("EURUSD", 21, 2, 13.70)] * 2)
        assert MeasuredSpreadLookup.from_store(path, min_samples=2).lookup("EURUSD", at(21))
        assert not MeasuredSpreadLookup.from_store(path, min_samples=3).lookup("EURUSD", at(21))


class TestCascade:
    def test_hour_and_weekday_beats_hour_alone(self, tmp_path):
        # Hour 21 on Wednesday (weekday 2) is calm; every other Wednesday 21:00 is not.
        # The specific bucket must win.
        rows = [("EURUSD", 21, 2, 2.00)] * 5
        rows += [("EURUSD", 21, d, 12.00) for d in (0, 1, 3, 4) for _ in range(5)]
        lookup = MeasuredSpreadLookup.from_store(store_with(tmp_path, rows))
        assert lookup.spread_pips("EURUSD", at(21, day=10), default=1.1) == pytest.approx(2.00)
        # 2026-06-11 is a Thursday (weekday 3)
        assert lookup.spread_pips("EURUSD", at(21, day=11), default=1.1) == pytest.approx(12.00)

    def test_hour_alone_is_used_when_the_weekday_bucket_is_thin(self, tmp_path):
        rows = [("EURUSD", 21, 2, 2.00)]                      # too few for the specific bucket
        rows += [("EURUSD", 21, d, 12.00) for d in (0, 1, 3, 4) for _ in range(5)]
        lookup = MeasuredSpreadLookup.from_store(store_with(tmp_path, rows), min_samples=5)
        assert lookup.spread_pips("EURUSD", at(21, day=10), default=1.1) == pytest.approx(12.00)

    def test_the_report_names_the_coverage(self, tmp_path):
        """Coverage is reported in **New York hours**, the bucketing key (D-052).

        The fixture takes UTC hours, so this also pins the conversion: 9/13/17 UTC in June
        (EDT, UTC-4) are 5/9/13 New York. Asserting the shift explicitly is worth more than a
        magic list, because the shift is the thing that was wrong before.
        """
        lookup = MeasuredSpreadLookup.from_store(
            store_with(tmp_path, [("EURUSD", h, 2, 1.0) for h in (9, 13, 17)] * 5))
        assert lookup.measured_hours("EURUSD") == [5, 9, 13]
        assert "3/24 hours" in lookup.describe()

    def test_medians_not_means(self, tmp_path):
        # A single 20-pip spike must not drag the bucket. Median of [1,1,1,1,20] is 1.
        rows = [("EURUSD", 21, 2, 1.0)] * 4 + [("EURUSD", 21, 2, 20.0)]
        lookup = MeasuredSpreadLookup.from_store(store_with(tmp_path, rows))
        assert lookup.spread_pips("EURUSD", at(21), default=9.9) == pytest.approx(1.0)


# --------------------------------------------------------------------------- #
# The engine charges the spread at the moment of each fill
# --------------------------------------------------------------------------- #

class Always(Strategy):
    name = "always"

    def get_required_history_length(self) -> int:
        return 1

    def on_bar(self, candle, history):
        return [self.signal(symbol=candle.symbol, direction=Direction.LONG, strength=1.0,
                            timestamp=candle.timestamp,
                            suggested_sl=candle.close - 0.0100,
                            suggested_tp=candle.close + 0.0200)]


def bars(hours: list[tuple[int, int]], close: float = 1.1000) -> list[Candle]:
    return [Candle(symbol="EURUSD", timeframe=Timeframe.H4, open=close, high=close + 0.001,
                   low=close - 0.001, close=close, volume=100.0,
                   timestamp=datetime(2026, 6, day, hour, tzinfo=timezone.utc))
            for hour, day in hours]


def model_with(lookup=None) -> CostModel:
    return CostModel({"EURUSD": eurusd()},
                     AccountPreset("t", "t", commission_per_lot_per_side=2.0,
                                   spread_pips={"EURUSD": 1.0}),
                     FxRates("NZD", {"USD": 1.5}), spread_lookup=lookup)


def rollover_lookup(tmp_path, pips: float) -> MeasuredSpreadLookup:
    return MeasuredSpreadLookup.from_store(
        store_with(tmp_path, [("EURUSD", 21, d, pips) for d in range(7) for _ in range(5)]))


class TestEngineUsesTheMoment:
    def test_a_rollover_entry_costs_more_than_a_calm_one(self, tmp_path):
        """The whole point of D-046's measurement reaching the model."""
        calm = run_backtest({"EURUSD": bars([(9, 10), (13, 10)])}, Always(symbols=["EURUSD"],
                           timeframe=Timeframe.H4), model_with(rollover_lookup(tmp_path, 1.0)),
                           BacktestConfig(initial_balance=1700.0, fixed_lots=0.01))
        roll = run_backtest({"EURUSD": bars([(21, 10), (1, 11)])}, Always(symbols=["EURUSD"],
                           timeframe=Timeframe.H4), model_with(rollover_lookup(tmp_path, 9.0)),
                           BacktestConfig(initial_balance=1700.0, fixed_lots=0.01))
        assert calm.trades and roll.trades
        # Exit at 01:00 is unmeasured, so it falls back to the flat 1 pip. The round trip is
        # therefore the mean of 9 and 1 — five times the calm trip, which is 1 and 1.
        assert roll.trades[0].spread > calm.trades[0].spread
        assert roll.trades[0].spread == pytest.approx(calm.trades[0].spread * 5.0, rel=0.01)

    def test_the_round_trip_is_the_mean_of_the_two_moments(self, tmp_path):
        # Enter at 21:00 (9 pips) and exit at 01:00 (1 pip) — the trip costs 5 pips.
        # Both fills must also be placed at their own half-spread.
        result = run_backtest(
            {"EURUSD": bars([(21, 10), (1, 11)])}, Always(symbols=["EURUSD"],
                                                          timeframe=Timeframe.H4),
            model_with(rollover_lookup(tmp_path, 9.0)),
            BacktestConfig(initial_balance=1700.0, fixed_lots=0.01),
        )
        trade = result.trades[0]
        entry_mid_pips = abs(trade.entry_fill - trade.entry_mid) / 0.0001
        exit_mid_pips = abs(trade.exit_fill - trade.exit_mid) / 0.0001
        assert entry_mid_pips == pytest.approx(4.5)     # half of 9
        assert exit_mid_pips == pytest.approx(0.5)      # half of 1

    def test_the_identity_still_holds(self, tmp_path):
        """net = gross - spread - commission - swap, to the cent, with a live lookup."""
        result = run_backtest({"EURUSD": bars([(21, 10), (1, 11), (5, 11)])},
                              Always(symbols=["EURUSD"], timeframe=Timeframe.H4),
                              model_with(rollover_lookup(tmp_path, 9.0)),
                              BacktestConfig(initial_balance=1700.0, fixed_lots=0.01))
        for trade in result.trades:
            assert trade.net == pytest.approx(
                trade.gross - trade.spread - trade.commission - trade.swap, abs=1e-9)

    def test_without_a_lookup_nothing_moves(self, tmp_path):
        """The backward-compatibility guarantee, asserted as an invariant rather than a
        hand-computed constant: with no lookup, the engine must charge exactly what the
        model's own flat `spread_cost` says."""
        model = model_with(None)
        plain = run_backtest({"EURUSD": bars([(21, 10), (1, 11)])},
                             Always(symbols=["EURUSD"], timeframe=Timeframe.H4),
                             model,
                             BacktestConfig(initial_balance=1700.0, fixed_lots=0.01))
        assert plain.trades[0].spread == pytest.approx(
            model.spread_cost("EURUSD", 0.01), rel=1e-9)
