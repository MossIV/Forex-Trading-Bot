"""Shared fixtures and synthetic Alpaca mocks for trading_1m unit tests."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import SecretStr

from trading_1m.config import BotConfig, BrokerConfig, DataFeedChoice
from trading_1m.models import BarData, ET_TZ


def make_et_dt(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    """Create a timezone-aware America/New_York datetime."""
    return datetime(year, month, day, hour, minute, second, tzinfo=ET_TZ)


def make_bar(
    ts: datetime,
    *,
    symbol: str = "SPY",
    open_: float = 500.0,
    high: float = 501.0,
    low: float = 499.0,
    close: float = 500.5,
    volume: float = 1000.0,
    vwap: float | None = 500.25,
) -> BarData:
    """Construct a normalized BarData object for tests."""
    return BarData(
        symbol=symbol,
        timestamp=ts,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        vwap=vwap,
    )


@pytest.fixture
def bot_config(tmp_path) -> BotConfig:
    """Return a validated paper-mode BotConfig using temporary log directory."""
    cfg = BotConfig(
        broker=BrokerConfig(
            api_key_id=SecretStr("test-key"),
            api_secret_key=SecretStr("test-secret"),
            paper=True,
            data_feed=DataFeedChoice.IEX,
            symbol="SPY",
        ),
    )
    cfg.logging.log_file = str(tmp_path / "trading_1m.log")
    cfg.options.poll_interval_seconds = 0.01
    cfg.options.order_timeout_seconds = 0.12
    cfg.risk.rate_limit_base_backoff_seconds = 0.01
    cfg.reconnect.initial_delay_seconds = 0.01
    cfg.reconnect.max_delay_seconds = 0.05
    return cfg


def utc_dt(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    """Create a timezone-aware UTC datetime."""
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
