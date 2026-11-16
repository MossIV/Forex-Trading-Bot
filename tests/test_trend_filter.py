"""The trend filter: does it veto against the trend, and can it see the future?

Two things are being protected. The first is ordinary behaviour — a long signal in a
downtrend must be refused, and a flat higher timeframe must not silently pass everything.
The second is the look-ahead guard, now tested at the **filter** level rather than only on the
series: a verdict at time `t` must not change when the future is appended. If that ever fails,
every number this filter produces is worthless, so it is asserted directly.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Candle, Direction, Signal, Timeframe
from core.timeframe_context import HigherTimeframeSeries
from strategies.trend_filter import TrendFilter

START = datetime(2026, 5, 1, 21, tzinfo=timezone.utc)


def d1(index: int, close: float) -> Candle:
    return Candle(symbol="EURUSD", timeframe=Timeframe.D1, open=close - 0.001,
                  high=close + 0.002, low=close - 0.002, close=close, volume=100.0,
                  timestamp=START + timedelta(days=index))


def h4(stamp: str) -> Candle:
    moment = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
    return Candle(symbol="EURUSD", timeframe=Timeframe.H4, open=1.1000, high=1.1010,
                  low=1.0990, close=1.1000, volume=100.0, timestamp=moment)


def signal(direction: Direction) -> Signal:
    return Signal(symbol="EURUSD", direction=direction, strength=1.0,
                  timeframe=Timeframe.H4, strategy_id="test",
                  timestamp=datetime(2026, 5, 20, 13, tzinfo=timezone.utc),
                  suggested_sl=1.0900, suggested_tp=1.1100)


def series(closes: list[float]) -> HigherTimeframeSeries:
    return HigherTimeframeSeries.build([d1(i, c) for i, c in enumerate(closes)], Timeframe.D1)


RISING = [1.1000 + i * 0.0010 for i in range(20)]
FALLING = [1.1000 - i * 0.0010 for i in range(20)]
FLAT = [1.1000] * 20

#: An H4 bar that closes AFTER the RISING fixture's last daily bar, so bars appended to the
#: series are genuinely in the future at decision time. Getting this wrong is easy and it
#: silently turns the guard test into a no-op — the first version of this file did exactly
#: that, appending "future" bars that had already closed.
LATER = "2026-05-21T13:00"

#: A decision moment after the LAST fixture bar has closed, for tests that need the whole
#: fixture history visible. `LATER` deliberately sits one bar short of that.
AFTER_LAST = "2026-05-22T13:00"


def filter_for(closes: list[float], **kwargs) -> TrendFilter:
    return TrendFilter(series(closes), ema_period=5, slope_lookback=2, **kwargs)


class TestDirectionalVerdicts:
    def test_a_long_with_a_rising_higher_timeframe_is_allowed(self):
        verdict = filter_for(RISING).judge(signal(Direction.LONG), h4(LATER))
        assert verdict.allowed
        assert verdict.reason == "with_higher_trend"

    def test_a_short_with_a_falling_higher_timeframe_is_allowed(self):
        verdict = filter_for(FALLING).judge(signal(Direction.SHORT), h4(LATER))
        assert verdict.allowed

    def test_a_long_against_a_falling_higher_timeframe_is_vetoed(self):
        """The defect this filter exists to fix."""
        verdict = filter_for(FALLING).judge(signal(Direction.LONG), h4(LATER))
        assert not verdict.allowed
        assert verdict.reason == "against_higher_slope"

    def test_a_short_against_a_rising_higher_timeframe_is_vetoed(self):
        verdict = filter_for(RISING).judge(signal(Direction.SHORT), h4(LATER))
        assert not verdict.allowed
        assert verdict.reason == "against_higher_slope"

    def test_a_flat_higher_timeframe_vetoes_both_ways(self):
        """"No trend" is not permission. The filter has nothing in favour, so it refuses."""
        for direction in (Direction.LONG, Direction.SHORT):
            verdict = filter_for(FLAT).judge(signal(direction), h4(LATER))
            assert not verdict.allowed, direction
            assert verdict.reason == "higher_flat"

    def test_the_verdict_explains_itself(self):
        verdict = filter_for(RISING).judge(signal(Direction.LONG), h4(LATER))
        assert verdict.detail["higher"] == "D1"
        assert "slope" in verdict.detail
        assert "higher_as_of" in verdict.detail


class TestNotEnoughHistory:
    def test_no_opinion_rather_than_a_default_trend(self):
        """At the start of a backtest there is no trend to have an opinion about."""
        verdict = filter_for(RISING[:4]).judge(signal(Direction.LONG), h4(LATER))
        assert verdict.allowed, "no opinion must not veto — it would refuse the whole warm-up"
        assert verdict.reason == "no_opinion"

    def test_no_closed_bar_at_all_is_no_opinion(self):
        verdict = filter_for(RISING).judge(signal(Direction.LONG), h4("2026-05-01T01:00"))
        assert verdict.allowed
        assert verdict.reason == "no_opinion"


class TestSwitches:
    def test_the_price_side_switch_decides(self):
        """Same fixture, one switch toggled — so the switch is what changed the verdict.

        A dip below the EMA: `require_slope` is off, so price side is the only gate in play.
        """
        closes = [1.1000 + i * 0.0010 for i in range(19)] + [1.0950]

        def build(**kwargs):
            return TrendFilter(series(closes), ema_period=5, slope_lookback=2, **kwargs)

        strict = build(require_slope=False, require_price_side=True)
        loose = build(require_slope=False, require_price_side=False)
        assert not strict.judge(signal(Direction.LONG), h4(AFTER_LAST)).allowed
        assert strict.judge(signal(Direction.LONG), h4(AFTER_LAST)).reason == \
            "wrong_side_of_higher_ema"
        assert loose.judge(signal(Direction.LONG), h4(AFTER_LAST)).allowed

    def test_the_slope_switch_decides(self):
        """A falling higher timeframe, price side switched off: slope is the only gate."""
        def build(**kwargs):
            return TrendFilter(series(FALLING), ema_period=5, slope_lookback=2, **kwargs)

        strict = build(require_slope=True, require_price_side=False)
        loose = build(require_slope=False, require_price_side=False)
        assert not strict.judge(signal(Direction.LONG), h4(AFTER_LAST)).allowed
        assert strict.judge(signal(Direction.LONG), h4(AFTER_LAST)).reason == \
            "against_higher_slope"
        assert loose.judge(signal(Direction.LONG), h4(AFTER_LAST)).allowed

    def test_a_deadband_rejects_a_weak_slope(self):
        """A barely-moving EMA is not a trend, and min_slope is how that is expressed."""
        gentle = [1.1000 + i * 0.00001 for i in range(20)]
        assert filter_for(gentle, min_slope=0.0).judge(
            signal(Direction.LONG), h4(LATER)).allowed
        assert not filter_for(gentle, min_slope=0.001).judge(
            signal(Direction.LONG), h4(LATER)).allowed

    def test_bad_parameters_are_refused_at_construction(self):
        with pytest.raises(ValueError):
            TrendFilter(series(RISING), ema_period=0)
        with pytest.raises(ValueError):
            TrendFilter(series(RISING), slope_lookback=0)


class TestTheGuardAtFilterLevel:
    """The property that makes multi-timeframe safe, asserted on the filter itself."""

    def test_appending_the_future_does_not_change_the_verdict(self):
        """A rising history, then a collapse that has not happened yet at decision time."""
        moment = h4(LATER)
        now = filter_for(RISING).judge(signal(Direction.LONG), moment)
        future_crash = filter_for(RISING + [0.5000] * 10).judge(signal(Direction.LONG), moment)
        future_moon = filter_for(RISING + [9.0000] * 10).judge(signal(Direction.LONG), moment)

        assert now.allowed == future_crash.allowed == future_moon.allowed
        assert now.detail["slope"] == future_crash.detail["slope"] == future_moon.detail["slope"]
        assert now.detail["higher_as_of"] == future_crash.detail["higher_as_of"]

    def test_that_guard_test_is_not_a_no_op(self):
        """Prove the appended bars CAN move a verdict, so the test above means something.

        The first version of this file appended "future" bars that had already closed at the
        decision moment — the filter used them, correctly, and the guard test passed while
        testing nothing. This asserts the fixture is capable of failing: move the decision
        moment past the collapse and the verdict must flip.
        """
        collapse = RISING + [0.5000] * 10
        # Long after the collapse has closed, a long signal must now be refused.
        late = h4("2026-06-15T13:00")
        assert filter_for(RISING).judge(signal(Direction.LONG), late).allowed, \
            "the rising-only series should allow a long"
        verdict = filter_for(collapse).judge(signal(Direction.LONG), late)
        assert not verdict.allowed, \
            "the collapse must be visible once it has genuinely closed — otherwise the " \
            "guard test above is vacuous"

    def test_the_filter_uses_the_previous_daily_bar_not_the_forming_one(self):
        """At H4 13:00 the daily bar covering that day is still open and must be invisible."""
        closes = RISING + [9.0000]      # the in-progress day is a moonshot
        verdict = filter_for(closes).judge(signal(Direction.LONG), h4(LATER))
        used = datetime.strptime(verdict.detail["higher_as_of"], "%Y-%m-%d %H:%M").replace(
            tzinfo=timezone.utc)
        decision = datetime.fromisoformat(LATER).replace(tzinfo=timezone.utc) + timedelta(hours=4)
        assert used < decision, "the filter read a bar that had not closed yet"
        # And specifically not the moonshot: the trend it saw is still the rising one.
        assert verdict.allowed and verdict.reason == "with_higher_trend"

    def test_a_verdict_is_stable_while_stepping_within_a_day(self):
        """Two H4 bars inside the same day must see the same daily bar."""
        morning = filter_for(RISING).judge(signal(Direction.LONG), h4("2026-06-15T01:00"))
        afternoon = filter_for(RISING).judge(signal(Direction.LONG), h4("2026-06-15T13:00"))
        assert morning.detail["higher_as_of"] == afternoon.detail["higher_as_of"]
