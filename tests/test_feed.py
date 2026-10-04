"""Feed tests — synthetic generation, resampling, and incremental reads."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.contracts import Timeframe
from data.feed import SyntheticFeed, YahooFeed, resample_ohlcv, to_yahoo_symbol
from data.integrity import check_series

pd = pytest.importorskip("pandas")


def clock(y, m, d, h=0) -> datetime:
    return datetime(y, m, d, h, tzinfo=timezone.utc)


class TestYahooSymbolMapping:
    @pytest.mark.parametrize(
        "given,expected",
        [("EURUSD", "EURUSD=X"), ("eurusd", "EURUSD=X"), ("GBPJPY=X", "GBPJPY=X")],
    )
    def test_mapping(self, given, expected):
        assert to_yahoo_symbol(given) == expected


class TestSyntheticFeed:
    def test_returns_requested_bar_count(self):
        candles = SyntheticFeed().fetch("EURUSD", Timeframe.H1, bars=120)
        assert len(candles) == 120

    def test_bars_are_ordered_and_correctly_spaced(self):
        candles = SyntheticFeed().fetch("EURUSD", Timeframe.H4, bars=20)
        deltas = {c.timestamp - p.timestamp for p, c in zip(candles, candles[1:])}
        assert deltas == {timedelta(hours=4)}
        assert candle_is_sorted(candles)

    def test_generated_series_passes_integrity_checks(self):
        candles = SyntheticFeed().fetch("EURUSD", Timeframe.H1, bars=200)
        report = check_series(candles)
        assert report.ok is True, report.summary()

    def test_is_deterministic_for_the_same_seed(self):
        a = SyntheticFeed(seed=42).fetch("EURUSD", Timeframe.H1, bars=50)
        b = SyntheticFeed(seed=42).fetch("EURUSD", Timeframe.H1, bars=50)
        assert [c.close for c in a] == [c.close for c in b]

    def test_differs_for_a_different_seed(self):
        a = SyntheticFeed(seed=1).fetch("EURUSD", Timeframe.H1, bars=50)
        b = SyntheticFeed(seed=2).fetch("EURUSD", Timeframe.H1, bars=50)
        assert [c.close for c in a] != [c.close for c in b]

    def test_prices_are_positive(self):
        assert all(c.low > 0 for c in SyntheticFeed().fetch("EURUSD", Timeframe.H1, bars=100))


class TestIncrementalRead:
    def test_fetch_since_returns_only_newer_bars(self):
        feed = SyntheticFeed()
        all_bars = feed.fetch("EURUSD", Timeframe.H1, bars=100)
        cutoff = all_bars[89].timestamp
        incremental = feed.fetch_since("EURUSD", Timeframe.H1, cutoff)
        assert len(incremental) == 10
        assert all(c.timestamp > cutoff for c in incremental)

    def test_fetch_since_with_none_returns_everything(self):
        feed = SyntheticFeed()
        assert len(feed.fetch_since("EURUSD", Timeframe.H1, None)) == 500


class TestResampling:
    @pytest.fixture
    def hourly_frame(self):
        index = pd.date_range("2026-03-02 00:00", periods=8, freq="1h", tz="UTC")
        opens = [1.0 + i * 0.1 for i in range(8)]
        return pd.DataFrame(
            {
                "Open": opens,
                "High": [o + 0.05 for o in opens],
                "Low": [o - 0.05 for o in opens],
                "Close": [o + 0.01 for o in opens],
                "Volume": [10.0] * 8,
            },
            index=index,
        )

    def test_four_hour_bars_aggregate_correctly(self, hourly_frame):
        out = resample_ohlcv(hourly_frame, "4h")
        assert len(out) == 2
        first = out.iloc[0]
        assert first["open"] == pytest.approx(1.0)          # first open
        assert first["close"] == pytest.approx(1.31)         # last close of bars 1-4
        assert first["high"] == pytest.approx(1.35)          # max high
        assert first["low"] == pytest.approx(0.95)           # min low
        assert first["volume"] == pytest.approx(40.0)        # summed

    def test_second_bar_spans_the_second_half(self, hourly_frame):
        out = resample_ohlcv(hourly_frame, "4h")
        second = out.iloc[1]
        assert second["open"] == pytest.approx(1.4)
        assert second["close"] == pytest.approx(1.71)

    def test_volume_defaults_when_absent(self, hourly_frame):
        out = resample_ohlcv(hourly_frame.drop(columns=["Volume"]), "4h")
        assert out.iloc[0]["volume"] == pytest.approx(0.0)

    def test_missing_price_column_raises(self, hourly_frame):
        with pytest.raises(ValueError, match="missing column"):
            resample_ohlcv(hourly_frame.drop(columns=["Close"]), "4h")


class TestYahooCandleConversion:
    def test_conversion_drops_nothing_valid(self):
        index = pd.date_range("2026-03-02 00:00", periods=3, freq="1h", tz="UTC")
        frame = pd.DataFrame(
            {
                "Open": [1.1, 1.2, 1.3],
                "High": [1.15, 1.25, 1.35],
                "Low": [1.05, 1.15, 1.25],
                "Close": [1.12, 1.22, 1.32],
                "Volume": [100, 200, 300],
            },
            index=index,
        )
        candles = YahooFeed._to_candles(frame, "EURUSD", Timeframe.H1, None)
        assert len(candles) == 3
        assert candles[0].timestamp == clock(2026, 3, 2, 0)
        assert candles[0].close == pytest.approx(1.12)

    def test_end_filter_excludes_later_bars(self):
        index = pd.date_range("2026-03-02 00:00", periods=3, freq="1h", tz="UTC")
        frame = pd.DataFrame(
            {"Open": [1.1, 1.2, 1.3], "High": [1.15, 1.25, 1.35],
             "Low": [1.05, 1.15, 1.25], "Close": [1.12, 1.22, 1.32], "Volume": [1, 2, 3]},
            index=index,
        )
        candles = YahooFeed._to_candles(frame, "EURUSD", Timeframe.H1, clock(2026, 3, 2, 1))
        assert [c.timestamp.hour for c in candles] == [0, 1]

    def test_lowercase_resampled_columns_are_read(self):
        # Regression: resample_ohlcv lowercases column names. Reading Title-case
        # keys returned zero bars and the exception guard hid it silently.
        index = pd.date_range("2026-03-02 00:00", periods=3, freq="1h", tz="UTC")
        frame = pd.DataFrame(
            {"open": [1.1, 1.2, 1.3], "high": [1.15, 1.25, 1.35],
             "low": [1.05, 1.15, 1.25], "close": [1.12, 1.22, 1.32], "volume": [1.0, 2.0, 3.0]},
            index=index,
        )
        candles = YahooFeed._to_candles(frame, "EURUSD", Timeframe.H1, None)
        assert len(candles) == 3
        assert candles[-1].close == pytest.approx(1.32)

    def test_missing_price_columns_yield_no_candles(self):
        index = pd.date_range("2026-03-02 00:00", periods=2, freq="1h", tz="UTC")
        frame = pd.DataFrame({"open": [1.1, 1.2], "close": [1.1, 1.2]}, index=index)
        assert YahooFeed._to_candles(frame, "EURUSD", Timeframe.H1, None) == []

    def test_nan_volume_becomes_zero_not_a_crash(self):
        index = pd.date_range("2026-03-02 00:00", periods=1, freq="1h", tz="UTC")
        frame = pd.DataFrame(
            {"Open": [1.1], "High": [1.2], "Low": [1.0], "Close": [1.15], "Volume": [float("nan")]},
            index=index,
        )
        candles = YahooFeed._to_candles(frame, "EURUSD", Timeframe.H1, None)
        assert len(candles) == 1
        assert candles[0].volume == 0.0


def candle_is_sorted(candles) -> bool:
    return all(a.timestamp <= b.timestamp for a, b in zip(candles, candles[1:]))
