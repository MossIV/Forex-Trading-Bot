"""Async Alpaca StockDataStream consumer with ET normalization, dedup, and backoff."""

from __future__ import annotations

import asyncio
import logging
import math
import random
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time
from typing import Any

from alpaca.data.live.stock import StockDataStream

from .config import BotConfig
from .models import ET_TZ, BarData, to_et

logger = logging.getLogger(__name__)

BarHandler = Callable[[BarData], Awaitable[None]]
FatalDisconnectCallback = Callable[[str], None]
DisconnectHook = Callable[..., Awaitable[bool]]
StreamFactory = Callable[[BotConfig], Any]


class ManagedStockDataStream(StockDataStream):
    """StockDataStream subclass forwarding SDK-handled reconnects to MarketDataStream."""

    def __init__(
        self,
        *args: Any,
        on_internal_disconnect: DisconnectHook | None = None,
        auth_timeout_seconds: float = 15.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._on_internal_disconnect = on_internal_disconnect
        self._auth_timeout_seconds = auth_timeout_seconds
        self._last_disconnect_was_stale = False

    def set_disconnect_handler(self, handler: DisconnectHook) -> None:
        """Attach an async disconnect callback invoked on SDK-managed reconnects."""
        self._on_internal_disconnect = handler

    async def _auth(self) -> None:
        await asyncio.wait_for(super()._auth(), timeout=self._auth_timeout_seconds)

    async def _consume(self, run: Any = None) -> bool:
        self._last_disconnect_was_stale = False
        stale = await super()._consume(run)
        self._last_disconnect_was_stale = bool(stale)
        return stale

    async def _wait_before_reconnect(self, retries: int, run: Any) -> None:
        if getattr(run, "stopping", False):
            return
        was_stale = self._last_disconnect_was_stale
        self._last_disconnect_was_stale = False
        if self._on_internal_disconnect is not None:
            reason = (
                f"StockDataStream data inactivity timeout (attempt={retries})"
                if was_stale
                else f"StockDataStream SDK reconnect (attempt={retries})"
            )
            try:
                should_continue = await self._on_internal_disconnect(
                    reason,
                    is_data_timeout=was_stale,
                )
            except TypeError:
                should_continue = await self._on_internal_disconnect(reason)
            if not should_continue:
                self.stop()
            return
        await super()._wait_before_reconnect(retries, run)


def _default_stream_factory(config: BotConfig) -> ManagedStockDataStream:
    return ManagedStockDataStream(
        api_key=config.broker.api_key_id.get_secret_value(),
        secret_key=config.broker.api_secret_key.get_secret_value(),
        feed=config.broker.data_feed.to_alpaca_feed(),
        data_timeout=config.reconnect.data_timeout_seconds,
        auth_timeout_seconds=config.reconnect.auth_timeout_seconds,
    )


class MarketDataStream:
    """Consumes real-time 1-minute bars via alpaca-py StockDataStream."""

    def __init__(
        self,
        config: BotConfig,
        on_bar: BarHandler,
        *,
        on_fatal_disconnect: FatalDisconnectCallback | None = None,
        stream_factory: StreamFactory | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.symbol = config.broker.symbol
        self.on_bar = on_bar
        self.on_fatal_disconnect = on_fatal_disconnect
        self._stream_factory = stream_factory or _default_stream_factory
        self._clock = clock or (lambda: datetime.now(ET_TZ))

        self._window: deque[BarData] = deque(maxlen=config.session.rolling_window_size)
        self._session_date: date | None = None
        self._seen_minutes: set[datetime] = set()
        self._last_minute: datetime | None = None
        self._consecutive_failures: int = 0
        self._fatal_triggered: bool = False
        self._active_stream: Any | None = None

    def _is_market_active(self, now_et: datetime) -> bool:
        ts_et = to_et(now_et)
        if ts_et.weekday() >= 5:
            return False
        t = ts_et.timetz().replace(tzinfo=None)
        if self.config.session.include_extended_hours:
            return time(4, 0) <= t < time(20, 0)
        return self.config.session.market_open <= t < self.config.session.market_close

    @property
    def bars(self) -> list[BarData]:
        """Return a snapshot list of the current session's rolling 1m bars."""
        return list(self._window)

    @property
    def consecutive_failures(self) -> int:
        """Return current consecutive WebSocket failure count."""
        return self._consecutive_failures

    def _is_in_session(self, ts_et: datetime) -> bool:
        if self.config.session.include_extended_hours:
            return True
        t = ts_et.timetz().replace(tzinfo=None)
        return self.config.session.market_open <= t < self.config.session.market_close

    def _to_bar_data(self, raw_bar: Any) -> BarData:
        if isinstance(raw_bar, BarData):
            return raw_bar
        if isinstance(raw_bar, dict):
            return BarData(
                symbol=str(raw_bar["symbol"]).upper(),
                timestamp=raw_bar["timestamp"],
                open=float(raw_bar["open"]),
                high=float(raw_bar["high"]),
                low=float(raw_bar["low"]),
                close=float(raw_bar["close"]),
                volume=float(raw_bar["volume"]),
                vwap=float(raw_bar["vwap"]) if raw_bar.get("vwap") is not None else None,
                trade_count=int(raw_bar["trade_count"])
                if raw_bar.get("trade_count") is not None
                else None,
            )
        return BarData(
            symbol=str(raw_bar.symbol).upper(),
            timestamp=raw_bar.timestamp,
            open=float(raw_bar.open),
            high=float(raw_bar.high),
            low=float(raw_bar.low),
            close=float(raw_bar.close),
            volume=float(raw_bar.volume),
            vwap=float(raw_bar.vwap) if getattr(raw_bar, "vwap", None) is not None else None,
            trade_count=int(raw_bar.trade_count)
            if getattr(raw_bar, "trade_count", None) is not None
            else None,
        )

    def _reset_session(self, session_date: date) -> None:
        self._session_date = session_date
        self._window.clear()
        self._seen_minutes.clear()
        self._last_minute = None

    def _accept_bar(self, raw_bar: Any) -> BarData | None:
        bar = self._to_bar_data(raw_bar)
        if bar.symbol != self.symbol:
            return None

        ts_et = to_et(bar.timestamp)
        if not self._is_in_session(ts_et):
            logger.debug("Stream filtered out-of-session bar at %s", ts_et.isoformat())
            return None

        bar_date = ts_et.date()
        if self._session_date is None or bar_date > self._session_date:
            self._reset_session(bar_date)
        elif bar_date < self._session_date:
            return None

        minute_key = bar.minute_key
        if minute_key in self._seen_minutes:
            logger.debug("Stream ignored duplicate/recalculated bar at %s", minute_key.isoformat())
            return None
        if self._last_minute is not None and minute_key < self._last_minute:
            logger.debug(
                "Stream ignored out-of-order bar %s < %s",
                minute_key.isoformat(),
                self._last_minute.isoformat(),
            )
            return None

        self._seen_minutes.add(minute_key)
        self._last_minute = minute_key
        self._window.append(bar)
        return bar

    def seed_bar(self, raw_bar: Any) -> BarData | None:
        """Buffer a historical regular-session bar without triggering live callbacks."""
        return self._accept_bar(raw_bar)

    async def handle_raw_bar(self, raw_bar: Any) -> bool:
        """Normalize, filter, deduplicate, buffer, and forward an incoming 1m bar.

        Returns True if the bar was accepted and forwarded, False if filtered/deduplicated.
        """
        bar = self._accept_bar(raw_bar)
        if bar is None:
            return False

        self._consecutive_failures = 0
        await self.on_bar(bar)
        return True

    def compute_backoff_delay(self, failure_attempt: int) -> float:
        """Compute bounded exponential backoff delay with jitter without overflow."""
        rc = self.config.reconnect
        if rc.backoff_multiplier <= 1.0 or rc.max_delay_seconds <= rc.initial_delay_seconds:
            base = min(rc.max_delay_seconds, rc.initial_delay_seconds)
        else:
            max_exp = math.log(rc.max_delay_seconds / rc.initial_delay_seconds, rc.backoff_multiplier)
            exp = min(float(max(0, failure_attempt - 1)), max_exp)
            base = min(rc.max_delay_seconds, rc.initial_delay_seconds * (rc.backoff_multiplier ** exp))
        if rc.jitter_fraction <= 0.0:
            return base
        jitter = random.uniform(0.0, rc.jitter_fraction * base)
        return min(rc.max_delay_seconds, base + jitter)

    async def _handle_internal_disconnect(
        self,
        reason: str,
        shutdown_event: asyncio.Event,
        *,
        is_data_timeout: bool = False,
    ) -> bool:
        """Record an SDK-handled disconnect, apply backoff, and enforce max_consecutive_failures."""
        if shutdown_event.is_set():
            return False

        if is_data_timeout and not self._is_market_active(self._clock()):
            delay = self.compute_backoff_delay(1)
            logger.info(
                "%s occurred while market is closed; resetting stream without counting fatal failure (backoff %.2fs).",
                reason,
                delay,
            )
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=delay)
                return False
            except asyncio.TimeoutError:
                return not shutdown_event.is_set()

        rc = self.config.reconnect
        self._consecutive_failures += 1
        logger.warning(
            "%s — failure %d/%d",
            reason,
            self._consecutive_failures,
            rc.max_consecutive_failures,
        )

        if self._consecutive_failures >= rc.max_consecutive_failures:
            fatal_msg = (
                f"StockDataStream exceeded {rc.max_consecutive_failures} consecutive failures."
            )
            logger.critical(fatal_msg)
            self._fatal_triggered = True
            if self.on_fatal_disconnect is not None:
                self.on_fatal_disconnect(fatal_msg)
            return False

        delay = self.compute_backoff_delay(self._consecutive_failures)
        logger.info(
            "Backing off StockDataStream reconnect for %.2fs (attempt %d/%d)...",
            delay,
            self._consecutive_failures,
            rc.max_consecutive_failures,
        )
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=delay)
            return False
        except asyncio.TimeoutError:
            return not shutdown_event.is_set()

    async def _close_active_stream(self) -> None:
        stream = self._active_stream
        self._active_stream = None
        if stream is None:
            return
        try:
            stop_ws = getattr(stream, "stop_ws", None)
            if callable(stop_ws):
                res = stop_ws()
                if asyncio.iscoroutine(res):
                    await res
        except Exception as exc:  # pragma: no cover - defensive cleanup
            logger.debug("Error during stream.stop_ws(): %s", exc)
        try:
            close = getattr(stream, "close", None)
            if callable(close):
                res = close()
                if asyncio.iscoroutine(res):
                    await res
        except Exception as exc:  # pragma: no cover - defensive cleanup
            logger.debug("Error during stream.close(): %s", exc)

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Run the WebSocket stream until shutdown_event is set or max failures hit."""
        rc = self.config.reconnect
        self._fatal_triggered = False

        while not shutdown_event.is_set() and not self._fatal_triggered:
            run_task: asyncio.Task[None] | None = None
            shutdown_task: asyncio.Task[bool] | None = None
            started_at = asyncio.get_running_loop().time()

            try:
                stream = self._stream_factory(self.config)
                self._active_stream = stream
                set_handler = getattr(stream, "set_disconnect_handler", None)
                if callable(set_handler):
                    set_handler(
                        lambda reason, is_data_timeout=False: self._handle_internal_disconnect(
                            reason,
                            shutdown_event,
                            is_data_timeout=is_data_timeout,
                        )
                    )

                stream.subscribe_bars(self.handle_raw_bar, self.symbol)

                run_task = asyncio.create_task(stream._run_forever(), name="alpaca-stock-stream")
                shutdown_task = asyncio.create_task(shutdown_event.wait(), name="stream-shutdown-wait")

                _, pending = await asyncio.wait(
                    {run_task, shutdown_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()

                if shutdown_event.is_set():
                    await self._close_active_stream()
                    await asyncio.gather(*pending, return_exceptions=True)
                    await asyncio.gather(run_task, return_exceptions=True)
                    break

                if self._fatal_triggered:
                    await asyncio.gather(*pending, return_exceptions=True)
                    break

                exc = run_task.exception() if not run_task.cancelled() else None
                elapsed = asyncio.get_running_loop().time() - started_at
                if exc is not None:
                    logger.warning("StockDataStream disconnected with error: %s", exc)
                else:
                    logger.warning("StockDataStream exited unexpectedly after %.1fs.", elapsed)

                if elapsed >= 60.0 and exc is None:
                    self._consecutive_failures = 1
                else:
                    self._consecutive_failures += 1
            except asyncio.CancelledError:
                if shutdown_task is not None:
                    shutdown_task.cancel()
                if run_task is not None:
                    run_task.cancel()
                await self._close_active_stream()
                tasks_to_await = [t for t in (run_task, shutdown_task) if t is not None]
                if tasks_to_await:
                    await asyncio.gather(*tasks_to_await, return_exceptions=True)
                raise
            except Exception as setup_exc:
                if shutdown_task is not None:
                    shutdown_task.cancel()
                if run_task is not None:
                    run_task.cancel()
                tasks_to_await = [t for t in (run_task, shutdown_task) if t is not None]
                if tasks_to_await:
                    await asyncio.gather(*tasks_to_await, return_exceptions=True)
                logger.warning("StockDataStream setup/subscription failed: %s", setup_exc)
                self._consecutive_failures += 1
            finally:
                await self._close_active_stream()

            if self._consecutive_failures >= rc.max_consecutive_failures:
                reason = (
                    f"StockDataStream exceeded {rc.max_consecutive_failures} consecutive failures."
                )
                logger.critical(reason)
                self._fatal_triggered = True
                if self.on_fatal_disconnect is not None:
                    self.on_fatal_disconnect(reason)
                break

            delay = self.compute_backoff_delay(self._consecutive_failures)
            logger.info(
                "Reconnecting StockDataStream in %.2fs (attempt %d/%d)...",
                delay,
                self._consecutive_failures,
                rc.max_consecutive_failures,
            )
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue
