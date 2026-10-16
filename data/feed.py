"""Market data feeds.

Spec references:
  - §3.2    data layer responsibilities
  - R-9.3   free-data limits are respected in design (Yahoo: ~60d of 15m, ~2y of
            1h, 5y+ of 1d — and no true bid/ask)
  - R-9.4   because free data is mid/last only, the backtester imposes a modelled
            spread rather than assuming mid-price fills
  - D-007   free data tier only

The feed contract deliberately returns domain ``Candle`` objects, never a
DataFrame, so no pandas type leaks into strategies or the risk manager.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Callable

from core.bar_grid import bar_open
from core.contracts import Candle, Timeframe, utcnow

__all__ = [
    "MarketDataFeed",
    "SyntheticFeed",
    "YahooFeed",
    "resample_ohlcv",
    "to_yahoo_symbol",
    "YAHOO_INTERVALS",
]

#: timeframe -> (yfinance interval, default lookback period)
YAHOO_INTERVALS: dict[Timeframe, tuple[str, str]] = {
    Timeframe.M15: ("15m", "60d"),
    Timeframe.H1: ("1h", "730d"),
    Timeframe.H4: ("1h", "730d"),   # H4 is not offered; resampled from 1h
    Timeframe.D1: ("1d", "10y"),
}

#: Timeframes yfinance does not serve, and the interval they are built from.
RESAMPLED: dict[Timeframe, str] = {Timeframe.H4: "4h"}


def to_yahoo_symbol(symbol: str) -> str:
    """Map a bare pair to Yahoo's convention (``EURUSD`` -> ``EURUSD=X``)."""
    symbol = symbol.upper()
    return symbol if symbol.endswith("=X") else f"{symbol}=X"


def resample_ohlcv(
    frame,
    timeframe: Timeframe | None = None,
    *,
    rule: str | None = None,
    anchor: "Callable[[datetime, Timeframe], datetime] | None" = bar_open,
):
    """Resample an OHLCV DataFrame to a coarser bar size.

    **The anchor is a decision, not a default (D-034, V27).** Passing ``timeframe``
    buckets onto the broker's canonical grid via ``core.bar_grid``. Omitting it falls
    back to pandas' own resampling, which anchors on UTC midnight — a grid the broker
    does not use, and which agreed with it on **0 of 999** H4 bars when measured.

    Prefer the ``timeframe`` form everywhere. The ``rule`` fallback exists for
    throwaway analysis and for callers that genuinely want a plain UTC grid, and it
    should be treated as a deliberate choice.

    Column names are normalised to lowercase first, so this works whether the caller
    supplies Yahoo's title-cased columns or its own.
    """
    renamed = {c: str(c).strip().lower() for c in frame.columns}
    df = frame.rename(columns=renamed)
    required = {"open", "high", "low", "close"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"cannot resample: missing column(s) {sorted(missing)}")
    if "volume" not in df.columns:
        df = df.assign(volume=0.0)

    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    columns = ["open", "high", "low", "close", "volume"]

    if timeframe is not None and anchor is not None:
        import pandas as pd

        index = pd.DatetimeIndex(df.index)
        if index.tz is None:
            # A naive index would be silently read as local time; pin it to UTC and
            # say so rather than guessing.
            index = index.tz_localize("UTC")
        # Each row is assigned the open of the broker-grid bar that contains it, then
        # aggregated. This is exact whenever the source is FINER than the target — an
        # hourly bar tiles cleanly into an H4 bar starting at 21:00 UTC.
        grid = pd.DatetimeIndex(
            [anchor(moment.to_pydatetime(), timeframe) for moment in index], tz="UTC"
        )
        grouped = df.assign(__grid__=grid).groupby("__grid__")[columns].agg(agg)
        return grouped.dropna(subset=["open", "high", "low", "close"])

    out = df[columns].resample(
        rule or "4h", label="left", closed="left"
    ).agg(agg)
    return out.dropna(subset=["open", "high", "low", "close"])


class MarketDataFeed(ABC):
    """Source of historical candles."""

    name: str = "abstract"

    @abstractmethod
    def fetch(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        period: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[Candle]:
        """Return candles oldest-first, ending at ``end`` (default: now)."""

    # ------------------------------------------------------------------ #
    # Incremental helper (concrete — shared by all feeds)
    # ------------------------------------------------------------------ #

    def fetch_since(
        self,
        symbol: str,
        timeframe: Timeframe,
        since: datetime | None,
        *,
        period: str | None = None,
    ) -> list[Candle]:
        """Fetch and return only bars strictly newer than ``since``.

        This is the incremental path that keeps the cache warm without
        re-downloading full history (R-9.1).
        """
        candles = self.fetch(symbol, timeframe, period=period)
        if since is None:
            return candles
        return [c for c in candles if c.timestamp > since]


class SyntheticFeed(MarketDataFeed):
    """Deterministic pseudo-random walk. No network, no dependencies.

    Exists so the pipeline, integrity checks and (later) the backtester can be
    tested without touching a live feed.
    """

    name = "synthetic"

    def __init__(self, start_price: float = 1.1000, seed: int = 7) -> None:
        self.start_price = start_price
        self.seed = seed

    def fetch(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        period: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        bars: int = 500,
    ) -> list[Candle]:
        import random

        rng = random.Random(f"{self.seed}:{symbol}:{timeframe.value}")
        step = timedelta(seconds=timeframe.seconds)
        finish = end or utcnow().replace(second=0, microsecond=0)
        first = finish - step * (bars - 1)

        candles: list[Candle] = []
        price = self.start_price
        for i in range(bars):
            drift = rng.gauss(0, price * 0.0015)
            open_ = price
            close = max(0.0001, open_ + drift)
            high = max(open_, close) + abs(rng.gauss(0, price * 0.0005))
            low = min(open_, close) - abs(rng.gauss(0, price * 0.0005))
            candles.append(
                Candle(
                    symbol=symbol,
                    timeframe=timeframe,
                    open=round(open_, 5),
                    high=round(high, 5),
                    low=round(low, 5),
                    close=round(close, 5),
                    volume=float(rng.randint(500, 5000)),
                    timestamp=first + step * i,
                )
            )
            price = close
        return candles


class YahooFeed(MarketDataFeed):
    """Free daily/intraday data via yfinance.

    Limitations this class does NOT hide (R-9.3): Yahoo provides mid/last prices
    only — there is no bid/ask and no swap data — and intraday history is capped
    (~60 days of 15m, ~2 years of 1h). Spread must be modelled downstream.
    """

    name = "yahoo"

    def fetch(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        period: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[Candle]:
        import yfinance as yf  # imported lazily: keeps the core importable without it

        interval, default_period = YAHOO_INTERVALS[timeframe]
        # Only pass kwargs this yfinance version actually accepts — `progress`
        # was removed in 1.7.0 and an unexpected kwarg raises TypeError.
        kwargs: dict[str, object] = {"interval": interval, "auto_adjust": False}
        if start is not None or end is not None:
            if start is not None:
                kwargs["start"] = start.strftime("%Y-%m-%d")
            if end is not None:
                kwargs["end"] = end.strftime("%Y-%m-%d")
        else:
            kwargs["period"] = period or default_period

        frame = yf.Ticker(to_yahoo_symbol(symbol)).history(**kwargs)
        if frame is None or frame.empty:
            return []

        if timeframe in RESAMPLED:
            # Anchored on the broker's grid, not pandas' UTC-midnight default (D-034).
            frame = resample_ohlcv(frame, timeframe)

        return self._to_candles(frame, symbol.upper(), timeframe, end)

    @staticmethod
    def _to_candles(frame, symbol: str, timeframe: Timeframe, end: datetime | None) -> list[Candle]:
        # Column names vary by source AND by whether the frame was resampled
        # (resample_ohlcv lowercases them). Normalise before reading — reading
        # Title-case keys off a resampled frame returns zero bars, silently.
        lookup = {str(c).strip().lower(): c for c in frame.columns}
        if not all(k in lookup for k in ("open", "high", "low", "close")):
            return []
        volume_key = lookup.get("volume")

        candles: list[Candle] = []
        for index, row in frame.iterrows():
            ts = index.to_pydatetime() if hasattr(index, "to_pydatetime") else index
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            ts = ts.astimezone(timezone.utc)
            if end is not None and ts > end.astimezone(timezone.utc):
                continue
            raw_volume = row[volume_key] if volume_key is not None else 0.0
            # `v != v` is the NaN test, without importing pandas or numpy here.
            if raw_volume is None or raw_volume != raw_volume:
                raw_volume = 0.0
            try:
                candles.append(
                    Candle(
                        symbol=symbol,
                        timeframe=timeframe,
                        open=float(row[lookup["open"]]),
                        high=float(row[lookup["high"]]),
                        low=float(row[lookup["low"]]),
                        close=float(row[lookup["close"]]),
                        volume=float(raw_volume),
                        timestamp=ts,
                    )
                )
            except (ValueError, TypeError, KeyError):
                # A single malformed bar must not sink the whole history.
                continue
        return candles
