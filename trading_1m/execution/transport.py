"""Bounded HTTP transport, retry/rate-limit handling, and in-flight mutation tracking."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import math
import re
import threading
from typing import Any, TypeVar
from uuid import uuid4

import requests
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderStatus

logger = logging.getLogger("trading_1m.options_executor")

T = TypeVar("T")

_TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}
_TERMINAL_ORDER_STATUSES = {
    OrderStatus.FILLED,
    OrderStatus.CANCELED,
    OrderStatus.EXPIRED,
    OrderStatus.REJECTED,
    OrderStatus.DONE_FOR_DAY,
    OrderStatus.SUSPENDED,
    OrderStatus.REPLACED,
}
_FAILED_OR_EMPTY_STATUSES = {
    OrderStatus.CANCELED,
    OrderStatus.EXPIRED,
    OrderStatus.REJECTED,
    OrderStatus.DONE_FOR_DAY,
    OrderStatus.SUSPENDED,
    OrderStatus.REPLACED,
}
_OCC_OPTION_RE = re.compile(r"^([A-Z]{1,6})\d{6}[CP]\d{8}$")


class _SubmissionAbortedError(Exception):
    """Raised when a pre-submit guard aborts an order submission before sending."""


class _AbortRequestedError(Exception):
    """Raised when an urgent abort event interrupts an in-progress non-urgent wait."""


async def _await_or_abort(coro: Awaitable[T], abort_event: asyncio.Event | None) -> T:
    """Await ``coro`` unless ``abort_event`` fires first, cancelling the wait cleanly."""
    if abort_event is None:
        return await coro
    if abort_event.is_set():
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        raise _AbortRequestedError("Execution interrupted by abort event.")

    op_task: asyncio.Task[T] = asyncio.create_task(coro)  # type: ignore[arg-type]
    abort_task: asyncio.Task[bool] = asyncio.create_task(abort_event.wait())
    try:
        done, pending = await asyncio.wait(
            {op_task, abort_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        if op_task in done:
            return op_task.result()
        raise _AbortRequestedError("Execution interrupted by abort event.")
    except BaseException:
        for task in (op_task, abort_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(op_task, abort_task, return_exceptions=True)
        raise


class _TimeoutSession(requests.Session):
    """Requests Session enforcing a default and per-thread transport timeout."""

    def __init__(self, default_timeout: float) -> None:
        super().__init__()
        self._default_timeout = default_timeout
        self._local = threading.local()

    def set_thread_timeout(self, timeout: float | None) -> None:
        self._local.timeout = timeout

    def request(self, method: str | bytes, url: str | bytes, **kwargs: Any) -> requests.Response:
        if kwargs.get("timeout") is None:
            thread_timeout = getattr(self._local, "timeout", None)
            kwargs["timeout"] = thread_timeout if thread_timeout is not None else self._default_timeout
        return super().request(method, url, **kwargs)


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        parsed = float(str(value))
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return parsed


def _extract_status_code(exc: APIError) -> int | None:
    code = getattr(exc, "status_code", None)
    if code is not None:
        return int(code)
    http_err = getattr(exc, "_http_error", None)
    resp = getattr(http_err, "response", None)
    return getattr(resp, "status_code", None)


def _extract_retry_after(exc: APIError) -> float | None:
    http_err = getattr(exc, "_http_error", None)
    resp = getattr(http_err, "response", None)
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _normalize_order_status(status: Any) -> OrderStatus | str:
    if isinstance(status, OrderStatus):
        return status
    raw = str(status).lower()
    for member in OrderStatus:
        if member.value == raw:
            return member
    return raw


def _configure_sdk_client(client: Any, session: _TimeoutSession) -> None:
    """Attach bounded transport timeouts and disable blind SDK-internal retries."""
    if hasattr(client, "_session") and isinstance(getattr(client, "_session"), requests.Session):
        client._session = session
    if hasattr(client, "_retry"):
        client._retry = 0


def _call_with_thread_timeout(
    session: _TimeoutSession,
    timeout: float | None,
    before_dispatch: Callable[[], bool] | None,
    fn: Callable[..., T],
    *args: Any,
    **kwargs: Any,
) -> T:
    if before_dispatch is not None and not before_dispatch():
        raise _SubmissionAbortedError("Pre-dispatch guard blocked broker call.")
    session.set_thread_timeout(timeout)
    try:
        return fn(*args, **kwargs)
    finally:
        session.set_thread_timeout(None)


class TransportMixin:
    """Mixin managing bounded SDK retries, API error tracking, and in-flight mutations."""

    config: Any
    risk_manager: Any
    _http_session: _TimeoutSession
    _inflight_tasks: set[asyncio.Task[Any]]
    _inflight_meta: dict[asyncio.Task[Any], dict[str, Any]]
    _inflight_tokens: dict[asyncio.Task[Any], str]
    _unacknowledged_mutations: dict[str, dict[str, Any]]
    _known_order_ids: set[str]
    _broker_mutation_attempted: bool

    @property
    def has_broker_mutation(self) -> bool:
        """Return True if this executor attempted any broker order mutation."""
        return self._broker_mutation_attempted

    def _handoff_mutation_to_risk_manager(self, entry: dict[str, Any]) -> bool:
        if self.risk_manager is None:
            return False
        oid = entry.get("order_id")
        coid = entry.get("client_order_id")
        key = entry.get("order_key") or oid or coid
        if not key:
            return True
        try:
            self.risk_manager.register_unresolved_order(
                str(key),
                symbol=str(entry.get("symbol") or self.config.broker.symbol),
                side=str(entry.get("side") or "unknown"),
                qty=int(entry.get("qty") or 0),
                client_order_id=coid,
                client_order_ids=list(entry.get("client_order_ids") or []),
                order_id=oid,
                is_stop_out=bool(entry.get("is_stop_out", False)),
                entry_price=entry.get("entry_price"),
                direction=int(entry.get("direction", 1)),
                order_chain=list(entry.get("order_chain") or []),
                unscoped=not bool(entry.get("symbol")),
                is_exit=bool(entry.get("is_exit", False)),
            )
            return True
        except Exception as exc:
            logger.error("Failed to hand off completed mutation %s to RiskManager: %s", key, exc)
            return False

    def _on_inflight_done(self, task: asyncio.Task[Any]) -> None:
        self._inflight_tasks.discard(task)
        self._inflight_meta.pop(task, None)
        token = self._inflight_tokens.pop(task, None)
        if not task.cancelled():
            exc = task.exception()
            if token is not None and token in self._unacknowledged_mutations:
                entry = self._unacknowledged_mutations[token]
                has_prior_order = bool(entry.get("order_id") or entry.get("order_chain"))
                if exc is None:
                    res_obj = task.result()
                    oid = getattr(res_obj, "id", None)
                    if oid:
                        oid_str = str(oid)
                        self._known_order_ids.add(oid_str)
                        entry["order_id"] = oid_str
                        chain = list(entry.get("order_chain") or [])
                        if oid_str not in chain:
                            chain.append(oid_str)
                        entry["order_chain"] = chain
                    entry["completed"] = True
                    if entry.get("lifecycle_returned") and self._handoff_mutation_to_risk_manager(entry):
                        self._unacknowledged_mutations.pop(token, None)
                elif isinstance(exc, _SubmissionAbortedError):
                    if has_prior_order:
                        entry["completed"] = True
                        if entry.get("lifecycle_returned") and self._handoff_mutation_to_risk_manager(entry):
                            self._unacknowledged_mutations.pop(token, None)
                    else:
                        self._unacknowledged_mutations.pop(token, None)
                elif isinstance(exc, APIError):
                    code = _extract_status_code(exc)
                    if code is not None and code < 500 and not has_prior_order:
                        self._unacknowledged_mutations.pop(token, None)
                    elif code is not None and code < 500 and entry.get("lifecycle_returned"):
                        # Rejected replace after timeout did not spawn a new order; predecessor stays unresolved.
                        self._unacknowledged_mutations.pop(token, None)
                    else:
                        entry["completed"] = True
                        if entry.get("lifecycle_returned") and self._handoff_mutation_to_risk_manager(entry):
                            self._unacknowledged_mutations.pop(token, None)
                else:
                    entry["completed"] = True
                    if entry.get("lifecycle_returned") and self._handoff_mutation_to_risk_manager(entry):
                        self._unacknowledged_mutations.pop(token, None)

    def pop_completed_unacknowledged_mutations(self) -> list[dict[str, Any]]:
        """Return and clear mutations whose HTTP call finished without lifecycle settlement."""
        active_tokens = set(self._inflight_tokens.values())
        completed: list[dict[str, Any]] = []
        for token in list(self._unacknowledged_mutations.keys()):
            if token not in active_tokens:
                meta = self._unacknowledged_mutations.pop(token, None)
                if meta is not None:
                    completed.append(dict(meta))
        return completed

    def handoff_completed_unacknowledged_mutations(self) -> int:
        """Hand off completed unacknowledged mutations, removing each only if handoff succeeds."""
        active_tokens = set(self._inflight_tokens.values())
        handed_off = 0
        for token in list(self._unacknowledged_mutations.keys()):
            if token in active_tokens:
                continue
            meta = self._unacknowledged_mutations.get(token)
            if meta is None:
                continue
            if self._handoff_mutation_to_risk_manager(dict(meta)):
                self._unacknowledged_mutations.pop(token, None)
                handed_off += 1
        return handed_off

    def _safe_record_api_success(self) -> None:
        if self.risk_manager is None:
            return
        try:
            self.risk_manager.record_api_success()
        except OSError as exc:
            logger.error("Failed to persist API success reset: %s", exc)

    def _safe_record_api_error(self, context: str) -> None:
        if self.risk_manager is None:
            return
        try:
            self.risk_manager.record_api_error(context)
        except OSError as exc:
            logger.error("Failed to persist API error count (%s): %s", context, exc)

    async def drain_inflight_tasks(self, timeout: float = 5.0) -> list[dict[str, Any]]:
        """Wait briefly for shielded in-flight mutations; return metadata for any still running."""
        pending = [t for t in self._inflight_tasks if not t.done()]
        if not pending:
            return []
        _, still_pending = await asyncio.wait(pending, timeout=timeout)
        if still_pending:
            logger.warning(
                "Timed out draining %d in-flight broker tasks; keeping tracked.",
                len(still_pending),
            )
            pending_meta: list[dict[str, Any]] = []
            for task in still_pending:
                meta = self._inflight_meta.get(task)
                if meta is not None:
                    pending_meta.append(dict(meta))
                else:
                    pending_meta.append({"context": "unknown_inflight_mutation"})
            return pending_meta
        return []

    async def _call_with_retry(
        self,
        context: str,
        fn: Callable[..., T],
        *args: Any,
        allow_retry: bool = True,
        deadline: float | None = None,
        track_inflight: bool = False,
        before_attempt: Callable[[], bool] | None = None,
        inflight_metadata: dict[str, Any] | None = None,
        unacked_key: str | None = None,
        **kwargs: Any,
    ) -> T:
        max_retries = self.config.risk.rate_limit_max_retries
        base_backoff = self.config.risk.rate_limit_base_backoff_seconds
        loop = asyncio.get_running_loop()

        for attempt in range(max_retries + 1):
            if before_attempt is not None and not before_attempt():
                raise _SubmissionAbortedError(
                    f"{context} aborted by pre-attempt guard before attempt {attempt + 1}."
                )

            http_timeout: float = self.config.options.http_timeout_seconds
            wait_timeout: float | None = None
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0.0:
                    raise TimeoutError(f"{context} exceeded lifecycle deadline")
                wait_timeout = min(self.config.options.http_timeout_seconds, remaining)
                http_timeout = min(self.config.options.http_timeout_seconds, max(0.05, remaining))

            worker_task: asyncio.Task[T] | None = None
            try:
                if track_inflight:
                    self._broker_mutation_attempted = True
                worker_task = asyncio.create_task(
                    asyncio.to_thread(
                        _call_with_thread_timeout,
                        self._http_session,
                        http_timeout,
                        before_attempt,
                        fn,
                        *args,
                        **kwargs,
                    )
                )
                if track_inflight:
                    self._inflight_tasks.add(worker_task)
                    if inflight_metadata is not None:
                        self._inflight_meta[worker_task] = dict(inflight_metadata)
                    else:
                        self._inflight_meta[worker_task] = {"context": context}
                    token = unacked_key or str(self._inflight_meta[worker_task].get("order_key") or uuid4().hex)
                    self._inflight_tokens[worker_task] = token
                    existing_unacked = self._unacknowledged_mutations.get(token)
                    merged_unacked = dict(existing_unacked or {})
                    merged_unacked.update(self._inflight_meta[worker_task])
                    if existing_unacked:
                        merged_chain = list(existing_unacked.get("order_chain") or [])
                        for cid in self._inflight_meta[worker_task].get("order_chain") or []:
                            if cid and cid not in merged_chain:
                                merged_chain.append(cid)
                        if merged_chain:
                            merged_unacked["order_chain"] = merged_chain
                        merged_coids = list(existing_unacked.get("client_order_ids") or [])
                        for coid in self._inflight_meta[worker_task].get("client_order_ids") or []:
                            if coid and coid not in merged_coids:
                                merged_coids.append(coid)
                        if merged_coids:
                            merged_unacked["client_order_ids"] = merged_coids
                        if existing_unacked.get("order_id") and not self._inflight_meta[worker_task].get("order_id"):
                            merged_unacked["order_id"] = existing_unacked["order_id"]
                    merged_unacked["completed"] = False
                    self._unacknowledged_mutations[token] = merged_unacked
                    worker_task.add_done_callback(self._on_inflight_done)

                if deadline is not None:
                    awaitable = asyncio.shield(worker_task) if track_inflight else worker_task
                    result = await asyncio.wait_for(awaitable, timeout=wait_timeout)
                elif track_inflight:
                    result = await asyncio.shield(worker_task)
                else:
                    result = await worker_task
            except APIError as exc:
                status_code = _extract_status_code(exc)
                if allow_retry:
                    retryable = status_code in {429, 500, 502, 503, 504}
                else:
                    # Non-idempotent mutations only retry explicit 429 rate-limit rejections.
                    retryable = status_code == 429

                if retryable and attempt < max_retries:
                    retry_after = _extract_retry_after(exc)
                    delay = retry_after if retry_after is not None else base_backoff * (2**attempt)
                    if deadline is not None:
                        remaining = deadline - loop.time()
                        if remaining <= 0.0:
                            self._safe_record_api_error(context)
                            raise
                        delay = min(delay, remaining)
                    logger.warning(
                        "Retryable Alpaca APIError (%s) during %s (attempt %d/%d); sleeping %.2fs",
                        status_code,
                        context,
                        attempt + 1,
                        max_retries,
                        delay,
                    )
                    if delay > 0.0:
                        await asyncio.sleep(delay)
                    continue
                self._safe_record_api_error(context)
                raise
            except (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError, requests.RequestException) as exc:
                if allow_retry and attempt < max_retries:
                    delay = base_backoff * (2**attempt)
                    if deadline is not None:
                        remaining = deadline - loop.time()
                        if remaining <= 0.0:
                            self._safe_record_api_error(context)
                            raise
                        delay = min(delay, remaining)
                    logger.warning(
                        "Transient network error during %s (%s); sleeping %.2fs",
                        context,
                        exc,
                        delay,
                    )
                    if delay > 0.0:
                        await asyncio.sleep(delay)
                    continue
                self._safe_record_api_error(context)
                raise
            else:
                self._safe_record_api_success()
                return result

        raise RuntimeError(f"Unreachable retry loop termination for {context}")
