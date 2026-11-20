"""The risk gate: the Phase-5 layer actually running inside a backtest (D-066).

**Why these tests exist.** `risk/manager.py` had every veto, and nothing called it. A limit
exercised only by its own unit test is not a limit — it is a description. So the tests here
are about the *wiring*: that a refusal is refused (not rounded up), that the kill switch's
size reduction reaches the position rather than being carried and dropped, that the spread
rule can actually fire against a trailing median, and that the engine tells the gate about
every position it opens and closes.

Every arithmetic expectation is written out longhand beside it, from fixtures the caller
controls — e.g. EURUSD at 100,000 base units/lot with NZD/USD at 1.7, so a 20-pip stop costs
0.0020 x 100,000 x 1.7 = 340.00 NZD per lot.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backtest.engine import BacktestConfig, run_backtest
from core.contracts import Candle, Direction, Timeframe
from costs.model import AccountPreset, CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from risk.gate import EntryRequest, EntryOutcome, RiskGate
from risk.killswitch import KillSwitch, KillSwitchConfig
from risk.manager import RiskLimits, RiskManager, VetoCode
from risk.sizing import RiskBudget, size_position
from strategies.base import Strategy

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

RATE = 1.7          # NZD per USD — hand-computation rate, as in tests/test_risk.py


def eurusd() -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": "EUR", "commissionType": 2,
        "preciseTradingCommissionRate": 0, "preciseMinCommission": 0, "minCommissionType": 1,
        "swapCalculationType": 0, "swapLong": -0.71, "swapShort": 0.16,
        "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    })


class HourSpread:
    """A stand-in for the measured profile: one expensive hour, calm everywhere else.

    The dear hour defaults to **20:00 UTC**, deliberately not 21:00 — 21:00 is the broker's
    `swapTime`, so an entry there is refused by the rollover rule before the spread rule is
    consulted, and a test that meant to exercise the spread veto would silently be measuring
    the window veto instead.
    """

    def __init__(self, dear_hour: int = 20, dear: float = 10.0, calm: float = 1.1) -> None:
        self.dear_hour, self.dear, self.calm = dear_hour, dear, calm

    def spread_pips(self, symbol: str, when: datetime, default: float | None = None) -> float:
        return self.dear if when.astimezone(timezone.utc).hour == self.dear_hour else self.calm


def model(lookup=None, spread: float = 1.1) -> CostModel:
    preset = AccountPreset("t", "test", commission_per_lot_per_side=2.0,
                           spread_pips={"EURUSD": spread})
    return CostModel({"EURUSD": eurusd()}, preset, FxRates("NZD", {"USD": RATE}),
                     spread_lookup=lookup)


def manager(lookup=None, spread: float = 1.1, kill_switch=None,
            **limit_overrides) -> RiskManager:
    return RiskManager(cost_model=model(lookup, spread),
                       limits=RiskLimits(**limit_overrides), account_rate=RATE,
                       kill_switch=kill_switch)


def at(y=2026, m=6, d=10, h=10, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


def entry(gate: RiskGate, *, equity: float, stop: float = 1.09800, when=None,
          price: float = 1.10000, history=()) -> EntryOutcome:
    return gate.evaluate(symbol="EURUSD", direction=Direction.LONG, entry_price=price,
                         stop_price=stop, when=when or at(), equity=equity,
                         costs=eurusd(), history=history)


# --------------------------------------------------------------------------- #
# Sizing is a veto, not a suggestion
# --------------------------------------------------------------------------- #

class TestSizingIsAVeto:

    def test_a_stop_the_account_cannot_express_is_refused_not_rounded_up(self):
        """equity 100, risk 0.5% -> 0.50 NZD. A 20-pip stop costs 340.00/lot.

        raw lots = 0.50 / 340 = 0.0015, below the 0.01 minimum. Rounding UP to the minimum
        would risk 3.40 NZD on a 0.50 NZD budget — 6.8x — so this must refuse.
        """
        gate = RiskGate(manager())
        out = entry(gate, equity=100.0)
        assert not out.approved
        assert out.code == VetoCode.SIZING_REFUSED.value
        assert out.lots == 0.0
        assert gate.counts[VetoCode.SIZING_REFUSED.value] == 1
        assert "minimum" in out.reason

    def test_the_expressible_case_is_sized_exactly(self):
        """equity 1700, 0.5% = 8.50 NZD; 20-pip stop = 340.00/lot; 0.025 -> rounded DOWN to 0.02.

        Realised risk = 340 x 0.02 = 6.80 NZD, i.e. 0.4% of equity — under budget, never over.
        """
        gate = RiskGate(manager())
        out = entry(gate, equity=1700.0)
        assert out.approved
        assert out.lots == pytest.approx(0.02)
        assert out.risk_amount == pytest.approx(6.80)

    def test_no_stop_is_refused_rather_than_guessed(self):
        gate = RiskGate(manager())
        out = entry(gate, equity=1700.0, stop=None)
        assert not out.approved and out.code == VetoCode.SIZING_REFUSED.value
        assert "no stop" in out.reason


# --------------------------------------------------------------------------- #
# The kill switch reaches the position
# --------------------------------------------------------------------------- #

class TestTheKillSwitchReachesTheGate:
    """Every case here seeds the peak first.

    **The halt is measured from the high-water mark**, so a switch that has never been told the
    peak cannot see a drawdown at all: its first `drawdown()` call *becomes* the peak. The
    engine seeds it with the opening balance, and these tests do the same — without that, every
    one of them would pass a broken implementation that never halted anything.
    """

    def test_a_halted_book_refuses_new_entries(self):
        """Peak 1700, equity 1360 -> a 20% drawdown, past the 15% hard halt."""
        gate = RiskGate(manager())
        gate.equity_changed(1700.0)
        out = entry(gate, equity=1360.0)
        assert not out.approved
        assert out.code == VetoCode.KILL_SWITCH.value
        assert "hard limit" in out.reason

    def test_the_caution_tier_reduces_the_position_it_authorises(self):
        """A 6% drawdown is the CAUTION tier (x0.75), and the reduction must reach the lots.

        Sized 0.02 lots, then x0.75 = 0.015 -> rounded DOWN to the 0.01 step. If the factor
        were merely *carried* in the verdict instead of applied, this would still be 0.02, and
        the veto log would show a reduction that never happened.
        """
        gate = RiskGate(manager())
        gate.equity_changed(1700.0)
        out = entry(gate, equity=1598.0)      # 1700 -> 1598 is a 6.0% drawdown
        assert out.approved
        assert out.lots == pytest.approx(0.01)
        assert "caution" in out.reason

    def test_a_reduction_below_the_minimum_is_refused(self):
        """equity 700 with a peak of 740 is a 5.4% drawdown -> CAUTION x0.75.

        Sized 0.01 lots (700 x 0.005 / 340 = 0.0103), and 0.75 x 0.01 = 0.0075 rounds down to
        zero. Scaling *down* is not available below the 0.01 minimum, so the entry is refused
        with the reason naming the tier rather than silently trading the unreduced size.
        """
        gate = RiskGate(manager())
        gate.equity_changed(740.0)
        out = entry(gate, equity=700.0)
        assert not out.approved
        assert out.code == VetoCode.SIZING_REFUSED.value
        assert "caution" in out.reason

    def test_recovery_re_arms_only_after_the_cooldown(self):
        """Hysteresis is load-bearing: a switch that un-halts itself instantly is not one."""
        gate = RiskGate(manager(kill_switch=KillSwitch(config=KillSwitchConfig(
            cooldown_trades=5))))
        gate.equity_changed(1700.0)
        assert entry(gate, equity=1300.0).code == VetoCode.KILL_SWITCH.value  # 23.5% dd
        # Equity returns to the peak, but the cooldown has not elapsed.
        still = entry(gate, equity=1700.0)
        assert still.code == VetoCode.KILL_SWITCH.value


# --------------------------------------------------------------------------- #
# The R-4.4 windows, enforced in the run rather than only in the config
# --------------------------------------------------------------------------- #

class TestWindowVetoesReachTheGate:

    def test_the_rollover_window_is_refused(self):
        """21:00 UTC is the broker's own `swapTime`, so an order there is inside the window.

        The engine has its own `avoid_rollover` config for this; the gate enforces it from the
        live risk layer, which is the path a real order takes.
        """
        gate = RiskGate(manager())
        out = entry(gate, equity=1700.0, when=at(h=21))
        assert not out.approved
        assert out.code == VetoCode.ROLLOVER_WINDOW.value

    def test_the_weekly_open_is_refused_when_the_data_shows_a_gap(self):
        """The first bar after a 48-hour break: `previous_bar` is what tells it so.

        Detected from the data rather than from a hardcoded weekday, because the week opens at
        the broker's 17:00-New-York rollover and that instant moves with US DST. The threshold
        is inclusive — 48 hours exactly is a week boundary, not a long weekend.
        """
        gate = RiskGate(manager())
        out = entry(gate, equity=1700.0, when=at(h=10),
                    history=self._two_bars_across_a_weekend())
        assert out.approved, "premise: the gap rule needs previous_bar, not history"
        out = gate.evaluate(symbol="EURUSD", direction=Direction.LONG, entry_price=1.10000,
                            stop_price=1.09800, when=at(d=10, h=10), equity=1700.0,
                            costs=eurusd(), history=(), previous_bar=at(d=8, h=10))
        assert not out.approved
        assert out.code == VetoCode.WEEKLY_OPEN.value

    @staticmethod
    def _two_bars_across_a_weekend():
        return [Candle("EURUSD", Timeframe.H4, 1.1, 1.1, 1.1, 1.1, 1.0, at(d=8, h=21)),
                Candle("EURUSD", Timeframe.H4, 1.1, 1.1, 1.1, 1.1, 1.0, at(d=10, h=10))]


# --------------------------------------------------------------------------- #
# The spread veto
# --------------------------------------------------------------------------- #

class TestSpreadVeto:

    def test_a_wide_hour_is_refused_against_a_trailing_median(self):
        """20:00 costs 10.0 pips; the trailing median is 1.1; 10 > 2 x 1.1 -> veto."""
        gate = RiskGate(manager(lookup=HourSpread()))
        history = [Candle("EURUSD", Timeframe.H4, 1.1, 1.1, 1.1, 1.1, 1.0,
                          at(h=10) + timedelta(hours=i)) for i in range(60)]
        out = entry(gate, equity=1700.0, when=at(h=20), history=history)
        assert not out.approved
        assert out.code == VetoCode.SPREAD_TOO_WIDE.value
        assert "trailing median" in out.reason

    def test_a_calm_hour_with_the_same_history_is_not_refused(self):
        gate = RiskGate(manager(lookup=HourSpread()))
        history = [Candle("EURUSD", Timeframe.H4, 1.1, 1.1, 1.1, 1.1, 1.0,
                          at(h=10) + timedelta(hours=i)) for i in range(60)]
        out = entry(gate, equity=1700.0, when=at(h=10), history=history)
        assert out.approved

    def test_without_enough_history_the_rule_has_no_opinion(self):
        """A median of one bar is not a trailing median, so the rule is skipped — and the
        run says so by not counting a veto that never happened."""
        gate = RiskGate(manager(lookup=HourSpread()))
        out = entry(gate, equity=1700.0, when=at(h=20),
                    history=[Candle("EURUSD", Timeframe.H4, 1, 1, 1, 1, 1.0, at(h=10))])
        assert out.approved
        assert VetoCode.SPREAD_TOO_WIDE.value not in gate.counts

    def test_the_trailing_window_excludes_the_bar_being_judged(self):
        """trailing_window=2 over history [calm, calm, DEAR]:
        exclusive (correct) -> median(calm, calm)      = 1.1
        inclusive (wrong)    -> median(calm, dear)     = 5.05
        So the returned number pins which one it is."""
        gate = RiskGate(manager(lookup=HourSpread()), trailing_window=2)
        history = [Candle("EURUSD", Timeframe.H4, 1, 1, 1, 1, 1.0, at(h=10)),
                   Candle("EURUSD", Timeframe.H4, 1, 1, 1, 1, 1.0, at(h=11)),
                   Candle("EURUSD", Timeframe.H4, 1, 1, 1, 1, 1.0, at(h=20))]
        request = EntryRequest(symbol="EURUSD", direction=Direction.LONG, entry_price=1.1,
                               stop_price=1.098, when=at(h=20), equity=1700.0,
                               costs=eurusd(), history=history)
        assert gate._trailing_spread(request) == pytest.approx(1.1)


# --------------------------------------------------------------------------- #
# One leverage, one margin ceiling (the duplication that made one of them dead code)
# --------------------------------------------------------------------------- #

class TestTheMarginCeiling:

    def test_the_ceiling_reads_the_configured_leverage(self):
        """0.04 lots at 1.10000 = 4,400 USD notional = 7,480 NZD.

        margin at 20:1 = 374 NZD, inside the 25% ceiling (425 on 1700) -> allowed.
        margin at 10:1 = 748 NZD, outside it                                   -> vetoed.
        Before this change the manager hardcoded 20.0 regardless, so the second case could
        not fire at all while the sizer was free to use another leverage.
        """
        twenty = manager(leverage=20.0)
        ten = manager(leverage=10.0)
        kwargs = dict(symbol="EURUSD", direction="long", equity=1700.0, lots=0.04,
                      risk_amount=6.80, entry_price=1.10000, when=at(h=10))
        assert twenty.evaluate(**kwargs).approved
        refused = ten.evaluate(**kwargs)
        assert not refused.approved
        assert refused.code == VetoCode.MARGIN_EXCEEDED

    def test_the_sizer_and_the_manager_never_disagree_on_margin(self):
        """Define the rule once: at the SAME leverage, a size the sizer approves must not then
        be vetoed for margin. Grid over stops and equities, since that is what moves the ratio
        (margin/equity = entry_price x f / (leverage x stop_distance))."""
        for leverage in (10.0, 20.0, 30.0):
            mgr = manager(leverage=leverage)
            budget = RiskBudget(leverage=leverage)
            for equity in (1700.0, 5000.0, 25000.0):
                for pips in (5, 10, 20, 50, 200):
                    stop = 1.10000 - pips * 0.0001
                    decision = size_position(equity=equity, entry_price=1.10000,
                                             stop_price=stop, costs=eurusd(),
                                             account_rate=RATE, budget=budget)
                    if not decision.approved:
                        continue
                    verdict = mgr.evaluate(
                        symbol="EURUSD", direction="long", equity=equity, lots=decision.lots,
                        risk_amount=decision.risk_amount, entry_price=1.10000, when=at(h=10))
                    assert verdict.code != VetoCode.MARGIN_EXCEEDED, (
                        f"the sizer approved {decision.lots} lots at {leverage}:1 on "
                        f"{equity} but the manager vetoed it for margin")


# --------------------------------------------------------------------------- #
# The book
# --------------------------------------------------------------------------- #

class TestBookMaintenance:

    def test_positions_are_added_and_removed(self):
        gate = RiskGate(manager())
        gate.position_opened("EURUSD", "long", 0.02, 6.80)
        assert [p.symbol for p in gate.manager.open_positions] == ["EURUSD"]
        gate.position_closed("EURUSD", 1700.0)
        assert gate.manager.open_positions == []

    def test_equity_changes_move_the_kill_switch_peak(self):
        gate = RiskGate(manager())
        gate.equity_changed(2000.0)
        gate.equity_changed(1800.0)
        assert gate.manager.kill_switch.peak_equity == 2000.0
        # 10% from the peak, which a from-start measure would miss entirely.
        assert gate.manager.kill_switch.drawdown(1800.0) == pytest.approx(0.10)


# --------------------------------------------------------------------------- #
# Every refusal is labelled
# --------------------------------------------------------------------------- #

class TestRefusalsAreLabelled:

    def test_no_refusal_is_ever_unlabelled(self):
        """An unlabelled refusal is indistinguishable from a bug, so the code is required.

        `VetoCode` is the contract; anything outside it fails here rather than appearing in a
        report as a mystery. The kill-switch case seeds the peak, because a switch that has
        never been told the high-water mark cannot see a drawdown at all.
        """
        known = {code.value for code in VetoCode} | {"vetoed"}
        gate = RiskGate(manager())
        gate.equity_changed(1700.0)
        cases = [
            dict(equity=100.0),                              # sizing refused
            dict(equity=1700.0, stop=None),                   # no stop
            dict(equity=1300.0),                              # kill switch
            dict(equity=1700.0, when=at(h=21)),               # rollover window
        ]
        for case in cases:
            out = entry(gate, **case)
            assert not out.approved
            assert out.code in known, f"{out.code!r} is not a VetoCode"
            assert out.reason.strip(), "a refusal must carry a reason"

    def test_the_counts_sum_to_the_refusals(self):
        gate = RiskGate(manager())
        gate.equity_changed(1700.0)
        entry(gate, equity=1700.0)          # approved
        entry(gate, equity=100.0)           # refused
        entry(gate, equity=1300.0)          # refused
        assert gate.approved == 1
        assert sum(gate.counts.values()) == 2


# --------------------------------------------------------------------------- #
# Engine integration
# --------------------------------------------------------------------------- #

class Scripted(Strategy):
    """Emits one signal on the bar whose timestamp matches."""

    name = "scripted"

    def __init__(self, on: datetime, symbol: str = "EURUSD") -> None:
        super().__init__(symbols=[symbol], timeframe=Timeframe.H4)
        self.on = on

    def get_required_history_length(self) -> int:
        return 1

    def on_bar(self, candle, history):
        if candle.timestamp != self.on:
            return []
        return [self.signal(symbol=candle.symbol, direction=Direction.LONG, strength=1.0,
                            timestamp=candle.timestamp,
                            suggested_sl=candle.close - 0.0020,
                            suggested_tp=candle.close + 0.0100)]


def bars():
    start = at(h=9)
    return [Candle("EURUSD", Timeframe.H4, 1.1000, 1.1010, 1.0990, 1.1000, 1.0,
                   start + timedelta(hours=4 * i)) for i in range(6)]


class RecordingGate:
    """A gate that answers by rule and records every interaction with the engine."""

    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.requests: list[EntryRequest] = []
        self.opened: list[tuple] = []
        self.closed: list[tuple] = []
        self.equity: list[float] = []

    def evaluate(self, **kwargs) -> EntryOutcome:
        self.requests.append(EntryRequest(**kwargs))
        if self.approve:
            return EntryOutcome(True, 0.01, 3.40, "", "stub approval")
        return EntryOutcome.refuse(VetoCode.HEAT_EXCEEDED, "stub refusal")

    def position_opened(self, symbol, direction, lots, risk_amount) -> None:
        self.opened.append((symbol, direction, lots, risk_amount))

    def position_closed(self, symbol, equity) -> None:
        self.closed.append((symbol, equity))

    def equity_changed(self, equity) -> None:
        self.equity.append(equity)


class TestEngineIntegration:

    def test_the_gate_decides_instead_of_the_sizing_callable(self):
        gate = RecordingGate(approve=True)
        series = bars()
        result = run_backtest({"EURUSD": series}, Scripted(series[0].timestamp),
                              model(),
                              BacktestConfig(initial_balance=1700.0, fixed_lots=99.0),
                              gate=gate)
        assert len(result.trades) == 1
        # 99 flat lots would be the placeholder size; the gate said 0.01, and that must win.
        assert result.trades[0].lots == pytest.approx(0.01)
        assert result.gate_checks == 1

    def test_a_refusing_gate_produces_no_trades_and_a_counted_reason(self):
        gate = RecordingGate(approve=False)
        series = bars()
        result = run_backtest({"EURUSD": series}, Scripted(series[0].timestamp),
                              model(), BacktestConfig(initial_balance=1700.0), gate=gate)
        assert result.trades == []
        assert result.gate_checks == 1
        assert result.gate_vetoes == {VetoCode.HEAT_EXCEEDED.value: 1}

    def test_every_position_opened_is_closed_through_the_gate(self):
        """A hook on three of four exit paths is how a book count goes quietly wrong."""
        gate = RecordingGate(approve=True)
        series = bars()
        run_backtest({"EURUSD": series}, Scripted(series[0].timestamp), model(),
                     BacktestConfig(initial_balance=1700.0), gate=gate)
        assert len(gate.opened) == 1
        assert len(gate.closed) == 1
        assert gate.closed[0][0] == "EURUSD"

    def test_the_gate_sees_the_bar_history_and_the_previous_bar(self):
        gate = RecordingGate(approve=True)
        series = bars()
        run_backtest({"EURUSD": series}, Scripted(series[0].timestamp), model(),
                     BacktestConfig(initial_balance=1700.0), gate=gate)
        request = gate.requests[0]
        assert request.when == series[0].timestamp
        assert len(request.history) == 1, "the signal fires on bar 0 of a 1-bar warm-up"
        # No earlier bar exists, so the weekly-open rule is told there is none rather than
        # being handed the last bar of the series and inventing a gap.
        assert request.previous_bar is None

    def test_switching_the_gate_on_changes_nothing_when_it_approves_the_placeholder(self):
        """Behaviour preservation, stated as a measurement: an approving gate that returns the
        same size produces byte-identical trades to the existing path."""
        series = bars()
        baseline = run_backtest({"EURUSD": series}, Scripted(series[0].timestamp), model(),
                                BacktestConfig(initial_balance=1700.0), sizing=lambda *a: 0.01)
        gated = run_backtest({"EURUSD": series}, Scripted(series[0].timestamp), model(),
                             BacktestConfig(initial_balance=1700.0), gate=RecordingGate(True))
        assert [(t.entry_time, t.entry_fill, t.exit_fill, t.net) for t in baseline.trades] == \
               [(t.entry_time, t.entry_fill, t.exit_fill, t.net) for t in gated.trades]
