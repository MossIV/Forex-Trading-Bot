"""Historical 1-minute bar fetcher, CSV loader, and local JSONL cache for backtesting."""

from __future__ import annotations

import csv
from datetime import date, datetime, time, timedelta
import json
import logging
import os
from pathlib import Path
from typing import Any

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from .config import DataFeedChoice
from .models import ET_TZ, BarData, to_et

logger = logging.getLogger(__name__)

_DEFAULT_CACHE_DIR = Path(__file__).resolve().parent / "state" / "backtest_cache"


def _parse_timestamp(raw: Any) -> datetime:
    """Parse a timestamp value into an ET-normalized aware datetime."""
    if isinstance(raw, datetime):
        return to_et(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return to_et(datetime.fromisoformat(text))
    raise ValueError(f"Unsupported timestamp value: {raw!r}")


def _bar_to_dict(bar: BarData) -> dict[str, Any]:
    return {
        "symbol": bar.symbol,
        "timestamp": bar.timestamp.isoformat(),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "volume": bar.volume,
        "vwap": bar.vwap,
        "trade_count": bar.trade_count,
    }


def _bar_from_obj(raw: Any, default_symbol: str) -> BarData:
    if isinstance(raw, BarData):
        return raw
    if isinstance(raw, dict):
        sym = str(raw.get("symbol") or default_symbol).strip().upper()
        ts = _parse_timestamp(raw["timestamp"])
        vwap_raw = raw.get("vwap")
        tc_raw = raw.get("trade_count")
        return BarData(
            symbol=sym,
            timestamp=ts,
            open=float(raw["open"]),
            high=float(raw["high"]),
            low=float(raw["low"]),
            close=float(raw["close"]),
            volume=float(raw["volume"]),
            vwap=float(vwap_raw) if vwap_raw not in (None, "") else None,
            trade_count=int(tc_raw) if tc_raw not in (None, "") else None,
        )
    sym = str(getattr(raw, "symbol", None) or default_symbol).strip().upper()
    ts = _parse_timestamp(getattr(raw, "timestamp"))
    vwap_raw = getattr(raw, "vwap", None)
    tc_raw = getattr(raw, "trade_count", None)
    return BarData(
        symbol=sym,
        timestamp=ts,
        open=float(getattr(raw, "open")),
        high=float(getattr(raw, "high")),
        low=float(getattr(raw, "low")),
        close=float(getattr(raw, "close")),
        volume=float(getattr(raw, "volume")),
        vwap=float(vwap_raw) if vwap_raw is not None else None,
        trade_count=int(tc_raw) if tc_raw is not None else None,
    )


class BarCache:
    """Per-symbol, per-feed, per-session-date JSONL cache for 1-minute bars."""

    def __init__(self, cache_dir: str | Path | None = None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else _DEFAULT_CACHE_DIR

    @staticmethod
    def _normalize_feed(feed: DataFeedChoice | str | None) -> str:
        if isinstance(feed, DataFeedChoice):
            return feed.value.lower()
        if feed is None:
            return DataFeedChoice.IEX.value.lower()
        text = str(feed).strip().lower()
        return text or DataFeedChoice.IEX.value.lower()

    def path_for(
        self,
        symbol: str,
        session_date: date,
        *,
        feed: DataFeedChoice | str | None = DataFeedChoice.IEX,
    ) -> Path:
        """Return cache file path for ``symbol``, ``feed``, and ``session_date``."""
        norm_feed = self._normalize_feed(feed)
        return self.cache_dir / symbol.strip().upper() / norm_feed / f"{session_date.isoformat()}.jsonl"

    def has_day(
        self,
        symbol: str,
        session_date: date,
        *,
        feed: DataFeedChoice | str | None = DataFeedChoice.IEX,
    ) -> bool:
        """Return True if a cache file exists for ``symbol``, ``feed``, and ``session_date``."""
        return self.path_for(symbol, session_date, feed=feed).is_file()

    def load_day(
        self,
        symbol: str,
        session_date: date,
        *,
        feed: DataFeedChoice | str | None = DataFeedChoice.IEX,
    ) -> list[BarData] | None:
        """Load cached bars for one session date and feed, or None on cache miss."""
        path = self.path_for(symbol, session_date, feed=feed)
        if not path.is_file():
            return None
        bars: list[BarData] = []
        norm_symbol = symbol.strip().upper()
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                payload = json.loads(stripped)
                bars.append(_bar_from_obj(payload, norm_symbol))
        bars.sort(key=lambda b: b.timestamp)
        return bars

    def save_day(
        self,
        symbol: str,
        session_date: date,
        bars: list[BarData],
        *,
        feed: DataFeedChoice | str | None = DataFeedChoice.IEX,
    ) -> Path:
        """Atomically persist bars for one session date and feed as JSONL."""
        path = self.path_for(symbol, session_date, feed=feed)
        path.parent.mkdir(parents=True, exist_ok=True)
        dedup: dict[datetime, BarData] = {}
        for bar in sorted(bars, key=lambda b: b.timestamp):
            dedup[bar.minute_key] = bar
        tmp_path = path.with_suffix(".jsonl.tmp")
        with tmp_path.open("w", encoding="utf-8") as fh:
            for bar in sorted(dedup.values(), key=lambda b: b.timestamp):
                fh.write(json.dumps(_bar_to_dict(bar), separators=(",", ":")) + "\n")
        os.replace(tmp_path, path)
        return path


def load_bars_from_csv(path: str | Path, *, symbol: str = "SPY") -> list[BarData]:
    """Load 1-minute bars from a CSV file with timezone-aware timestamps."""
    csv_path = Path(path)
    if not csv_path.is_file():
        raise FileNotFoundError(f"CSV bar file not found: {csv_path}")

    norm_symbol = symbol.strip().upper()
    dedup: dict[datetime, BarData] = {}
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            ts_raw = row.get("timestamp") or row.get("datetime") or row.get("time")
            if not ts_raw:
                raise ValueError(f"CSV row missing timestamp column: {row!r}")
            row_payload = dict(row)
            row_payload["timestamp"] = ts_raw
            if not row_payload.get("symbol"):
                row_payload["symbol"] = norm_symbol
            bar = _bar_from_obj(row_payload, norm_symbol)
            dedup[bar.minute_key] = bar

    bars = sorted(dedup.values(), key=lambda b: b.timestamp)
    return bars


def _iter_weekdays(start_date: date, end_date: date) -> list[date]:
    days: list[date] = []
    cur = start_date
    while cur <= end_date:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _contiguous_ranges(dates: list[date], *, max_span_days: int = 30) -> list[tuple[date, date]]:
    if not dates:
        return []
    sorted_dates = sorted(dates)
    ranges: list[tuple[date, date]] = []
    range_start = sorted_dates[0]
    prev = sorted_dates[0]
    for d in sorted_dates[1:]:
        if (d - prev).days <= 3 and (d - range_start).days < max_span_days:
            prev = d
        else:
            ranges.append((range_start, prev))
            range_start = d
            prev = d
    ranges.append((range_start, prev))
    return ranges


def _extract_bars_from_response(resp: Any, symbol: str) -> list[BarData]:
    data_map = getattr(resp, "data", None)
    if isinstance(data_map, dict):
        raw_items = data_map.get(symbol, [])
    elif isinstance(resp, dict):
        raw_items = resp.get(symbol, [])
    else:
        raw_items = resp or []
    return [_bar_from_obj(item, symbol) for item in (raw_items or [])]


def fetch_historical_bars(
    symbol: str,
    start_date: date,
    end_date: date,
    *,
    stock_client: Any = None,
    feed: DataFeedChoice = DataFeedChoice.IEX,
    cache: BarCache | None = None,
    cache_dir: str | Path | None = None,
    api_key: str = "",
    api_secret: str = "",
) -> list[BarData]:
    """Fetch 1-minute bars for [start_date, end_date] using local cache first."""
    if end_date < start_date:
        raise ValueError(f"end_date ({end_date}) must be >= start_date ({start_date})")

    norm_symbol = symbol.strip().upper()
    bar_cache = cache if cache is not None else BarCache(cache_dir)
    weekdays = _iter_weekdays(start_date, end_date)

    bars_by_day: dict[date, list[BarData]] = {}
    missing_days: list[date] = []
    for day in weekdays:
        cached = bar_cache.load_day(norm_symbol, day, feed=feed)
        if cached is not None:
            bars_by_day[day] = cached
        else:
            missing_days.append(day)

    if missing_days:
        client = stock_client
        if client is None and api_key.strip() and api_secret.strip():
            client = StockHistoricalDataClient(api_key=api_key, secret_key=api_secret)
        if client is None:
            raise ValueError(
                f"Missing cached bars for {len(missing_days)} day(s) ({missing_days[0]}..{missing_days[-1]}) "
                "and no StockHistoricalDataClient or Alpaca credentials provided."
            )

        now_et = datetime.now(ET_TZ)
        today_et = now_et.date()
        session_closed = now_et.timetz().replace(tzinfo=None) >= time(16, 0)
        for span_start, span_end in _contiguous_ranges(missing_days):
            start_dt = datetime.combine(span_start, time(0, 0), tzinfo=ET_TZ)
            end_dt = datetime.combine(span_end, time(23, 59, 59), tzinfo=ET_TZ)
            req = StockBarsRequest(
                symbol_or_symbols=norm_symbol,
                timeframe=TimeFrame.Minute,
                start=start_dt,
                end=end_dt,
                feed=feed.to_alpaca_feed(),
            )
            resp = client.get_stock_bars(req)
            fetched = _extract_bars_from_response(resp, norm_symbol)
            grouped: dict[date, list[BarData]] = {}
            for bar in fetched:
                grouped.setdefault(bar.session_date, []).append(bar)
            for day in missing_days:
                if span_start <= day <= span_end:
                    day_bars = sorted(grouped.get(day, []), key=lambda b: b.timestamp)
                    bars_by_day[day] = day_bars
                    # Cache only completed sessions (never freeze partial intraday sessions).
                    if day < today_et or (day == today_et and session_closed and day_bars):
                        bar_cache.save_day(norm_symbol, day, day_bars, feed=feed)

    all_bars: dict[datetime, BarData] = {}
    for day in weekdays:
        for bar in bars_by_day.get(day, []):
            all_bars[bar.minute_key] = bar
    return sorted(all_bars.values(), key=lambda b: b.timestamp)
