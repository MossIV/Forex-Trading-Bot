"""Trendbar price scaling — a 100x bug that hid behind a coincidence.

The bug: ``trendbars_to_candles`` divided by ``10 ** digits``. cTrader scales trendbar
prices by a **fixed 100000**, so the divisor was right for every 5-digit pair (where
``10 ** digits == 100000``) and wrong by exactly 100x for every 3-digit JPY pair.

It survived a live smoke test that reported "6/6 symbols, digits/pip correct per pair,
OHLC ordered and coherent" — because a price of 15815.0 is perfectly coherent. Coherence
is not correctness; it takes a second source to catch a scale error, which is what the
grid parity check accidentally did.

Every raw value here is copied from a real response from the live demo.
"""

from __future__ import annotations

from datetime import timezone

import pytest

from broker.openapi_client import (
    TRENDBAR_PRICE_SCALE,
    trendbars_to_candles,
)
from core.contracts import Timeframe

MINUTES = 29868300


def bar(low: int, delta_open: int, delta_high: int, delta_close: int, volume: int = 100):
    return {
        "volume": volume,
        "low": low,
        "deltaOpen": delta_open,
        "deltaHigh": delta_high,
        "deltaClose": delta_close,
        "utcTimestampInMinutes": MINUTES,
    }


#: Verbatim from the live demo.
EURUSD_RAW = bar(low=111880, delta_open=273, delta_high=350, delta_close=239, volume=15390)
USDJPY_RAW = bar(low=15791900, delta_open=4500, delta_high=26100, delta_close=23100, volume=34593)


class TestScaleConstant:
    def test_scale_is_one_hundred_thousand(self):
        assert TRENDBAR_PRICE_SCALE == 100_000

    def test_the_scale_is_not_derived_from_digits(self):
        # The whole bug in one assertion: for a 3-digit pair, 10**digits is 1000.
        assert TRENDBAR_PRICE_SCALE != 10 ** 3
        assert TRENDBAR_PRICE_SCALE == 10 ** 5


class TestLiveValues:
    def test_eurusd_five_digit_pair(self):
        candle = trendbars_to_candles("EURUSD", Timeframe.H4, 5, [EURUSD_RAW])[0]
        # (111880 + 239) / 100000
        assert candle.close == pytest.approx(1.12119, abs=1e-9)
        assert candle.low == pytest.approx(1.11880, abs=1e-9)
        assert candle.open == pytest.approx((111880 + 273) / 100000, abs=1e-9)
        assert candle.high == pytest.approx((111880 + 350) / 100000, abs=1e-9)

    def test_usdjpy_three_digit_pair_is_not_a_hundred_times_too_large(self):
        candle = trendbars_to_candles("USDJPY", Timeframe.H4, 3, [USDJPY_RAW])[0]
        # (15791900 + 23100) / 100000
        assert candle.close == pytest.approx(158.15, abs=1e-9)
        assert candle.close < 1000, "a JPY price that needs four digits is a scale bug"

    def test_ohlc_ordering_holds(self):
        candle = trendbars_to_candles("USDJPY", Timeframe.H4, 3, [USDJPY_RAW])[0]
        assert candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high

    def test_timestamp_is_utc(self):
        candle = trendbars_to_candles("EURUSD", Timeframe.H4, 5, [EURUSD_RAW])[0]
        assert candle.timestamp.tzinfo is not None
        assert candle.timestamp.utcoffset() == timezone.utc.utcoffset(None)


class TestDigitsMustNotAffectScaling:
    """The invariant whose violation was invisible for every non-JPY pair."""

    @pytest.mark.parametrize("digits", [0, 2, 3, 4, 5, 6, 8])
    def test_digits_does_not_change_the_result(self, digits):
        candle = trendbars_to_candles("USDJPY", Timeframe.H4, digits, [USDJPY_RAW])[0]
        assert candle.close == pytest.approx(158.15, abs=1e-9), (
            f"digits={digits} changed the price — trendbar scaling is fixed and must "
            f"not depend on the symbol's digits"
        )

    def test_five_and_three_digit_pairs_use_the_same_divisor(self):
        five = trendbars_to_candles("GBPUSD", Timeframe.H4, 5, [EURUSD_RAW])[0]
        three = trendbars_to_candles("USDJPY", Timeframe.H4, 3, [EURUSD_RAW])[0]
        assert five.close == three.close


class TestDeltaEncoding:
    def test_open_close_high_are_offsets_from_low(self):
        # A bar whose deltas are zero on every side is a flat bar at `low`.
        flat = bar(low=1_000_000, delta_open=0, delta_high=0, delta_close=0)
        candle = trendbars_to_candles("EURUSD", Timeframe.H4, 5, [flat])[0]
        assert candle.open == candle.high == candle.low == candle.close == pytest.approx(10.0)

    def test_each_field_reads_its_own_delta(self):
        raw = bar(low=1_000_000, delta_open=100, delta_high=300, delta_close=200)
        candle = trendbars_to_candles("EURUSD", Timeframe.H4, 5, [raw])[0]
        assert candle.open == pytest.approx(10.001)
        assert candle.close == pytest.approx(10.002)
        assert candle.high == pytest.approx(10.003)
        assert candle.low == pytest.approx(10.000)

    def test_a_bar_without_a_timestamp_is_skipped_not_defaulted(self):
        no_stamp = dict(EURUSD_RAW)
        no_stamp.pop("utcTimestampInMinutes")
        assert trendbars_to_candles("EURUSD", Timeframe.H4, 5, [no_stamp]) == []
