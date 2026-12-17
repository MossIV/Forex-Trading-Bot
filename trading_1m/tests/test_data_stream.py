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


def test_backoff_saturates_without_overflow_for_large_multiplier(bot_config) -> None:
    bot_config.reconnect.initial_delay_seconds = 1.0
    bot_config.reconnect.max_delay_seconds = 60.0
    bot_config.reconnect.backoff_multiplier = 1e155
    bot_config.reconnect.jitter_fraction = 0.0

    async def noop(_bar: BarData) -> None:
        return None

    stream = MarketDataStream(bot_config, on_bar=noop)
    for attempt in range(1, 11):
        delay = stream.compute_backoff_delay(attempt)
        assert 1.0 <= delay <= 60.0


@pytest.mark.asyncio
async def test_stream_setup_failure_closes_and_counts_toward_fatal_limit(bot_config) -> None:
    bot_config.reconnect.max_consecutive_failures = 2
    bot_config.reconnect.initial_delay_seconds = 0.01
    bot_config.reconnect.jitter_fraction = 0.0

    created: list[_FakeAlpacaStream] = []
    fatal_reasons: list[str] = []

    class _FailingSubscribeStream(_FakeAlpacaStream):
        def subscribe_bars(self, handler, *symbols: str) -> None:
            raise ConnectionError("subscribe failed")

    def factory(_cfg):
        s = _FailingSubscribeStream([])
        created.append(s)
        return s

    async def noop(_bar: BarData) -> None:
        return None

    stream = MarketDataStream(
        bot_config,
        on_bar=noop,
        on_fatal_disconnect=fatal_reasons.append,
        stream_factory=factory,
    )
    await stream.run(asyncio.Event())

    assert len(created) == 2
    assert all(s.closed for s in created)
    assert stream.consecutive_failures == 2
    assert len(fatal_reasons) == 1


@pytest.mark.asyncio
async def test_real_managed_stock_data_stream_reconnect_hook(bot_config) -> None:
    from trading_1m.data_stream import ManagedStockDataStream

    bot_config.reconnect.max_consecutive_failures = 2
    bot_config.reconnect.initial_delay_seconds = 0.01
    bot_config.reconnect.jitter_fraction = 0.0
    fatal_reasons: list[str] = []

    class _OfflineManagedStream(ManagedStockDataStream):
        async def _start_ws(self) -> None:
            raise OSError("offline transport")

        async def _send_subscribe_msg(self) -> None:
            return None

    def factory(cfg):
        return _OfflineManagedStream(
            api_key="k",
            secret_key="s",
            feed=cfg.broker.data_feed.to_alpaca_feed(),
            data_timeout=cfg.reconnect.data_timeout_seconds,
            auth_timeout_seconds=cfg.reconnect.auth_timeout_seconds,
        )

    async def noop(_bar: BarData) -> None:
        return None

    stream = MarketDataStream(
        bot_config,
        on_bar=noop,
        on_fatal_disconnect=fatal_reasons.append,
        stream_factory=factory,
    )
    await stream.run(asyncio.Event())

    assert stream.consecutive_failures == 2
    assert len(fatal_reasons) == 1


@pytest.mark.asyncio
async def test_closed_market_data_timeout_does_not_trip_kill_switch(bot_config, monkeypatch) -> None:
    from alpaca.data.live.stock import StockDataStream
    from trading_1m.data_stream import ManagedStockDataStream

    bot_config.reconnect.max_consecutive_failures = 2
    bot_config.reconnect.initial_delay_seconds = 0.005
    bot_config.reconnect.jitter_fraction = 0.0
    bot_config.reconnect.closed_market_poll_seconds = 0.01

    class _BaseStubStream(ManagedStockDataStream):
        async def _start_ws(self) -> None:
            return None

        async def _send_subscribe_msg(self) -> None:
            return None

    # Evening closed market (20:30 ET) pauses reconnects without churn until 09:28 ET pre-open
    stale_count = 0
    fatal_closed: list[str] = []
    shutdown_closed = asyncio.Event()
    closed_clock = [make_et_dt(2026, 5, 11, 20, 30)]

    async def _closed_consume(self, _run=None) -> bool:
        nonlocal stale_count
        stale_count += 1
        if stale_count == 1:
            return True
        shutdown_closed.set()
        self.stop()
        return False

    monkeypatch.setattr(StockDataStream, "_consume", _closed_consume)
    stream_closed = MarketDataStream(
        bot_config,
        on_bar=lambda _b: asyncio.sleep(0),
        on_fatal_disconnect=fatal_closed.append,
        stream_factory=lambda cfg: _BaseStubStream(
            api_key="k",
            secret_key="s",
            feed=cfg.broker.data_feed.to_alpaca_feed(),
            data_timeout=cfg.reconnect.data_timeout_seconds,
            auth_timeout_seconds=cfg.reconnect.auth_timeout_seconds,
        ),
        clock=lambda: closed_clock[0],
    )
    run_task = asyncio.create_task(stream_closed.run(shutdown_closed))
    await asyncio.sleep(0.05)
    # Still at 20:30 ET -> paused on the first disconnect with zero reconnect churn
    assert stale_count == 1
    assert stream_closed.consecutive_failures == 0
    assert fatal_closed == []
    # Advance to 09:28 ET next morning -> stream resumes automatically
    closed_clock[0] = make_et_dt(2026, 5, 12, 9, 28)
    await asyncio.wait_for(run_task, timeout=2.0)
    assert stale_count == 2
    assert stream_closed.consecutive_failures == 0
    assert fatal_closed == []

    # Same data_timeout during active RTH (10:30 ET) DOES count toward fatal kill switch.
    fatal_rth: list[str] = []

    async def _rth_consume(self, _run=None) -> bool:
        return True

    monkeypatch.setattr(StockDataStream, "_consume", _rth_consume)
    stream_rth = MarketDataStream(
        bot_config,
        on_bar=lambda _b: asyncio.sleep(0),
        on_fatal_disconnect=fatal_rth.append,
        stream_factory=lambda cfg: _BaseStubStream(
            api_key="k",
            secret_key="s",
            feed=cfg.broker.data_feed.to_alpaca_feed(),
            data_timeout=cfg.reconnect.data_timeout_seconds,
            auth_timeout_seconds=cfg.reconnect.auth_timeout_seconds,
        ),
        clock=lambda: make_et_dt(2026, 5, 11, 10, 30),
    )
    await stream_rth.run(asyncio.Event())
    assert stream_rth.consecutive_failures == 2
    assert len(fatal_rth) == 1


@pytest.mark.asyncio
async def test_connect_greeting_timeout_holiday_calendar_and_reconnect_gap_recovery(
    bot_config,
    monkeypatch,
) -> None:
    from datetime import date, timedelta
    from alpaca.data.live.stock import StockDataStream
    from conftest import make_bar
    from trading_1m.data_stream import ManagedStockDataStream

    # 1. Stalled greeting inside StockDataStream._connect times out using auth_timeout_seconds
    async def _stalled_connect(self) -> None:
        await asyncio.sleep(5.0)

    monkeypatch.setattr(StockDataStream, "_connect", _stalled_connect)
    managed = ManagedStockDataStream(
        api_key="k",
        secret_key="s",
        feed=bot_config.broker.data_feed.to_alpaca_feed(),
        data_timeout=1.0,
        auth_timeout_seconds=0.05,
    )
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await managed._connect()

    # 2. Weekday market holiday (calendar returning None) pauses reconnects without counting fatal inactivity
    bot_config.reconnect.max_consecutive_failures = 2
    bot_config.reconnect.initial_delay_seconds = 0.01
    bot_config.reconnect.jitter_fraction = 0.0
    bot_config.reconnect.closed_market_poll_seconds = 0.01
    fatal_hol: list[str] = []
    holiday_polls = 0
    holiday_paused = asyncio.Event()

    class _HolidayStream:
        def __init__(self) -> None:
            self._handler = None
            self._stopping = False

        def set_disconnect_handler(self, h) -> None:
            self._handler = h

        def subscribe_bars(self, _h, *_s) -> None:
            return None

        def stop(self) -> None:
            self._stopping = True

        async def stop_ws(self) -> None:
            self._stopping = True

        async def close(self) -> None:
            return None

        async def _run_forever(self) -> None:
            nonlocal holiday_polls
            holiday_polls += 1
            assert self._handler is not None
            holiday_paused.set()
            if not await self._handler("stale holiday feed", is_data_timeout=True):
                self.stop()
                return

    shutdown_hol = asyncio.Event()
    stream_hol = MarketDataStream(
        bot_config,
        on_bar=lambda _b: asyncio.sleep(0),
        on_fatal_disconnect=fatal_hol.append,
        stream_factory=lambda _c: _HolidayStream(),
        clock=lambda: make_et_dt(2026, 5, 25, 10, 0),  # Monday holiday at 10:00 ET
        session_schedule_provider=lambda _d: None,
    )
    hol_task = asyncio.create_task(stream_hol.run(shutdown_hol))
    await asyncio.wait_for(holiday_paused.wait(), timeout=2.0)
    await asyncio.sleep(0.04)
    assert holiday_polls == 1
    shutdown_hol.set()
    await asyncio.wait_for(hol_task, timeout=2.0)
    assert stream_hol.consecutive_failures == 0
    assert fatal_hol == []

    # 3. Reconnect gap triggers gap recovery BEFORE forwarding resumed bar; failure marks history degraded
    events: list[tuple[Any, ...]] = []

    async def _gap_ok(after_min: datetime, before_min: datetime) -> bool:
        events.append(("gap", after_min, before_min))
        return True

    async def _record_bar(b: BarData) -> None:
        events.append(("bar", b.minute_key))

    stream_gap = MarketDataStream(
        bot_config,
        on_bar=_record_bar,
        gap_recovery_handler=_gap_ok,
    )
    await stream_gap.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0))
    # Simulate disconnect-driven reconnect needing gap recovery
    sh = asyncio.Event()
    assert await stream_gap._handle_internal_disconnect("drop", sh, is_data_timeout=False) is True
    await stream_gap.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 5), close=501.0))
    assert events == [
        ("bar", make_et_dt(2026, 5, 11, 10, 0)),
        ("gap", make_et_dt(2026, 5, 11, 10, 0), make_et_dt(2026, 5, 11, 10, 5)),
        ("bar", make_et_dt(2026, 5, 11, 10, 5)),
    ]
    assert stream_gap.history_degraded is False

    # Failed gap backfill marks history_degraded=True until next session
    async def _gap_fail(_a: datetime, _b: datetime) -> bool:
        return False

    stream_bad = MarketDataStream(bot_config, on_bar=_record_bar, gap_recovery_handler=_gap_fail)
    await stream_bad.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0))
    assert await stream_bad._handle_internal_disconnect("drop", sh, is_data_timeout=False) is True
    await stream_bad.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 3), close=501.0))
    assert stream_bad.history_degraded is True
    # Next session resets history_degraded
    await stream_bad.handle_raw_bar(make_bar(make_et_dt(2026, 5, 12, 9, 30), close=502.0))
    assert stream_bad.history_degraded is False

    # 4. Duplicate bar after reconnect does NOT consume _needs_gap_recovery before gap bar arrives
    events.clear()
    stream_dup = MarketDataStream(bot_config, on_bar=_record_bar, gap_recovery_handler=_gap_ok)
    await stream_dup.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0))
    assert await stream_dup._handle_internal_disconnect("drop", sh, is_data_timeout=False) is True
    # Duplicate 10:00 bar is ignored and preserves _needs_gap_recovery
    assert await stream_dup.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0)) is False
    # Advancing 10:05 bar still triggers gap backfill for 10:00..10:05
    assert await stream_dup.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 5), close=501.0)) is True
    assert events == [
        ("bar", make_et_dt(2026, 5, 11, 10, 0)),
        ("gap", make_et_dt(2026, 5, 11, 10, 0), make_et_dt(2026, 5, 11, 10, 5)),
        ("bar", make_et_dt(2026, 5, 11, 10, 5)),
    ]

    # 5. Startup mark_history_degraded(day1) persists across first buffered bar of day1 and clears on day2
    events.clear()
    stream_deg = MarketDataStream(bot_config, on_bar=_record_bar, gap_recovery_handler=_gap_ok)
    stream_deg.start_buffering()
    stream_deg.mark_history_degraded(date(2026, 5, 11))
    await stream_deg.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 9, 31), close=500.0))
    await stream_deg.flush_buffered_bars()
    assert stream_deg.history_degraded is True
    await stream_deg.handle_raw_bar(make_bar(make_et_dt(2026, 5, 12, 9, 30), close=501.0))
    assert stream_deg.history_degraded is False

    # 6. Buffered replay recovers internal gap across disconnect, ignores uninterrupted no-trade minutes, and aborts on shutdown
    events.clear()
    stream_buf_gap = MarketDataStream(bot_config, on_bar=_record_bar, gap_recovery_handler=_gap_ok)
    stream_buf_gap.start_buffering()
    await stream_buf_gap.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0))
    # Uninterrupted 10:02 (no eligible trades at 10:01) makes no backfill request
    await stream_buf_gap.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 2), close=500.2))
    # Disconnect before 10:05 marks 10:05 for gap recovery during buffered replay
    assert await stream_buf_gap._handle_internal_disconnect("drop", sh, is_data_timeout=False) is True
    await stream_buf_gap.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 5), close=500.5))
    await stream_buf_gap.flush_buffered_bars()
    assert events == [
        ("bar", make_et_dt(2026, 5, 11, 10, 0)),
        ("bar", make_et_dt(2026, 5, 11, 10, 2)),
        ("gap", make_et_dt(2026, 5, 11, 10, 2), make_et_dt(2026, 5, 11, 10, 5)),
        ("bar", make_et_dt(2026, 5, 11, 10, 5)),
    ]
    assert stream_buf_gap.history_degraded is False

    # 7. Buffered gap recovery aborts promptly when shutdown_event is set
    gap_started = asyncio.Event()
    gap_cancelled = asyncio.Event()

    async def _slow_gap(_a: datetime, _b: datetime) -> bool:
        gap_started.set()
        try:
            await asyncio.sleep(5.0)
            return True
        except asyncio.CancelledError:
            gap_cancelled.set()
            raise

    sh_replay = asyncio.Event()
    stream_abort = MarketDataStream(bot_config, on_bar=_record_bar, gap_recovery_handler=_slow_gap)
    stream_abort.start_buffering()
    await stream_abort.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0))
    assert await stream_abort._handle_internal_disconnect("drop", sh_replay, is_data_timeout=False) is True
    await stream_abort.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 4), close=500.4))
    flush_task = asyncio.create_task(stream_abort.flush_buffered_bars(shutdown_event=sh_replay))
    await asyncio.wait_for(gap_started.wait(), timeout=2.0)
    sh_replay.set()
    await asyncio.wait_for(flush_task, timeout=1.0)
    assert gap_cancelled.is_set()


@pytest.mark.asyncio
async def test_buffered_duplicate_keeps_recovery_and_caller_cancel_joins_work(bot_config) -> None:
    from conftest import make_bar

    events: list[tuple] = []

    async def _gap(after_min, before_min) -> bool:
        events.append(("gap", after_min, before_min))
        return True

    async def _on_bar(b: BarData) -> None:
        events.append(("bar", b.minute_key))

    # 1. Duplicate 10:00 after disconnect must not consume the pending recovery before advancing 10:05
    stream = MarketDataStream(bot_config, on_bar=_on_bar, gap_recovery_handler=_gap)
    await stream.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0))
    stream.start_buffering()
    sh = asyncio.Event()
    assert await stream._handle_internal_disconnect("drop", sh, is_data_timeout=False) is True
    await stream.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0))
    await stream.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 5), close=501.0))
    await stream.flush_buffered_bars()
    assert events == [
        ("bar", make_et_dt(2026, 5, 11, 10, 0)),
        ("gap", make_et_dt(2026, 5, 11, 10, 0), make_et_dt(2026, 5, 11, 10, 5)),
        ("bar", make_et_dt(2026, 5, 11, 10, 5)),
    ]
    assert stream.history_degraded is False

    # 2. Cancelling the flush caller cancels and joins the in-flight gap-recovery task
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _slow_gap(_a, _b) -> bool:
        started.set()
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return True

    stream2 = MarketDataStream(bot_config, on_bar=_on_bar, gap_recovery_handler=_slow_gap)
    await stream2.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0))
    stream2.start_buffering()
    assert await stream2._handle_internal_disconnect("drop", sh, is_data_timeout=False) is True
    await stream2.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 10, 4), close=500.4))
    flush_task = asyncio.create_task(stream2.flush_buffered_bars(shutdown_event=asyncio.Event()))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    flush_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flush_task
    assert cancelled.is_set()
