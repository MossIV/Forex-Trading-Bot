"""Data layer: feeds, incremental cache, integrity checks."""

from data.cache import OHLCVCache
from data.feed import MarketDataFeed, SyntheticFeed, YahooFeed, resample_ohlcv
from data.integrity import Gap, IntegrityReport, check_series

__all__ = [
    "OHLCVCache",
    "MarketDataFeed",
    "SyntheticFeed",
    "YahooFeed",
    "resample_ohlcv",
    "Gap",
    "IntegrityReport",
    "check_series",
]
