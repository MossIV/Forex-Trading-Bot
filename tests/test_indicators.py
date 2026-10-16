"""Indicator tests — pure functions, exact values.

Warm-up behaviour gets specific attention: an indicator that reports a value before
it has enough history is silently wrong, and every strategy built on it inherits the
error.
"""

from __future__ import annotations

import pytest

from strategies.indicators import (
    atr,
    bollinger_bands,
    ema,
    rsi,
    sma,
    standard_deviation,
    true_range,
)


class TestSma:
    def test_known_values(self):
        result = sma([1, 2, 3, 4, 5], 3)
        assert result == [None, None, pytest.approx(2.0), pytest.approx(3.0), pytest.approx(4.0)]

    def test_warmup_is_none_not_a_number(self):
        assert sma([1, 2, 3, 4], 3)[:2] == [None, None]

    def test_length_matches_input(self):
        assert len(sma(list(range(50)), 10)) == 50

    def test_insufficient_data_raises(self):
        with pytest.raises(ValueError, match="at least"):
            sma([1, 2], 5)

    def test_bad_period_raises(self):
        with pytest.raises(ValueError, match="period"):
            sma([1, 2, 3], 0)

    def test_constant_series(self):
        assert sma([7.0] * 10, 5)[-1] == pytest.approx(7.0)


class TestEma:
    def test_seeded_with_sma(self):
        values = [1, 2, 3, 4, 5]
        result = ema(values, 3)
        assert result[2] == pytest.approx(2.0)      # SMA of the first three

    def test_reacts_faster_than_sma(self):
        # A single new bar: the EMA weights it more heavily than a flat average does.
        # (Over several bars a step change actually favours the SMA, because the
        # window drops the old values wholesale while the EMA still converges.)
        values = [1.0] * 20 + [10.0]
        assert ema(values, 5)[-1] > sma(values, 5)[-1]

    def test_warmup_is_none(self):
        assert ema(list(range(20)), 5)[:4] == [None, None, None, None]


class TestTrueRange:
    def test_first_bar_has_no_previous_close(self):
        ranges = true_range([1.1, 1.2], [1.0, 1.1], [1.05, 1.15])
        assert ranges[0] is None

    def test_uses_the_widest_of_the_three_measures(self):
        # high-low = 0.1; |high-prev_close| = 0.2 -> the gap wins
        ranges = true_range([1.0, 1.2], [1.0, 1.1], [1.0, 1.15])
        assert ranges[1] == pytest.approx(0.2)

    def test_mismatched_lengths_raise(self):
        with pytest.raises(ValueError, match="same length"):
            true_range([1, 2, 3], [1, 2], [1, 2, 3])


class TestAtr:
    def test_needs_period_plus_one_bars(self):
        # The classic off-by-one: the first true range needs a previous close.
        with pytest.raises(ValueError, match="at least"):
            atr([1.0] * 5, [1.0] * 5, [1.0] * 5, 5)

    def test_warmup_length(self):
        values = [1.0] * 40
        result = atr(values, values, values, 14)
        assert result[:14] == [None] * 14
        assert result[14] is not None

    def test_constant_series_gives_zero(self):
        values = [1.0] * 40
        assert atr(values, values, values, 14)[-1] == pytest.approx(0.0)

    def test_tracks_the_range_of_a_steady_trend(self):
        highs = [1.0 + i * 0.001 + 0.002 for i in range(40)]
        lows = [1.0 + i * 0.001 for i in range(40)]
        closes = [1.0 + i * 0.001 + 0.001 for i in range(40)]
        value = atr(highs, lows, closes, 14)[-1]
        assert value is not None and value > 0


class TestBollinger:
    def test_middle_band_is_the_sma(self):
        values = list(range(1, 41))
        upper, middle, lower = bollinger_bands(values, 20, 2.0)
        assert middle[-1] == pytest.approx(sma(values, 20)[-1])

    def test_bands_straddle_the_middle(self):
        values = [1.0 + (i % 5) * 0.001 for i in range(40)]
        upper, middle, lower = bollinger_bands(values, 20, 2.0)
        assert upper[-1] > middle[-1] > lower[-1]

    def test_flat_series_has_zero_width(self):
        upper, middle, lower = bollinger_bands([5.0] * 30, 20, 2.0)
        assert upper[-1] == pytest.approx(5.0)
        assert lower[-1] == pytest.approx(5.0)

    def test_wider_multiplier_widens_the_bands(self):
        values = [1.0 + (i % 7) * 0.002 for i in range(40)]
        narrow = bollinger_bands(values, 20, 1.0)
        wide = bollinger_bands(values, 20, 3.0)
        assert (wide[0][-1] - wide[2][-1]) > (narrow[0][-1] - narrow[2][-1])


class TestStandardDeviation:
    def test_known_value(self):
        # population sd of [2,4,4,4,5,5,7,9] is 2.0
        assert standard_deviation([2, 4, 4, 4, 5, 5, 7, 9], 8)[-1] == pytest.approx(2.0)

    def test_constant_series_is_zero(self):
        assert standard_deviation([3.0] * 10, 5)[-1] == pytest.approx(0.0)


class TestRsi:
    def test_all_gains_saturates_at_100(self):
        values = [float(i) for i in range(1, 30)]
        assert rsi(values, 14)[-1] == pytest.approx(100.0)

    def test_all_losses_saturates_at_zero(self):
        values = [float(i) for i in range(30, 1, -1)]
        assert rsi(values, 14)[-1] == pytest.approx(0.0)

    def test_warmup(self):
        assert rsi(list(range(30)), 14)[:14] == [None] * 14

    def test_insufficient_data_raises(self):
        with pytest.raises(ValueError, match="at least"):
            rsi([1.0, 2.0], 14)
