"""Async fire-and-forget webhook alert dispatcher with throttling and bounded queue."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date, datetime
import logging
import time
from typing import Any

import requests

from .config import AlertConfig
from .models import ET_TZ, to_et

logger = logging.getLogger(__name__)

_LEVEL_RANK: dict[str, int] = {
    "INFO": 10,
    "WARNING": 20,
    "ERROR": 30,
    "CRITICAL": 40,
}

WebhookSender = Callable[[str, dict[str, Any], float], None]


def _default_webhook_sender(url: str, body: dict[str, Any], timeout: float) -> None:
    resp = requests.post(url, json=body, timeout=min(timeout, 3.0))
    if resp.status_code >= 400:
        logger.warning("Alert webhook returned HTTP %s", resp.status_code)


class AlertManager:
    """Bounded, rate-limited, non-blocking webhook alert dispatcher."""

    def __init__(
        self,
        config: AlertConfig | None = None,
        *,
        sender: WebhookSender | None = None,
    ) -> None:
        self.config = config or AlertConfig()
        self._sender: WebhookSender = sender or _default_webhook_sender
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._last_sent_by_category: dict[str, float] = {}
        self._dropped_count: int = 0

    @property
    def enabled(self) -> bool:
        """Return True when a non-empty webhook URL is configured."""
        return bool(self.config.webhook_url and self.config.webhook_url.strip())

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    def _ensure_queue(self) -> asyncio.Queue[dict[str, Any]]:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self.config.max_queue_size)
        return self._queue

    def start(self) -> None:
        """Start background dispatcher task inside the active event loop."""
        if not self.enabled:
            return
        self._ensure_queue()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop(), name="alert-dispatcher")

    async def stop(self, *, drain_timeout: float = 2.0) -> None:
        """Drain queued alerts up to ``drain_timeout`` and stop worker task."""
        if self._worker_task is None:
            return
        queue = self._ensure_queue()
        if not queue.empty():
            try:
                await asyncio.wait_for(queue.join(), timeout=drain_timeout)
            except asyncio.TimeoutError:
                pass
        if not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        self._worker_task = None

    def emit(
        self,
        category: str,
        level: str,
        message: str,
        *,
        payload: dict[str, Any] | None = None,
        now_et: datetime | None = None,
    ) -> bool:
        """Enqueue an alert without blocking; returns True if queued."""
        if not self.enabled:
            return False
        try:
            norm_level = level.strip().upper()
            if _LEVEL_RANK.get(norm_level, 10) < _LEVEL_RANK.get(self.config.min_level, 10):
                return False

            now_mono = time.monotonic()
            last_mono = self._last_sent_by_category.get(category)
            if (
                last_mono is not None
                and self.config.rate_limit_seconds > 0.0
                and (now_mono - last_mono) < self.config.rate_limit_seconds
            ):
                return False

            ts_et = to_et(now_et) if now_et is not None else datetime.now(ET_TZ)
            event_body: dict[str, Any] = {
                "category": category,
                "level": norm_level,
                "ts_et": ts_et.isoformat(),
                "message": message,
                "text": f"[{norm_level}] ({category}) {message}",
            }
            if payload:
                event_body["details"] = dict(payload)

            queue = self._ensure_queue()
            try:
                queue.put_nowait(event_body)
            except asyncio.QueueFull:
                self._dropped_count += 1
                logger.warning("Alert queue full; dropping %s alert.", category)
                return False

            self._last_sent_by_category[category] = now_mono
            if self._worker_task is None or self._worker_task.done():
                try:
                    asyncio.get_running_loop()
                    self.start()
                except RuntimeError:
                    pass
            return True
        except Exception as exc:
            logger.error("AlertManager.emit failed: %s", exc)
            return False

    async def _dispatch_one(self, body: dict[str, Any]) -> None:
        url = self.config.webhook_url
        if not url:
            return
        timeout = min(float(self.config.timeout_seconds), 3.0)
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._sender, url, body, timeout),
                timeout=timeout + 0.25,
            )
        except Exception as exc:
            logger.warning("Alert delivery failed (%s): %s", body.get("category"), exc)

    async def _worker_loop(self) -> None:
        queue = self._ensure_queue()
        while True:
            body = await queue.get()
            try:
                await self._dispatch_one(body)
            finally:
                queue.task_done()


def format_daily_summary(
    session_date: date,
    *,
    realized_pnl_usd: float,
    open_positions_count: int,
    kill_switch_active: bool,
) -> str:
    """Format the 15:35 ET end-of-day summary alert message."""
    return (
        f"Daily summary {session_date.isoformat()}: "
        f"realized_pnl=${realized_pnl_usd:,.2f}, "
        f"open_positions={open_positions_count}, "
        f"kill_switch={kill_switch_active}"
    )
