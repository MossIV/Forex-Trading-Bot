"""Unit tests for historical bar caching, CSV loading, backtesting, and metrics."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from trading_1m.backtest_data import BarCache, fetch_historical_bars, load_bars_from_csv
from trading_1m.config import DataFeedChoice
from trading_1m.models import ET_TZ, BarData
from trading_1m.tests.conftest import make_bar, make_et_dt


class _FakeStockClient:
    def __init__(self, bars_by_day: dict[date, list[SimpleNamespace]]) -> None:
        self.bars_by_day = bars_by_day
        self.calls: list[object] = []

    def get_stock_bars(self, req: object) -> SimpleNamespace:
        self.calls.append(req)
        start_et = req.start.astimezone(ET_TZ).date()  # type: ignore[attr-defined]
        end_et = req.end.astimezone(ET_TZ).date()  # type: ignore[attr-defined]
        out: list[SimpleNamespace] = []
        for day, day_bars in sorted(self.bars_by_day.items()):
            if start_et <= day <= end_et:
                out.extend(day_bars)
        return SimpleNamespace(data={"SPY": out})


def test_bar_cache_hits_avoid_redundant_api_calls(tmp_path) -> None:
    d1 = date(2026, 1, 5)
    d2 = date(2026, 1, 6)
    raw = {
        d1: [
            SimpleNamespace(
                symbol="SPY",
                timestamp=make_et_dt(2026, 1, 5, 9, 30).astimezone(timezone.utc),
                open=500.0,
                high=500.5,
                low=499.8,
                close=500.2,
                volume=10_000,
                vwap=500.1,
                trade_count=100,
            )
        ],
        d2: [
            SimpleNamespace(
                symbol="SPY",
                timestamp=make_et_dt(2026, 1, 6, 9, 30).astimezone(timezone.utc),
                open=501.0,
                high=501.5,
                low=500.8,
                close=501.2,
                volume=12_000,
                vwap=501.1,
                trade_count=120,
            )
        ],
    }
    client = _FakeStockClient(raw)
    cache = BarCache(tmp_path / "cache")

    bars_first = fetch_historical_bars(
        "SPY",
        d1,
        d2,
        stock_client=client,
        feed=DataFeedChoice.IEX,
        cache=cache,
    )
    assert len(bars_first) == 2
    assert len(client.calls) == 1
    assert all(b.timestamp.tzinfo == ET_TZ for b in bars_first)
    assert cache.has_day("SPY", d1)
    assert cache.has_day("SPY", d2)

    # Second run makes zero API calls, even without a client.
    bars_second = fetch_historical_bars(
        "SPY",
        d1,
        d2,
        stock_client=None,
        cache=cache,
    )
    assert bars_second == bars_first
    assert len(client.calls) == 1


def test_load_bars_from_csv_normalizes_utc_to_et_and_rejects_naive(tmp_path) -> None:
    csv_ok = tmp_path / "bars_utc.csv"
    csv_ok.write_text(
        "timestamp,open,high,low,close,volume,vwap\n"
        "2026-01-05T14:30:00Z,500.0,500.5,499.9,500.3,1000,500.2\n"
        "2026-01-05T14:31:00+00:00,500.3,500.8,500.1,500.6,1500,\n",
        encoding="utf-8",
    )
    bars = load_bars_from_csv(csv_ok, symbol="SPY")
    assert len(bars) == 2
    assert bars[0].timestamp == make_et_dt(2026, 1, 5, 9, 30)
    assert bars[1].timestamp == make_et_dt(2026, 1, 5, 9, 31)
    assert bars[1].vwap is None

    csv_naive = tmp_path / "bars_naive.csv"
    csv_naive.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-05T09:30:00,500.0,500.5,499.9,500.3,1000\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        load_bars_from_csv(csv_naive, symbol="SPY")
