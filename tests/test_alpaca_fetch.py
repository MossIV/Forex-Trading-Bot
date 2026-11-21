"""Unit tests for Gate B2 Alpaca 5m/D1 bar parsing and causal D1-to-M5 alignment."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Timeframe
from scripts.fetch_alpaca_us_m5 import alpaca_bars_to_candles, parse_alpaca_timestamp


class TestAlpacaParsing:
    def test_parse_rfc3339_z_timestamp(self):
        dt = parse_alpaca_timestamp("2022-03-15T13:30:00Z")
        assert dt == datetime(2022, 3, 15, 13, 30, tzinfo=timezone.utc)
        assert dt.tzinfo == timezone.utc

    def test_naive_timestamp_rejected(self):
        with pytest.raises(ValueError, match="missing timezone"):
            parse_alpaca_timestamp("2022-03-15T13:30:00")

    def test_bars_to_candles_sorts_and_normalizes_ohlc(self):
        raw = [
            {"t": "2022-03-15T13:35:00Z", "o": 150.0, "h": 151.0, "l": 149.5, "c": 150.8, "v": 12000},
            {"t": "2022-03-15T13:30:00Z", "o": 149.0, "h": 150.2, "l": 148.8, "c": 150.0, "v": 25000},
            {"t": "2022-03-15T13:40:00Z", "o": 0.0, "h": 150.0, "l": 149.0, "c": 150.0, "v": 100},  # invalid zero open
        ]
        candles = alpaca_bars_to_candles("nvda", Timeframe.M5, raw)
        assert len(candles) == 2
        assert candles[0].symbol == "NVDA"
        assert candles[0].timestamp == datetime(2022, 3, 15, 13, 30, tzinfo=timezone.utc)
        assert candles[1].timestamp == datetime(2022, 3, 15, 13, 35, tzinfo=timezone.utc)
        assert candles[0].volume == 25000.0

    def test_causal_d1_alignment_excludes_same_day_alpaca_bar(self):
        # On 2022-03-15 (EDT): 09:30 NY = 13:30 UTC.
        # Alpaca stamps D1 bars at 04:00 UTC (00:00 EDT) on the trading date.
        # Requiring d1.timestamp + 24h <= or_bar.timestamp MUST exclude today's D1 bar
        # and include yesterday's D1 bar.
        or_ts = parse_alpaca_timestamp("2022-03-15T13:30:00Z")
        d1_prev = parse_alpaca_timestamp("2022-03-14T04:00:00Z")
        d1_today = parse_alpaca_timestamp("2022-03-15T04:00:00Z")
        assert (d1_prev + timedelta(days=1)) <= or_ts
        assert not ((d1_today + timedelta(days=1)) <= or_ts)
