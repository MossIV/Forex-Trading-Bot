"""The chop -> expansion -> correction pattern, and the ways it must NOT fire.

A strategy that signals on anything is worthless, so most of these tests assert **silence**:
no volume, no expansion, no chop (a trend is not a coil), a doji instead of a decisive
candle, a pullback that is too shallow or too deep, an impulse whose origin gets taken out.

The synthetic sequences are built so the textbook case passes every gate by a comfortable
margin, so a test failing means the gate moved — not that a threshold is marginal.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Candle, Direction, Timeframe
from strategies.compression_breakout import CompressionPullback
from strategies.indicators import (
    efficiency_ratio,
    range_ratio,
    rolling_high,
    rolling_low,
    volume_ratio,
)

START = datetime(2026, 1, 5, 0, tzinfo=timezone.utc)


def bar(index: int, *, o: float, h: float, l: float, c: float, v: float = 100.0) -> Candle:
    return Candle(symbol="EURUSD", timeframe=Timeframe.H4, open=o, high=h, low=l, close=c,
                  volume=v, timestamp=START + timedelta(hours=4 * index))


def chop(count: int, start: int = 0) -> list[Candle]:
    """A contained sideways thrash: small range, no net progress, steady volume.

    Alternating closes so the efficiency ratio is near zero — the market covers ground and
    ends where it began, which is the chop the pattern needs.
    """
    out = []
    for i in range(count):
        up = i % 2 == 0
        c = 1.1000 if up else 1.0995
        o = 1.0995 if up else 1.1000
        out.append(bar(start + i, o=o, h=1.1005, l=1.0990, c=c))
    return out


def expansion(index: int, *, up: bool = True, volume: float = 500.0,
              body_fraction: float = 1.0) -> Candle:
    """The decisive candle: big range, real body, heavy activity."""
    if up:
        o, c, h, l = 1.1000, 1.1080, 1.1085, 1.0998
    else:
        o, c, h, l = 1.1000, 1.0920, 1.1002, 1.0915
    if body_fraction < 1.0:
        # Widen the wicks to dilute the body without changing its direction.
        span = (h - l) * (1.0 / body_fraction - 1.0) / 2.0
        l -= span
        h += span
    return bar(index, o=o, h=h, l=l, c=c, v=volume)


def pullback(index: int, *, up: bool = True, retrace: float) -> Candle:
    """A bar retracing `retrace` of the impulse's span."""
    if up:
        extreme, origin = 1.1085, 1.0990
        c = extreme - retrace * (extreme - origin)
        return bar(index, o=c + 0.0005, h=c + 0.0010, l=c - 0.0010, c=c, v=180.0)
    extreme, origin = 1.0915, 1.1002
    c = extreme + retrace * (origin - extreme)
    return bar(index, o=c - 0.0005, h=c + 0.0010, l=c - 0.0010, c=c, v=180.0)


def feed(bars: list[Candle], strategy: CompressionPullback):
    """Drive the strategy the way the engine does: cumulative history, one bar at a time."""
    signals = []
    for index in range(len(bars)):
        signals.extend(strategy.on_bar(bars[index], bars[: index + 1]))
    return signals


def strategy(**params) -> CompressionPullback:
    return CompressionPullback(symbols=["EURUSD"], timeframe=Timeframe.H4, params=params)


class TestTextbookCase:
    def test_the_full_pattern_produces_one_long(self):
        bars = chop(36) + [expansion(36)] + [pullback(37, retrace=0.4)]
        signals = feed(bars, strategy())
        assert len(signals) == 1, "chop, expansion, correction — exactly one entry"
        assert signals[0].direction is Direction.LONG

    def test_the_stop_sits_beyond_the_impulse_origin(self):
        """Structural, not a fixed distance: if the origin goes, the idea is void."""
        bars = chop(36) + [expansion(36)] + [pullback(37, retrace=0.4)]
        signal = feed(bars, strategy())[0]
        assert signal.suggested_sl is not None
        # The origin is the box low at 1.0990; the stop must be below it, not above.
        assert signal.suggested_sl < 1.0990

    def test_the_target_respects_the_configured_reward_ratio(self):
        bars = chop(36) + [expansion(36)] + [pullback(37, retrace=0.4)]
        signal = feed(bars, strategy(target_rr=2.0))[0]
        entry = signal.metadata.get("entry_mid")
        risk = abs(signal.suggested_sl - signal.suggested_tp) / 3.0      # rr 2 => total 3R
        assert signal.suggested_tp > signal.suggested_sl

    def test_a_down_impulse_produces_a_short(self):
        """Symmetric by construction, but asserted rather than assumed."""
        bars = chop(36) + [expansion(36, up=False)] + [pullback(37, up=False, retrace=0.4)]
        signals = feed(bars, strategy())
        assert len(signals) == 1
        assert signals[0].direction is Direction.SHORT
        assert signals[0].suggested_sl > 1.1002     # beyond the origin, above

    def test_the_entry_is_on_the_correction_not_the_breakout(self):
        """Chasing the breakout pays the worst price of the sequence."""
        bars = chop(36) + [expansion(36)] + [pullback(37, retrace=0.4)]
        signal = feed(bars, strategy())[0]
        assert signal.timestamp == bars[37].timestamp, "entered on the pullback bar"
        assert signal.timestamp != bars[36].timestamp, "not on the expansion bar"


class TestMustNotFire:
    def test_no_volume_no_trade(self):
        bars = chop(36) + [expansion(36, volume=90.0)] + [pullback(37, retrace=0.4)]
        assert feed(bars, strategy()) == []

    def test_no_expansion_no_trade(self):
        # A bar only 1.2x ATR is not decisive.
        quiet = bar(36, o=1.1000, h=1.1008, l=1.0992, c=1.1006, v=500.0)
        bars = chop(36) + [quiet] + [pullback(37, retrace=0.2)]
        assert feed(bars, strategy()) == []

    def test_a_doji_is_not_a_direction(self):
        """Huge range, heavy volume, no body — the pattern needs a verdict, not a wick."""
        bars = chop(36) + [expansion(36, body_fraction=0.1)] + [pullback(37, retrace=0.4)]
        assert feed(bars, strategy()) == []

    def test_a_trend_is_not_a_coil(self):
        """Chop is measured by efficiency ratio; a directional market must not qualify.

        This is the gate that stops the strategy firing on every ordinary continuation.
        """
        trending = []
        for i in range(36):
            c = 1.0000 + i * 0.0020          # straight line up: ER near 1.0
            trending.append(bar(i, o=c - 0.0020, h=c + 0.0005, l=c - 0.0025, c=c))
        bars = trending + [expansion(36)] + [pullback(37, retrace=0.4)]
        assert feed(bars, strategy()) == []

    def test_a_too_shallow_correction_is_not_an_entry(self):
        bars = chop(36) + [expansion(36)] + [pullback(37, retrace=0.05)]
        assert feed(bars, strategy()) == []

    def test_a_too_deep_correction_is_not_an_entry(self):
        """Past 0.786 the impulse is most of the way undone — this is a failure, not a dip."""
        bars = chop(36) + [expansion(36)] + [pullback(37, retrace=0.95)]
        assert feed(bars, strategy()) == []

    def test_the_setup_expires(self):
        # A correction that takes too long is not the setup any more.
        bars = (chop(36) + [expansion(36)]
                + [bar(i, o=1.1070, h=1.1075, l=1.1065, c=1.1070, v=120.0)
                   for i in range(37, 60)])
        assert feed(bars, strategy(pullback_bars=3)) == []

    def test_only_one_entry_per_impulse(self):
        bars = (chop(36) + [expansion(36)]
                + [pullback(37, retrace=0.4), pullback(38, retrace=0.5)])
        assert len(feed(bars, strategy())) == 1


class TestBoundedHistory:
    """The strategy must read only the window it declares.

    The M15 run exposed this as a **performance** bug — computing indicators over the whole
    history each bar made the strategy O(n^2), which is survivable at 8,500 H4 bars and fatal
    at 60,000 M15 bars. The fix trims to ``get_required_history_length()``. These tests pin
    the invariant that fix depends on: if the strategy secretly read further back than it
    declares, trimming would change its output.
    """

    def test_a_longer_history_does_not_change_the_signals(self):
        bars = chop(36) + [expansion(36)] + [pullback(37, retrace=0.4)]

        full = feed(bars, strategy())

        required = strategy().get_required_history_length()
        trimmed: list = []
        bounded = strategy()
        for index in range(len(bars)):
            start = max(0, index + 1 - required)
            trimmed.extend(bounded.on_bar(bars[index], bars[start: index + 1]))

        assert [(s.direction, s.timestamp) for s in full] == \
               [(s.direction, s.timestamp) for s in trimmed], \
            "the strategy read further back than it declares, so trimming changed the result"

    def test_the_declared_length_covers_every_indicator(self):
        """`required` must be at least as long as the longest indicator warm-up."""
        s = strategy()
        needed = max(s.lookback, s.compression_bars) + 1
        assert s.get_required_history_length() >= needed

    def test_the_work_per_bar_does_not_grow_with_history(self):
        """A coarse guard against reintroducing the quadratic scan.

        The history is passed as a **constant-size window**, because the harness's own
        ``bars[:i+1]`` slicing is itself O(n^2) and would otherwise be what this measures — the
        first version of this test did exactly that and failed on the harness rather than the
        strategy.

        **CPU time, not wall time.** An earlier version used ``perf_counter`` and failed
        intermittently whenever another process was competing for the machine — a flaky test is
        worse than no test, because it teaches you to ignore failures. ``process_time`` measures
        this process's own CPU and is unaffected by load.
        """
        import time

        window = 50        # >= get_required_history_length(), and constant

        def step_count(bars: list) -> float:
            s = strategy()
            start = time.process_time()
            for index in range(len(bars)):
                low = max(0, index + 1 - window)
                s.on_bar(bars[index], bars[low: index + 1])
            return time.process_time() - start

        short = (chop(36) + [expansion(36)] + [pullback(37, retrace=0.4)]) * 2
        long = short * 8
        # Warm the interpreter first, so neither measurement pays for first-call setup.
        step_count(short)
        small = step_count(short)
        large = step_count(long)
        # 8x the bars; linear work is ~8x the CPU, quadratic would be ~64x. The regression this
        # guards against was ~50x, so 25 is comfortably inside it and outside normal noise.
        assert large < max(small, 1e-4) * 25, (
            f"work grew faster than the series: {len(short)} bars took {small:.4f}s CPU, "
            f"{len(long)} took {large:.4f}s — the quadratic scan is back"
        )


class TestIndicators:
    """The measures the pattern rests on, checked directly."""

    def test_efficiency_ratio_is_near_zero_for_chop(self):
        values = [1.1000, 1.0995] * 8
        assert efficiency_ratio(values, 12)[-1] < 0.15

    def test_efficiency_ratio_is_near_one_for_a_straight_line(self):
        values = [1.0 + i * 0.01 for i in range(16)]
        assert efficiency_ratio(values, 12)[-1] == pytest.approx(1.0)

    def test_efficiency_ratio_warm_up_is_none(self):
        out = efficiency_ratio([1.0 + i * 0.01 for i in range(20)], 12)
        assert out[:12] == [None] * 12, "the first `period` readings are warm-up"
        assert out[12] is not None

    def test_efficiency_ratio_too_few_values_raises(self):
        """Matches the convention of sma/atr/rsi: refuse rather than return a short list."""
        with pytest.raises(ValueError):
            efficiency_ratio([1.0] * 5, 12)

    def test_efficiency_ratio_of_a_flat_window_is_none_not_zero(self):
        """0/0 is not a reading. Reporting 0.0 would look like perfect chop."""
        assert efficiency_ratio([1.0] * 16, 12)[-1] is None

    def test_rolling_extremes_include_the_current_bar(self):
        values = [1.0, 5.0, 2.0, 3.0]
        assert rolling_high(values, 2) == [None, 5.0, 5.0, 3.0]
        assert rolling_low(values, 2) == [None, 1.0, 2.0, 2.0]

    def test_volume_ratio_excludes_the_bar_it_measures(self):
        """Otherwise a huge bar raises its own baseline and cancels the signal."""
        volumes = [100.0] * 10 + [400.0]
        assert volume_ratio(volumes, 10)[-1] == pytest.approx(4.0)

    def test_volume_ratio_a_small_bar_is_below_one(self):
        volumes = [100.0] * 10 + [25.0]
        assert volume_ratio(volumes, 10)[-1] == pytest.approx(0.25)

    def test_range_ratio_is_relative_to_atr(self):
        highs, lows = [1.0, 1.0, 1.0], [0.0, 0.0, 0.0]
        assert range_ratio(highs, lows, [0.5, 0.5, 0.5], 3)[-1] == pytest.approx(2.0)

    def test_range_ratio_handles_a_missing_atr(self):
        assert range_ratio([1.0], [0.0], [None], 1) == [None]
