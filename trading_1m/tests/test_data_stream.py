"""Unit tests for MarketDataStream windowing, dedup, reconnect backoff, and kill switch."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from trading_1m.data_stream import MarketDataStream
from trading_1m.models import BarData

from conftest import make_et_dt


class _FakeAlpacaStream:
    def __init__(self, behaviors: list[BaseException | None]) -> None:
        self._behaviors = behaviors
        self.subscribed_symbols: tuple[str, ...] = ()
        self.handler = None
        self.closed = False

    def subscribe_bars(self, handler, *symbols: str) -> None:
        self.handler = handler
        self.subscribed_symbols = symbols

    async def _run_forever(self) -> None:
        behavior = self._behaviors.pop(0) if self._behaviors else None
        if isinstance(behavior, BaseException):
            raise behavior
        await asyncio.sleep(0.05)

    async def stop_ws(self) -> None:
        self.closed = True

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_stream_filters_dedups_and_resets_session_window(bot_config) -> None:
    received: list[BarData] = []

    async def on_bar(bar: BarData) -> None:
        received.append(bar)

    stream = MarketDataStream(bot_config, on_bar=on_bar)

    # Pre-market ignored
    assert await stream.handle_raw_bar(
        SimpleNamespace(
            symbol="SPY",
            timestamp=make_et_dt(2026, 5, 11, 9, 29),
            open=499.0,
            high=500.0,
            low=498.5,
            close=499.5,
            volume=500,
            vwap=499.2,
            trade_count=10,
        )
    ) is False

    # First 09:30 bar accepted
    t0 = make_et_dt(2026, 5, 11, 9, 30, 0)
    assert await stream.handle_raw_bar(
        {
            "symbol": "SPY",
            "timestamp": t0,
            "open": 500.0,
            "high": 501.0,
            "low": 499.5,
            "close": 500.5,
            "volume": 1000,
            "vwap": 500.2,
        }
    ) is True

    # Duplicate/recalculated bar for 09:30 ignored
    assert await stream.handle_raw_bar(
        {
            "symbol": "SPY",
            "timestamp": t0 + timedelta(seconds=20),
            "open": 500.0,
            "high": 501.5,
            "low": 499.5,
            "close": 501.0,
            "volume": 1500,
            "vwap": 500.6,
        }
    ) is False
    assert len(received) == 1
    assert len(stream.bars) == 1

    # Next trading session resets window
    assert await stream.handle_raw_bar(
        {
            "symbol": "SPY",
            "timestamp": make_et_dt(2026, 5, 12, 9, 30),
            "open": 502.0,
            "high": 503.0,
            "low": 501.5,
            "close": 502.5,
            "volume": 900,
            "vwap": 502.1,
        }
    ) is True
    assert len(received) == 2
    assert len(stream.bars) == 1
    assert stream.bars[0].open == 502.0


@pytest.mark.asyncio
async def test_stream_reconnects_and_triggers_kill_switch_on_max_failures(bot_config) -> None:
    bot_config.reconnect.max_consecutive_failures = 3
    bot_config.reconnect.jitter_fraction = 0.0
    bot_config.reconnect.initial_delay_seconds = 0.01

    behaviors: list[BaseException | None] = [
        ConnectionError("drop 1"),
        ConnectionError("drop 2"),
        ConnectionError("drop 3"),
    ]
    created: list[_FakeAlpacaStream] = []
    fatal_reasons: list[str] = []

    def factory(_cfg):
        s = _FakeAlpacaStream(behaviors)
        created.append(s)
        return s

    async def on_bar(_bar: BarData) -> None:
        return None

    stream = MarketDataStream(
        bot_config,
        on_bar=on_bar,
        on_fatal_disconnect=fatal_reasons.append,
        stream_factory=factory,
    )
    shutdown = asyncio.Event()
    await stream.run(shutdown)

    assert len(created) == 3
    assert stream.consecutive_failures == 3
    assert len(fatal_reasons) == 1
    assert "consecutive failures" in fatal_reasons[0]


@pytest.mark.asyncio
async def test_stream_clean_shutdown(bot_config) -> None:
    behaviors: list[BaseException | None] = [None]
    created: list[_FakeAlpacaStream] = []

    def factory(_cfg):
        s = _FakeAlpacaStream(behaviors)
        created.append(s)
        return s

    async def on_bar(_bar: BarData) -> None:
        return None

    stream = MarketDataStream(bot_config, on_bar=on_bar, stream_factory=factory)
    shutdown = asyncio.Event()

    async def trigger_stop() -> None:
        await asyncio.sleep(0.02)
        shutdown.set()

    await asyncio.gather(stream.run(shutdown), trigger_stop())
    assert len(created) == 1
    assert created[0].closed is True


@pytest.mark.asyncio
async def test_stream_counts_sdk_handled_internal_disconnects_to_fatal_limit(bot_config) -> None:
    bot_config.reconnect.max_consecutive_failures = 3
    bot_config.reconnect.jitter_fraction = 0.0
    bot_config.reconnect.initial_delay_seconds = 0.01

    fatal_reasons: list[str] = []

    class _SdkLoopFakeStream:
        """Simulates alpaca-py DataStream._drive_run catching WebSocketException internally."""

        def __init__(self) -> None:
            self._disconnect_handler = None
            self._stopping = False
            self.internal_retries = 0

        def set_disconnect_handler(self, handler) -> None:
            self._disconnect_handler = handler

        def subscribe_bars(self, handler, *symbols: str) -> None:
            return None

        def stop(self) -> None:
            self._stopping = True

        async def stop_ws(self) -> None:
            self._stopping = True

        async def close(self) -> None:
            return None

        async def _run_forever(self) -> None:
            while not self._stopping:
                self.internal_retries += 1
                assert self._disconnect_handler is not None
                should_continue = await self._disconnect_handler(
                    f"simulated internal WebSocketException #{self.internal_retries}"
                )
                if not should_continue:
                    self.stop()
                    return

    created: list[_SdkLoopFakeStream] = []

    def factory(_cfg):
        s = _SdkLoopFakeStream()
        created.append(s)
        return s

    async def on_bar(_bar: BarData) -> None:
        return None

    stream = MarketDataStream(
        bot_config,
        on_bar=on_bar,
        on_fatal_disconnect=fatal_reasons.append,
        stream_factory=factory,
    )
    shutdown = asyncio.Event()
    await stream.run(shutdown)

    assert len(created) == 1
    assert created[0].internal_retries == 3
    assert stream.consecutive_failures == 3
    assert len(fatal_reasons) == 1
    assert "consecutive failures" in fatal_reasons[0]
