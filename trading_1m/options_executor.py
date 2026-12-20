"""Options contract selection, daily caching, and limit-only execution via alpaca-py."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import re
import threading
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

import requests
from alpaca.common.exceptions import APIError
from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.requests import OptionLatestQuoteRequest, OptionSnapshotRequest
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import (
    AssetClass,
    AssetStatus,
    ContractType,
    OrderSide,
    OrderStatus,
    QueryOrderStatus,
    TimeInForce,
)
from alpaca.trading.models import Order
from alpaca.trading.requests import (
    GetCalendarRequest,
    GetOptionContractsRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    ReplaceOrderRequest,
)

from .config import BotConfig
from .models import (
    ExecutionResult,
    OptionContractCandidate,
    OptionQuote,
    OptionSideType,
    to_et,
)

if TYPE_CHECKING:
    from .risk_manager import RiskManager

logger = logging.getLogger(__name__)

T = TypeVar("T")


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

# Note: OrderStatus.STOPPED indicates a guaranteed trade not yet executed, so keep polling.
# OrderStatus.REPLACED is terminal for that individual order ID once superseded.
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


def round_to_tick(price: float, tick_size: float = 0.01) -> float:
    """Round an option price cleanly to the contract tick increment."""
    if tick_size <= 0.0:
        return round(price, 2)
    d_price = Decimal(str(price))
    d_tick = Decimal(str(tick_size))
    rounded = (d_price / d_tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * d_tick
    return float(max(d_tick, rounded))


def floor_to_tick(price: float | Decimal, tick_size: float = 0.01) -> float:
    """Round an option price down to a valid tick increment without crossing above price."""
    if tick_size <= 0.0:
        return round(float(price), 2)
    d_price = price if isinstance(price, Decimal) else Decimal(str(price))
    d_tick = Decimal(str(tick_size))
    floored = (d_price / d_tick).quantize(Decimal("1"), rounding=ROUND_FLOOR) * d_tick
    return float(floored)


def ceil_to_tick(price: float | Decimal, tick_size: float = 0.01) -> float:
    """Round an option price up to a valid tick increment without crossing below price."""
    if tick_size <= 0.0:
        return round(float(price), 2)
    d_price = price if isinstance(price, Decimal) else Decimal(str(price))
    d_tick = Decimal(str(tick_size))
    ceiled = (d_price / d_tick).quantize(Decimal("1"), rounding=ROUND_CEILING) * d_tick
    return float(max(d_tick, ceiled))


def compute_limit_price(
    quote: OptionQuote,
    side: OrderSide,
    slippage_offset: float,
    *,
    tick_size: float = 0.01,
    aggressive: bool = False,
) -> float:
    """Compute a limit price anchored at mid ± slippage_offset, strictly bounded by BBO."""
    d_bid = Decimal(str(quote.bid_price))
    d_ask = Decimal(str(quote.ask_price))
    d_mid = (d_bid + d_ask) / Decimal("2")
    d_off = Decimal(str(slippage_offset))

    if side == OrderSide.BUY:
        upper = floor_to_tick(d_ask, tick_size)
        if upper < tick_size:
            raise ValueError(
                f"Ask price {quote.ask_price} cannot be rounded to a valid tick >= {tick_size}."
            )
        raw = d_ask if aggressive else min(d_ask, d_mid + d_off)
        floored = floor_to_tick(raw, tick_size)
        return float(max(tick_size, min(upper, floored)))

    lower = ceil_to_tick(d_bid, tick_size)
    raw = d_bid if aggressive else max(d_bid, d_mid - d_off)
    ceiled = ceil_to_tick(raw, tick_size)
    return float(max(tick_size, max(lower, ceiled)))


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


class OptionsExecutor:
    """Handles SPY option contract discovery, daily caching, and limit-order lifecycle."""

    def __init__(
        self,
        config: BotConfig,
        *,
        trading_client: TradingClient | None = None,
        option_data_client: OptionHistoricalDataClient | None = None,
        risk_manager: RiskManager | None = None,
    ) -> None:
        self.config = config
        self.risk_manager = risk_manager
        self._http_session = _TimeoutSession(config.options.http_timeout_seconds)

        api_key = config.broker.api_key_id.get_secret_value()
        secret_key = config.broker.api_secret_key.get_secret_value()

        if trading_client is not None:
            self.trading_client = trading_client
        else:
            self.trading_client = TradingClient(
                api_key=api_key,
                secret_key=secret_key,
                paper=config.broker.paper,
            )
            _configure_sdk_client(self.trading_client, self._http_session)

        if option_data_client is not None:
            self.option_data_client = option_data_client
        else:
            self.option_data_client = OptionHistoricalDataClient(
                api_key=api_key,
                secret_key=secret_key,
            )
            _configure_sdk_client(self.option_data_client, self._http_session)

        self._contract_cache_date: date | None = None
        self._cached_contracts: list[OptionContractCandidate] = []
        self._cache_strike_min: float | None = None
        self._cache_strike_max: float | None = None
        self._symbol_to_underlying: dict[str, str] = {}
        self._calendar_cache: dict[date, tuple[time, time] | None] = {}
        self._inflight_tasks: set[asyncio.Task[Any]] = set()
        self._inflight_meta: dict[asyncio.Task[Any], dict[str, Any]] = {}
        self._inflight_tokens: dict[asyncio.Task[Any], str] = {}
        self._unacknowledged_mutations: dict[str, dict[str, Any]] = {}
        self._known_order_ids: set[str] = set()
        self._known_client_order_ids: set[str] = set()
        self._broker_mutation_attempted: bool = False

    async def get_session_calendar(self, session_date: date) -> tuple[time, time] | None | str:
        """Query Alpaca trading calendar for session_date; returns (open, close), None (holiday), or 'unavailable'."""
        if session_date in self._calendar_cache:
            return self._calendar_cache[session_date]
        if not hasattr(self.trading_client, "get_calendar"):
            return "unavailable"
        try:
            days = await self._call_with_retry(
                "get_calendar",
                self.trading_client.get_calendar,
                GetCalendarRequest(start=session_date, end=session_date),
            )
            for cal in days or []:
                if getattr(cal, "date", None) != session_date:
                    continue
                raw_open = getattr(cal, "open", None)
                raw_close = getattr(cal, "close", None)
                open_t = (
                    raw_open.timetz().replace(tzinfo=None)
                    if isinstance(raw_open, datetime)
                    else raw_open
                )
                close_t = (
                    raw_close.timetz().replace(tzinfo=None)
                    if isinstance(raw_close, datetime)
                    else raw_close
                )
                if isinstance(open_t, time) and isinstance(close_t, time):
                    self._calendar_cache[session_date] = (open_t, close_t)
                    return open_t, close_t
            self._calendar_cache[session_date] = None
            return None
        except Exception as exc:
            logger.warning("Failed to fetch exchange calendar for %s: %s", session_date.isoformat(), exc)
            return "unavailable"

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

    async def refresh_contract_cache(
        self,
        session_date: date,
        spot_price: float,
    ) -> list[OptionContractCandidate]:
        """Query TradingClient.get_option_contracts and cache contracts for session_date."""
        opt_cfg = self.config.options
        symbol = self.config.broker.symbol
        range_pct = opt_cfg.strike_search_range_pct
        strike_gte = str(round(spot_price * (1.0 - range_pct), 2))
        strike_lte = str(round(spot_price * (1.0 + range_pct), 2))
        max_exp = session_date + timedelta(days=5)

        collected: list[OptionContractCandidate] = []
        page_token: str | None = None

        for _ in range(10):
            req = GetOptionContractsRequest(
                underlying_symbols=[symbol],
                status=AssetStatus.ACTIVE,
                expiration_date_gte=session_date,
                expiration_date_lte=max_exp,
                strike_price_gte=strike_gte,
                strike_price_lte=strike_lte,
                limit=1000,
                page_token=page_token,
            )
            resp = await self._call_with_retry(
                "get_option_contracts",
                self.trading_client.get_option_contracts,
                req,
            )
            contracts = getattr(resp, "option_contracts", None) or []
            for c in contracts:
                if not getattr(c, "tradable", True):
                    continue
                raw_type = getattr(c, "type", None)
                if raw_type == ContractType.CALL or str(raw_type).lower() == "call":
                    side_type = OptionSideType.CALL
                elif raw_type == ContractType.PUT or str(raw_type).lower() == "put":
                    side_type = OptionSideType.PUT
                else:
                    continue

                exp_date = c.expiration_date
                dte = (exp_date - session_date).days
                if dte < 0:
                    continue

                underlying_sym = str(getattr(c, "underlying_symbol", symbol)).upper()
                self._symbol_to_underlying[str(c.symbol).upper()] = underlying_sym

                collected.append(
                    OptionContractCandidate(
                        symbol=c.symbol,
                        underlying_symbol=underlying_sym,
                        contract_type=side_type,
                        strike_price=float(c.strike_price),
                        expiration_date=exp_date,
                        open_interest=_safe_int(getattr(c, "open_interest", None), 0),
                        dte=dte,
                    )
                )

            page_token = getattr(resp, "next_page_token", None)
            if not page_token:
                break

        self._contract_cache_date = session_date
        self._cached_contracts = collected
        self._cache_strike_min = spot_price * (1.0 - range_pct)
        self._cache_strike_max = spot_price * (1.0 + range_pct)
        logger.info(
            "Cached %d tradable %s option contracts for %s (spot=%.2f, strikes=[%.2f, %.2f]).",
            len(collected),
            symbol,
            session_date,
            spot_price,
            self._cache_strike_min,
            self._cache_strike_max,
        )
        return list(collected)

    def cache_covers_spot(self, session_date: date, spot_price: float) -> bool:
        """Return True when the daily contract cache covers spot_price with strike margin."""
        if self._contract_cache_date != session_date or not self._cached_contracts:
            return False
        if self._cache_strike_min is None or self._cache_strike_max is None:
            return False
        margin = spot_price * self.config.options.strike_search_range_pct * 0.25
        return (self._cache_strike_min + margin) <= spot_price <= (self._cache_strike_max - margin)

    def _filter_and_rank_candidates(
        self,
        contracts: list[OptionContractCandidate],
        contract_type: OptionSideType,
        spot_price: float,
        session_date: date,
        *,
        effective_dte: int | None = None,
    ) -> list[OptionContractCandidate]:
        opt_cfg = self.config.options
        target_dte = opt_cfg.target_dte if effective_dte is None else effective_dte
        typed = [
            c
            for c in contracts
            if c.contract_type == contract_type and c.open_interest >= opt_cfg.min_open_interest
        ]
        if not typed:
            return []

        if target_dte == 0:
            same_day = [c for c in typed if c.expiration_date == session_date]
            if same_day:
                chosen_exp = session_date
            elif opt_cfg.fallback_to_next_dte:
                future = sorted({c.expiration_date for c in typed if c.expiration_date > session_date})
                if not future:
                    return []
                chosen_exp = future[0]
            else:
                return []
        else:
            exact_one_dte = [c for c in typed if c.dte == 1]
            if exact_one_dte:
                chosen_exp = exact_one_dte[0].expiration_date
            elif opt_cfg.fallback_to_next_dte:
                future = sorted({c.expiration_date for c in typed if c.expiration_date > session_date})
                if not future:
                    return []
                chosen_exp = future[0]
            else:
                return []

        exp_filtered = [c for c in typed if c.expiration_date == chosen_exp]
        if not exp_filtered:
            return []

        if opt_cfg.strike_selection == "ATM":
            def atm_key(c: OptionContractCandidate) -> tuple[float, int, int]:
                is_itm = (
                    c.strike_price <= spot_price
                    if contract_type == OptionSideType.CALL
                    else c.strike_price >= spot_price
                )
                return (abs(c.strike_price - spot_price), 0 if is_itm else 1, -c.open_interest)

            return sorted(exp_filtered, key=atm_key)

        def itm_key(c: OptionContractCandidate) -> tuple[int, float, int]:
            is_strict_itm = (
                c.strike_price < spot_price
                if contract_type == OptionSideType.CALL
                else c.strike_price > spot_price
            )
            return (0 if is_strict_itm else 1, abs(c.strike_price - spot_price), -c.open_interest)

        return sorted(exp_filtered, key=itm_key)

    async def get_latest_quotes(
        self,
        symbols: list[str],
        *,
        deadline: float | None = None,
    ) -> dict[str, OptionQuote]:
        """Fetch top-of-book option quotes via OptionHistoricalDataClient."""
        if not symbols:
            return {}
        req = OptionLatestQuoteRequest(symbol_or_symbols=symbols)
        raw_quotes = await self._call_with_retry(
            "get_option_latest_quote",
            self.option_data_client.get_option_latest_quote,
            req,
            deadline=deadline,
        )
        parsed: dict[str, OptionQuote] = {}
        for sym, q in (raw_quotes or {}).items():
            parsed[sym] = OptionQuote(
                symbol=sym,
                bid_price=_safe_float(getattr(q, "bid_price", 0.0), 0.0),
                ask_price=_safe_float(getattr(q, "ask_price", 0.0), 0.0),
                bid_size=_safe_int(getattr(q, "bid_size", 0), 0),
                ask_size=_safe_int(getattr(q, "ask_size", 0), 0),
                timestamp=getattr(q, "timestamp", None),
            )
        return parsed

    async def get_option_snapshots(
        self,
        symbols: list[str],
        *,
        deadline: float | None = None,
    ) -> dict[str, OptionQuote]:
        """Fetch option snapshots (quote + Greeks + IV), falling back to latest quotes."""
        if not symbols:
            return {}
        snapshot_fn = getattr(self.option_data_client, "get_option_snapshot", None)
        if not callable(snapshot_fn):
            return await self.get_latest_quotes(symbols, deadline=deadline)

        req = OptionSnapshotRequest(symbol_or_symbols=symbols)
        try:
            raw_snaps = await self._call_with_retry(
                "get_option_snapshot",
                snapshot_fn,
                req,
                deadline=deadline,
            )
        except Exception as exc:
            logger.debug("get_option_snapshot failed (%s); falling back to latest quotes.", exc)
            return await self.get_latest_quotes(symbols, deadline=deadline)

        parsed: dict[str, OptionQuote] = {}
        for sym, snap in (raw_snaps or {}).items():
            q = getattr(snap, "latest_quote", None)
            if q is None:
                continue
            greeks = getattr(snap, "greeks", None)
            delta_raw = getattr(greeks, "delta", None) if greeks is not None else None
            gamma_raw = getattr(greeks, "gamma", None) if greeks is not None else None
            theta_raw = getattr(greeks, "theta", None) if greeks is not None else None
            iv_raw = getattr(snap, "implied_volatility", None)

            def _opt_finite(val: Any) -> float | None:
                if val is None:
                    return None
                f = _safe_float(val, float("nan"))
                return f if math.isfinite(f) else None

            parsed[sym] = OptionQuote(
                symbol=sym,
                bid_price=_safe_float(getattr(q, "bid_price", 0.0), 0.0),
                ask_price=_safe_float(getattr(q, "ask_price", 0.0), 0.0),
                bid_size=_safe_int(getattr(q, "bid_size", 0), 0),
                ask_size=_safe_int(getattr(q, "ask_size", 0), 0),
                timestamp=getattr(q, "timestamp", None),
                delta=_opt_finite(delta_raw),
                gamma=_opt_finite(gamma_raw),
                theta=_opt_finite(theta_raw),
                implied_volatility=_opt_finite(iv_raw),
            )
        if not parsed:
            return await self.get_latest_quotes(symbols, deadline=deadline)
        return parsed

    def _quote_passes_liquidity(
        self,
        quote: OptionQuote,
        *,
        now_et: datetime | None = None,
    ) -> bool:
        opt_cfg = self.config.options
        if not quote.is_valid:
            return False
        if now_et is not None and quote.timestamp is not None:
            age_seconds = (to_et(now_et) - quote.timestamp).total_seconds()
            if age_seconds > opt_cfg.max_quote_age_seconds:
                return False
        if opt_cfg.target_delta is not None and quote.delta is not None:
            abs_delta = abs(quote.delta)
            if abs_delta < opt_cfg.min_delta or abs_delta > opt_cfg.max_delta:
                return False
        mid = quote.mid_price
        if mid < opt_cfg.min_option_price or mid > opt_cfg.max_option_price:
            return False
        if quote.spread > opt_cfg.max_bid_ask_spread_abs:
            return False
        if quote.spread_pct > opt_cfg.max_bid_ask_spread_pct:
            return False
        return True

    async def select_contract(
        self,
        contract_type: OptionSideType,
        spot_price: float,
        session_date: date,
        *,
        now_et: datetime | None = None,
    ) -> tuple[OptionContractCandidate, OptionQuote] | None:
        """Select the most suitable liquid option contract and fetch its live snapshot/quote."""
        if not self.cache_covers_spot(session_date, spot_price):
            await self.refresh_contract_cache(session_date, spot_price)

        opt_cfg = self.config.options
        effective_dte = opt_cfg.target_dte
        if (
            effective_dte == 0
            and opt_cfg.roll_to_1dte_after_et is not None
            and now_et is not None
            and to_et(now_et).timetz().replace(tzinfo=None) >= opt_cfg.roll_to_1dte_after_et
        ):
            effective_dte = 1

        ranked = self._filter_and_rank_candidates(
            self._cached_contracts,
            contract_type,
            spot_price,
            session_date,
            effective_dte=effective_dte,
        )
        if not ranked:
            logger.warning(
                "No %s %s option contracts matched DTE=%s / OI>=%d filters.",
                self.config.broker.symbol,
                contract_type.value,
                effective_dte,
                opt_cfg.min_open_interest,
            )
            return None

        top_candidates = ranked[: opt_cfg.quote_candidate_count]
        quotes = await self.get_option_snapshots([c.symbol for c in top_candidates])

        passing: list[tuple[OptionContractCandidate, OptionQuote]] = []
        for candidate in top_candidates:
            quote = quotes.get(candidate.symbol)
            if quote is None:
                continue
            if self._quote_passes_liquidity(quote, now_et=now_et):
                passing.append((candidate, quote))
            else:
                logger.debug(
                    "Candidate %s rejected on quote: bid=%.2f ask=%.2f spread=%.2f (%.2f%%) delta=%s",
                    candidate.symbol,
                    quote.bid_price,
                    quote.ask_price,
                    quote.spread,
                    quote.spread_pct * 100.0,
                    quote.delta,
                )

        if passing:
            target_delta = opt_cfg.target_delta
            if target_delta is not None:
                with_delta = [pair for pair in passing if pair[1].delta is not None]
                if with_delta:
                    with_delta.sort(
                        key=lambda pair: (
                            abs(abs(pair[1].delta or 0.0) - target_delta),
                            pair[1].spread_pct,
                            -pair[0].open_interest,
                        )
                    )
                    return with_delta[0]
            return passing[0]

        logger.warning("No candidate %s contracts passed bid-ask/delta/staleness thresholds.", contract_type.value)
        return None

    async def _fetch_order_snapshot(
        self,
        order_id: str,
        *,
        deadline: float | None = None,
    ) -> Any:
        return await self._call_with_retry(
            "get_order_by_id",
            self.trading_client.get_order_by_id,
            order_id,
            deadline=deadline,
        )

    def _result_from_order(
        self,
        order_obj: Any,
        *,
        symbol: str,
        side: OrderSide,
        requested_qty: int,
        attempts: int,
        reason: str = "",
        unresolved: bool = False,
        order_chain: list[str] | tuple[str, ...] | None = None,
        position_entry_price: float | None = None,
        position_direction: int = 1,
    ) -> ExecutionResult:
        status = _normalize_order_status(getattr(order_obj, "status", "unknown"))
        filled_qty = _safe_int(getattr(order_obj, "filled_qty", 0), 0)
        avg_price = (
            _safe_float(order_obj.filled_avg_price)
            if getattr(order_obj, "filled_avg_price", None) is not None
            else None
        )
        order_id = str(order_obj.id) if getattr(order_obj, "id", None) is not None else None
        raw_filled_at = getattr(order_obj, "filled_at", None)
        filled_at = raw_filled_at if isinstance(raw_filled_at, datetime) else None
        is_filled = (status == OrderStatus.FILLED or filled_qty >= requested_qty) and not unresolved
        return ExecutionResult(
            success=is_filled,
            symbol=symbol,
            side=side.value,
            requested_qty=requested_qty,
            filled_qty=filled_qty,
            avg_fill_price=avg_price,
            order_id=order_id,
            status=status.value if isinstance(status, OrderStatus) else str(status),
            attempts=attempts,
            reason=reason,
            unresolved=unresolved,
            filled_at=filled_at,
            order_chain=tuple(order_chain or ()),
            position_entry_price=position_entry_price,
            position_direction=position_direction,
        )

    def _record_unresolved(
        self,
        order_key: str,
        *,
        symbol: str,
        side: OrderSide,
        requested_qty: int,
        attempts: int,
        status: str,
        reason: str,
        order_id: str | None = None,
        client_order_id: str | None = None,
        client_order_ids: list[str] | None = None,
        is_stop_out: bool = False,
        entry_price: float | None = None,
        direction: int = 1,
        order_chain: list[str] | None = None,
        is_exit: bool = False,
    ) -> ExecutionResult:
        if self.risk_manager is not None:
            self.risk_manager.register_unresolved_order(
                order_key,
                symbol=symbol,
                side=side.value,
                qty=requested_qty,
                client_order_id=client_order_id,
                client_order_ids=client_order_ids,
                order_id=order_id,
                is_stop_out=is_stop_out,
                entry_price=entry_price,
                direction=direction,
                order_chain=order_chain,
                is_exit=is_exit,
                clear_intent_key=client_order_id,
            )
        return ExecutionResult(
            success=False,
            symbol=symbol,
            side=side.value,
            requested_qty=requested_qty,
            filled_qty=0,
            avg_fill_price=None,
            order_id=order_id,
            status=status,
            attempts=attempts,
            reason=reason,
            unresolved=True,
            position_entry_price=entry_price,
            position_direction=direction,
        )

    async def _reconcile_order_chain(
        self,
        order_chain: list[str],
        latest_order: Any,
        *,
        symbol: str,
        side: OrderSide,
        requested_qty: int,
        attempts: int,
        deadline: float | None = None,
        position_entry_price: float | None = None,
        position_direction: int = 1,
    ) -> tuple[str | None, ExecutionResult | None]:
        """Reconcile fills across a replacement chain without double-counting.

        Returns ``(active_order_id_to_resume, None)`` if a predecessor is still working,
        ``(None, ExecutionResult)`` when predecessor fills must be aggregated, or ``(None, None)``.
        """
        if len(order_chain) <= 1:
            return None, None

        latest_filled = _safe_int(getattr(latest_order, "filled_qty", 0), 0)
        latest_avg = (
            _safe_float(latest_order.filled_avg_price)
            if getattr(latest_order, "filled_avg_price", None) is not None
            else None
        )
        latest_status = _normalize_order_status(getattr(latest_order, "status", "unknown"))

        # Check predecessors from newest to oldest.
        predecessors: list[Any] = []
        for pred_id in reversed(order_chain[:-1]):
            pred_order = await self._fetch_order_snapshot(pred_id, deadline=deadline)
            pred_status = _normalize_order_status(pred_order.status)
            if pred_status not in _TERMINAL_ORDER_STATUSES and latest_filled == 0:
                return pred_id, None
            predecessors.append(pred_order)

        total_filled = latest_filled
        weighted_notional = (
            latest_filled * latest_avg if (latest_filled > 0 and latest_avg is not None) else 0.0
        )
        priced_qty = latest_filled if (latest_filled > 0 and latest_avg is not None) else 0
        last_filled_order = latest_order if latest_filled > 0 else None

        for pred_order in predecessors:
            pf = _safe_int(getattr(pred_order, "filled_qty", 0), 0)
            if pf <= 0:
                continue
            total_filled += pf
            if last_filled_order is None:
                last_filled_order = pred_order
            pavg = (
                _safe_float(pred_order.filled_avg_price)
                if getattr(pred_order, "filled_avg_price", None) is not None
                else None
            )
            if pavg is not None:
                weighted_notional += pf * pavg
                priced_qty += pf

        if total_filled <= latest_filled:
            return None, None

        capped_filled = min(requested_qty, total_filled)
        avg_price = (
            (weighted_notional / priced_qty)
            if (total_filled > 0 and priced_qty >= total_filled)
            else None
        )
        rep_id = (
            str(last_filled_order.id)
            if last_filled_order is not None and getattr(last_filled_order, "id", None) is not None
            else order_chain[-1]
        )
        rep_status = (
            OrderStatus.FILLED.value
            if capped_filled >= requested_qty
            else (latest_status.value if isinstance(latest_status, OrderStatus) else str(latest_status))
        )
        raw_filled_at = (
            getattr(last_filled_order, "filled_at", None)
            if last_filled_order is not None
            else None
        )
        return None, ExecutionResult(
            success=(capped_filled >= requested_qty),
            symbol=symbol,
            side=side.value,
            requested_qty=requested_qty,
            filled_qty=capped_filled,
            avg_fill_price=avg_price,
            order_id=rep_id,
            status=rep_status,
            attempts=attempts,
            filled_at=raw_filled_at if isinstance(raw_filled_at, datetime) else None,
            order_chain=tuple(order_chain),
            position_entry_price=position_entry_price,
            position_direction=position_direction,
        )

    async def _cancel_and_await_terminal(
        self,
        order_id: str,
        *,
        symbol: str,
        side: OrderSide,
        requested_qty: int,
        attempts: int,
        order_chain: list[str],
        client_order_id: str | None = None,
        client_order_ids: list[str] | None = None,
        is_stop_out: bool = False,
        entry_price: float | None = None,
        direction: int = 1,
        cancel_deadline: float | None = None,
        is_exit: bool = False,
    ) -> ExecutionResult:
        """Cancel an open order and poll until terminal status or cancel_confirm_timeout."""
        loop = asyncio.get_running_loop()
        if cancel_deadline is None:
            cancel_deadline = loop.time() + self.config.options.cancel_confirm_timeout_seconds

        try:
            await self._call_with_retry(
                "cancel_order_by_id",
                self.trading_client.cancel_order_by_id,
                order_id,
                deadline=cancel_deadline,
                track_inflight=True,
            )
        except APIError as exc:
            logger.debug("cancel_order_by_id(%s) returned APIError: %s", order_id, exc)
        except Exception as exc:
            return self._record_unresolved(
                order_id,
                symbol=symbol,
                side=side,
                requested_qty=requested_qty,
                attempts=attempts,
                status="unresolved_cancel_error",
                reason=f"Cancel confirmation failed: {exc}",
                order_id=order_id,
                client_order_id=client_order_id,
                client_order_ids=client_order_ids,
                is_stop_out=is_stop_out,
                entry_price=entry_price,
                direction=direction,
                order_chain=order_chain,
                is_exit=is_exit,
            )

        poll_interval = self.config.options.poll_interval_seconds
        latest_order: Any = None
        while True:
            try:
                latest_order = await self._fetch_order_snapshot(order_id, deadline=cancel_deadline)
            except Exception as exc:
                return self._record_unresolved(
                    order_id,
                    symbol=symbol,
                    side=side,
                    requested_qty=requested_qty,
                    attempts=attempts,
                    status="unresolved_cancel_poll",
                    reason=f"Cancel polling failed: {exc}",
                    order_id=order_id,
                    client_order_id=client_order_id,
                    client_order_ids=client_order_ids,
                    is_stop_out=is_stop_out,
                    entry_price=entry_price,
                    direction=direction,
                    order_chain=order_chain,
                    is_exit=is_exit,
                )

            status = _normalize_order_status(latest_order.status)
            if status in _TERMINAL_ORDER_STATUSES:
                if status == OrderStatus.REPLACED:
                    next_id = getattr(latest_order, "replaced_by", None)
                    if next_id and str(next_id) not in order_chain:
                        next_id_str = str(next_id)
                        order_chain.append(next_id_str)
                        if cancel_deadline - loop.time() <= 0.0:
                            return self._record_unresolved(
                                next_id_str,
                                symbol=symbol,
                                side=side,
                                requested_qty=requested_qty,
                                attempts=attempts,
                                status="unresolved_replaced",
                                reason="Replacement successor still pending when cancel deadline expired",
                                order_id=next_id_str,
                                client_order_id=client_order_id,
                                is_stop_out=is_stop_out,
                                entry_price=entry_price,
                                direction=direction,
                                order_chain=order_chain,
                                is_exit=is_exit,
                            )
                        return await self._cancel_and_await_terminal(
                            next_id_str,
                            symbol=symbol,
                            side=side,
                            requested_qty=requested_qty,
                            attempts=attempts,
                            order_chain=order_chain,
                            client_order_id=client_order_id,
                            is_stop_out=is_stop_out,
                            entry_price=entry_price,
                            direction=direction,
                            cancel_deadline=cancel_deadline,
                            is_exit=is_exit,
                        )
                    return self._record_unresolved(
                        order_id,
                        symbol=symbol,
                        side=side,
                        requested_qty=requested_qty,
                        attempts=attempts,
                        status="unresolved_replaced",
                        reason="Order marked REPLACED without confirmable successor",
                        order_id=order_id,
                        client_order_id=client_order_id,
                        is_stop_out=is_stop_out,
                        entry_price=entry_price,
                        direction=direction,
                        order_chain=order_chain,
                        is_exit=is_exit,
                    )

                filled_qty = _safe_int(getattr(latest_order, "filled_qty", 0), 0)
                if len(order_chain) > 1:
                    try:
                        resume_id, chain_res = await self._reconcile_order_chain(
                            order_chain,
                            latest_order,
                            symbol=symbol,
                            side=side,
                            requested_qty=requested_qty,
                            attempts=attempts,
                            deadline=cancel_deadline,
                            position_entry_price=entry_price,
                            position_direction=direction,
                        )
                    except Exception as exc:
                        return self._record_unresolved(
                            order_id,
                            symbol=symbol,
                            side=side,
                            requested_qty=requested_qty,
                            attempts=attempts,
                            status="unresolved_chain_reconcile",
                            reason=f"Predecessor reconciliation failed: {exc}",
                            order_id=order_id,
                            client_order_id=client_order_id,
                            is_stop_out=is_stop_out,
                            entry_price=entry_price,
                            direction=direction,
                            order_chain=order_chain,
                            is_exit=is_exit,
                        )
                    if resume_id is not None:
                        if cancel_deadline - loop.time() <= 0.0:
                            return self._record_unresolved(
                                resume_id,
                                symbol=symbol,
                                side=side,
                                requested_qty=requested_qty,
                                attempts=attempts,
                                status="unresolved_predecessor",
                                reason="Predecessor order still active when cancel deadline expired",
                                order_id=resume_id,
                                client_order_id=client_order_id,
                                is_stop_out=is_stop_out,
                                entry_price=entry_price,
                                direction=direction,
                                order_chain=order_chain[: order_chain.index(resume_id) + 1],
                                is_exit=is_exit,
                            )
                        return await self._cancel_and_await_terminal(
                            resume_id,
                            symbol=symbol,
                            side=side,
                            requested_qty=requested_qty,
                            attempts=attempts,
                            order_chain=order_chain[: order_chain.index(resume_id) + 1],
                            client_order_id=client_order_id,
                            is_stop_out=is_stop_out,
                            entry_price=entry_price,
                            direction=direction,
                            cancel_deadline=cancel_deadline,
                            is_exit=is_exit,
                        )
                    if chain_res is not None:
                        return chain_res
                return self._result_from_order(
                    latest_order,
                    symbol=symbol,
                    side=side,
                    requested_qty=requested_qty,
                    attempts=attempts,
                    reason="Timed out waiting for full fill" if filled_qty < requested_qty else "",
                    order_chain=order_chain,
                    position_entry_price=entry_price,
                    position_direction=direction,
                )

            remaining = cancel_deadline - loop.time()
            if remaining <= 0.0:
                break
            await asyncio.sleep(min(poll_interval, remaining))

        status_str = (
            _normalize_order_status(getattr(latest_order, "status", "pending_cancel")).value
            if latest_order is not None
            and isinstance(_normalize_order_status(getattr(latest_order, "status", "pending_cancel")), OrderStatus)
            else str(getattr(latest_order, "status", "pending_cancel"))
        )
        return self._record_unresolved(
            order_id,
            symbol=symbol,
            side=side,
            requested_qty=requested_qty,
            attempts=attempts,
            status=status_str,
            reason="Order cancellation still pending; awaiting terminal broker status",
            order_id=order_id,
            client_order_id=client_order_id,
            is_stop_out=is_stop_out,
            entry_price=entry_price,
            direction=direction,
            order_chain=order_chain,
            is_exit=is_exit,
        )

    async def execute_limit_order(
        self,
        *,
        symbol: str,
        qty: int,
        side: OrderSide,
        initial_quote: OptionQuote | None = None,
        urgent: bool = False,
        max_notional_usd: float | None = None,
        should_abort: Callable[[], bool] | None = None,
        can_submit: Callable[[], bool] | None = None,
        abort_event: asyncio.Event | None = None,
        is_stop_out: bool = False,
        position_entry_price: float | None = None,
        position_direction: int = 1,
        is_exit: bool = False,
    ) -> ExecutionResult:
        """Submit a limit order at mid±offset and poll/replace until filled or exhausted.

        Never submits market orders. Uses a stable ``client_order_id``, disables blind
        POST retries, tracks replacement chains, caps repriced buys to ``max_notional_usd``,
        and waits for terminal cancellation status.
        """
        if qty <= 0:
            return ExecutionResult(
                success=False,
                symbol=symbol,
                side=side.value,
                requested_qty=qty,
                filled_qty=0,
                avg_fill_price=None,
                order_id=None,
                status="rejected_invalid_qty",
                attempts=0,
                reason="Quantity must be positive.",
            )

        opt_cfg = self.config.options
        quote = initial_quote
        if quote is None:
            try:
                quotes = await _await_or_abort(self.get_latest_quotes([symbol]), abort_event)
            except _AbortRequestedError:
                return ExecutionResult(
                    success=False,
                    symbol=symbol,
                    side=side.value,
                    requested_qty=qty,
                    filled_qty=0,
                    avg_fill_price=None,
                    order_id=None,
                    status="aborted_before_submit",
                    attempts=0,
                    reason="Execution aborted before initial quote completed.",
                    unresolved=False,
                    position_entry_price=position_entry_price,
                    position_direction=position_direction,
                )
            quote = quotes.get(symbol)
        if quote is None or not quote.is_valid:
            return ExecutionResult(
                success=False,
                symbol=symbol,
                side=side.value,
                requested_qty=qty,
                filled_qty=0,
                avg_fill_price=None,
                order_id=None,
                status="no_valid_quote",
                attempts=0,
                reason=f"No valid quote available for {symbol}.",
                position_entry_price=position_entry_price,
                position_direction=position_direction,
            )

        current_limit = compute_limit_price(
            quote,
            side,
            opt_cfg.slippage_offset,
            tick_size=opt_cfg.option_tick_size,
            aggressive=False,
        )
        target_qty = qty
        if side == OrderSide.BUY and max_notional_usd is not None:
            capped_qty = int(max_notional_usd // (current_limit * 100.0))
            if capped_qty < 1:
                return ExecutionResult(
                    success=False,
                    symbol=symbol,
                    side=side.value,
                    requested_qty=qty,
                    filled_qty=0,
                    avg_fill_price=None,
                    order_id=None,
                    status="rejected_notional_cap",
                    attempts=0,
                    reason=f"Initial limit ${current_limit * 100.0:.2f} exceeds cap ${max_notional_usd:.2f}.",
                    position_entry_price=position_entry_price,
                    position_direction=position_direction,
                )
            target_qty = min(target_qty, capped_qty)

        client_order_id = f"{self.config.broker.client_order_id_prefix}{uuid4().hex[:20]}"
        self._known_client_order_ids.add(client_order_id)
        try:
            result = await self._execute_limit_order_lifecycle(
                symbol=symbol,
                qty=qty,
                target_qty=target_qty,
                side=side,
                current_limit=current_limit,
                client_order_id=client_order_id,
                urgent=urgent,
                max_notional_usd=max_notional_usd,
                should_abort=should_abort,
                can_submit=can_submit,
                abort_event=abort_event,
                is_stop_out=is_stop_out,
                position_entry_price=position_entry_price,
                position_direction=position_direction,
                is_exit=is_exit,
            )
        except BaseException:
            # Preserve unacknowledged mutation identity when cancelled mid-lifecycle.
            raise
        result = dataclasses.replace(result, client_order_id=client_order_id)
        if client_order_id not in self._inflight_tokens.values():
            self._unacknowledged_mutations.pop(client_order_id, None)
            if (
                not result.unresolved
                and result.filled_qty <= 0
                and self.risk_manager is not None
                and hasattr(self.risk_manager, "clear_order_intent")
            ):
                try:
                    self.risk_manager.clear_order_intent(client_order_id)
                except Exception as exc:
                    logger.warning("Failed to clear settled order intent %s: %s", client_order_id, exc)
        else:
            entry = self._unacknowledged_mutations.get(client_order_id)
            if entry is not None:
                entry["lifecycle_returned"] = True
        return result

    async def _execute_limit_order_lifecycle(
        self,
        *,
        symbol: str,
        qty: int,
        target_qty: int,
        side: OrderSide,
        current_limit: float,
        client_order_id: str,
        urgent: bool,
        max_notional_usd: float | None,
        should_abort: Callable[[], bool] | None,
        can_submit: Callable[[], bool] | None,
        abort_event: asyncio.Event | None,
        is_stop_out: bool,
        position_entry_price: float | None,
        position_direction: int,
        is_exit: bool,
    ) -> ExecutionResult:
        opt_cfg = self.config.options
        order_req = LimitOrderRequest(
            symbol=symbol,
            qty=target_qty,
            side=side,
            time_in_force=TimeInForce.DAY,
            limit_price=current_limit,
            client_order_id=client_order_id,
        )

        def _can_submit_now() -> bool:
            if can_submit is not None and not can_submit():
                return False
            if should_abort is not None and should_abort():
                return False
            if abort_event is not None and abort_event.is_set():
                return False
            return True

        def _can_replace_now() -> bool:
            if should_abort is not None and should_abort():
                return False
            if abort_event is not None and abort_event.is_set():
                return False
            return True

        if not _can_submit_now():
            return ExecutionResult(
                success=False,
                symbol=symbol,
                side=side.value,
                requested_qty=target_qty,
                filled_qty=0,
                avg_fill_price=None,
                order_id=None,
                status="aborted_before_submit",
                attempts=0,
                reason="Initial pre-submit eligibility check returned False.",
                unresolved=False,
                position_entry_price=position_entry_price,
                position_direction=position_direction,
            )

        shared_entry = not self.config.broker.exclusive_target_control and not is_exit
        intent_persisted = False
        if self.risk_manager is not None and hasattr(self.risk_manager, "record_order_intent"):
            try:
                intent_persisted = bool(
                    self.risk_manager.record_order_intent(
                        client_order_id,
                        symbol=symbol,
                        side=side.value,
                        qty=target_qty,
                        client_order_id=client_order_id,
                        client_order_ids=[client_order_id],
                        is_stop_out=is_stop_out,
                        entry_price=position_entry_price,
                        direction=position_direction,
                        is_exit=is_exit,
                    )
                )
            except Exception as exc:
                logger.error("Failed to persist write-ahead order intent %s: %s", client_order_id, exc)
        if shared_entry and not intent_persisted:
            return ExecutionResult(
                success=False,
                symbol=symbol,
                side=side.value,
                requested_qty=target_qty,
                filled_qty=0,
                avg_fill_price=None,
                order_id=None,
                status="intent_persist_failed",
                attempts=0,
                reason="Shared-mode entry requires durable state persistence (RISK_STATE_FILE) before dispatch.",
                unresolved=False,
                position_entry_price=position_entry_price,
                position_direction=position_direction,
            )

        order: Any = None
        try:
            order = await self._call_with_retry(
                "submit_order",
                self.trading_client.submit_order,
                order_req,
                allow_retry=False,
                track_inflight=True,
                before_attempt=_can_submit_now,
                unacked_key=client_order_id,
                inflight_metadata={
                    "order_key": client_order_id,
                    "symbol": symbol,
                    "side": side.value,
                    "qty": target_qty,
                    "client_order_id": client_order_id,
                    "is_stop_out": is_stop_out,
                    "entry_price": position_entry_price,
                    "direction": position_direction,
                    "is_exit": is_exit,
                },
            )
        except _SubmissionAbortedError as abort_exc:
            return ExecutionResult(
                success=False,
                symbol=symbol,
                side=side.value,
                requested_qty=target_qty,
                filled_qty=0,
                avg_fill_price=None,
                order_id=None,
                status="aborted_before_submit",
                attempts=0,
                reason=str(abort_exc),
                unresolved=False,
                position_entry_price=position_entry_price,
                position_direction=position_direction,
            )
        except Exception as submit_exc:
            status_code = _extract_status_code(submit_exc) if isinstance(submit_exc, APIError) else None
            ambiguous = not isinstance(submit_exc, APIError) or status_code is None or status_code >= 500
            if ambiguous and hasattr(self.trading_client, "get_order_by_client_id"):
                try:
                    order = await self._call_with_retry(
                        "get_order_by_client_id",
                        self.trading_client.get_order_by_client_id,
                        client_order_id,
                    )
                except Exception as lookup_exc:
                    # Even a 404 immediately after an ambiguous POST timeout is not proof placement failed.
                    return self._record_unresolved(
                        client_order_id,
                        symbol=symbol,
                        side=side,
                        requested_qty=target_qty,
                        attempts=1,
                        status="unresolved_submit",
                        reason=f"Ambiguous submit ({submit_exc}); lookup result: {lookup_exc}",
                        client_order_id=client_order_id,
                        is_stop_out=is_stop_out,
                        entry_price=position_entry_price,
                        direction=position_direction,
                        is_exit=is_exit,
                    )
            else:
                if ambiguous:
                    return self._record_unresolved(
                        client_order_id,
                        symbol=symbol,
                        side=side,
                        requested_qty=target_qty,
                        attempts=1,
                        status="unresolved_submit",
                        reason=str(submit_exc),
                        client_order_id=client_order_id,
                        is_stop_out=is_stop_out,
                        entry_price=position_entry_price,
                        direction=position_direction,
                        is_exit=is_exit,
                    )
                return ExecutionResult(
                    success=False,
                    symbol=symbol,
                    side=side.value,
                    requested_qty=target_qty,
                    filled_qty=0,
                    avg_fill_price=None,
                    order_id=None,
                    status="submit_rejected",
                    attempts=1,
                    reason=str(submit_exc),
                    unresolved=False,
                )

        current_order_id = str(order.id)
        self._known_order_ids.add(current_order_id)
        order_chain: list[str] = [current_order_id]
        client_order_ids: list[str] = [client_order_id]
        if self.risk_manager is not None and hasattr(self.risk_manager, "record_order_intent"):
            try:
                self.risk_manager.record_order_intent(
                    client_order_id,
                    symbol=symbol,
                    side=side.value,
                    qty=target_qty,
                    client_order_id=client_order_id,
                    client_order_ids=client_order_ids,
                    order_id=current_order_id,
                    order_chain=order_chain,
                    is_stop_out=is_stop_out,
                    entry_price=position_entry_price,
                    direction=position_direction,
                    is_exit=is_exit,
                )
            except Exception as exc:
                logger.warning("Failed to update order intent %s with broker order_id %s: %s", client_order_id, current_order_id, exc)
        known_successors: dict[str, str] = {}
        attempts = 1
        max_attempts = 1 + opt_cfg.max_order_replaces
        loop = asyncio.get_running_loop()
        latest_order = order

        try:
            while True:
                deadline = loop.time() + opt_cfg.order_timeout_seconds

                try:
                    while True:
                        if (should_abort is not None and should_abort()) or (
                            abort_event is not None and abort_event.is_set()
                        ):
                            break
                        try:
                            latest_order = await _await_or_abort(
                                self._fetch_order_snapshot(current_order_id, deadline=deadline),
                                abort_event,
                            )
                        except TimeoutError:
                            break

                        status = _normalize_order_status(latest_order.status)
                        if status == OrderStatus.REPLACED:
                            next_id = getattr(latest_order, "replaced_by", None) or known_successors.get(
                                current_order_id
                            )
                            if next_id and str(next_id) not in order_chain:
                                current_order_id = str(next_id)
                                order_chain.append(current_order_id)
                                continue
                            return self._record_unresolved(
                                current_order_id,
                                symbol=symbol,
                                side=side,
                                requested_qty=target_qty,
                                attempts=attempts,
                                status="unresolved_replaced",
                                reason="Order marked REPLACED without confirmable successor",
                                order_id=current_order_id,
                                client_order_id=client_order_id,
                                is_stop_out=is_stop_out,
                                entry_price=position_entry_price,
                                direction=position_direction,
                                order_chain=order_chain,
                                is_exit=is_exit,
                            )

                        if status in _TERMINAL_ORDER_STATUSES:
                            if len(order_chain) > 1:
                                resume_id, chain_res = await self._reconcile_order_chain(
                                    order_chain,
                                    latest_order,
                                    symbol=symbol,
                                    side=side,
                                    requested_qty=target_qty,
                                    attempts=attempts,
                                    deadline=deadline,
                                    position_entry_price=position_entry_price,
                                    position_direction=position_direction,
                                )
                                if resume_id is not None:
                                    current_order_id = resume_id
                                    order_chain = order_chain[: order_chain.index(resume_id) + 1]
                                    continue
                                if chain_res is not None:
                                    return chain_res

                            return self._result_from_order(
                                latest_order,
                                symbol=symbol,
                                side=side,
                                requested_qty=target_qty,
                                attempts=attempts,
                                order_chain=order_chain,
                                position_entry_price=position_entry_price,
                                position_direction=position_direction,
                            )

                        remaining = deadline - loop.time()
                        if remaining <= 0.0:
                            break
                        await _await_or_abort(
                            asyncio.sleep(min(opt_cfg.poll_interval_seconds, remaining)),
                            abort_event,
                        )

                    if (
                        (should_abort is not None and should_abort())
                        or (abort_event is not None and abort_event.is_set())
                        or attempts >= max_attempts
                    ):
                        break

                    quote_deadline = loop.time() + opt_cfg.order_timeout_seconds
                    fresh_quotes = await _await_or_abort(
                        self.get_latest_quotes([symbol], deadline=quote_deadline),
                        abort_event,
                    )
                except _AbortRequestedError:
                    break

                fresh_quote = fresh_quotes.get(symbol)
                if fresh_quote is None or not fresh_quote.is_valid:
                    logger.warning(
                        "Stopping reprice for %s %s: refreshed quote is missing or invalid (%s).",
                        side.value,
                        symbol,
                        fresh_quote,
                    )
                    break

                step_offset = opt_cfg.slippage_offset * (attempts + 1)
                new_limit = compute_limit_price(
                    fresh_quote,
                    side,
                    step_offset,
                    tick_size=opt_cfg.option_tick_size,
                    aggressive=urgent,
                )

                new_qty = target_qty
                if side == OrderSide.BUY and max_notional_usd is not None:
                    already_filled = _safe_int(getattr(latest_order, "filled_qty", 0), 0)
                    already_avg = (
                        _safe_float(getattr(latest_order, "filled_avg_price", 0.0), 0.0)
                        or current_limit
                    )
                    already_cost = already_filled * already_avg * 100.0
                    remaining_budget = max_notional_usd - already_cost
                    max_additional = (
                        int(remaining_budget // (new_limit * 100.0)) if remaining_budget > 0.0 else 0
                    )
                    capped_total = already_filled + max_additional
                    if capped_total <= already_filled:
                        logger.info(
                            "Stopping reprice for %s %s: new limit %.2f exceeds max_notional_usd $%.2f",
                            side.value,
                            symbol,
                            new_limit,
                            max_notional_usd,
                        )
                        break
                    new_qty = min(target_qty, capped_total)

                if (should_abort is not None and should_abort()) or (
                    abort_event is not None and abort_event.is_set()
                ):
                    break

                replace_deadline = loop.time() + opt_cfg.order_timeout_seconds

                logger.info(
                    "Replacing %s %s x%d order %s -> new limit %.2f (attempt %d/%d)",
                    side.value,
                    symbol,
                    new_qty,
                    current_order_id,
                    new_limit,
                    attempts + 1,
                    max_attempts,
                )
                replace_client_order_id = (
                    f"{self.config.broker.client_order_id_prefix}{uuid4().hex[:20]}"
                )
                self._known_client_order_ids.add(replace_client_order_id)
                client_order_ids.append(replace_client_order_id)
                replace_persisted = False
                if self.risk_manager is not None and hasattr(self.risk_manager, "record_order_intent"):
                    try:
                        replace_persisted = bool(
                            self.risk_manager.record_order_intent(
                                client_order_id,
                                symbol=symbol,
                                side=side.value,
                                qty=new_qty,
                                client_order_id=client_order_id,
                                client_order_ids=list(client_order_ids),
                                order_id=current_order_id,
                                order_chain=list(order_chain),
                                is_stop_out=is_stop_out,
                                entry_price=position_entry_price,
                                direction=position_direction,
                                is_exit=is_exit,
                            )
                        )
                    except Exception as exc:
                        logger.error("Failed to persist replace intent %s: %s", replace_client_order_id, exc)
                if not replace_persisted and not self.config.broker.exclusive_target_control and not is_exit:
                    client_order_ids.pop()
                    break
                replace_req = (
                    ReplaceOrderRequest(
                        limit_price=new_limit,
                        qty=new_qty,
                        client_order_id=replace_client_order_id,
                    )
                    if new_qty != target_qty
                    else ReplaceOrderRequest(
                        limit_price=new_limit,
                        client_order_id=replace_client_order_id,
                    )
                )
                try:
                    replaced = await self._call_with_retry(
                        "replace_order_by_id",
                        self.trading_client.replace_order_by_id,
                        current_order_id,
                        replace_req,
                        allow_retry=False,
                        deadline=replace_deadline,
                        track_inflight=True,
                        before_attempt=_can_replace_now,
                        unacked_key=client_order_id,
                        inflight_metadata={
                            "order_key": current_order_id,
                            "symbol": symbol,
                            "side": side.value,
                            "qty": new_qty,
                            "client_order_id": client_order_id,
                            "client_order_ids": list(client_order_ids),
                            "order_id": current_order_id,
                            "is_stop_out": is_stop_out,
                            "entry_price": position_entry_price,
                            "direction": position_direction,
                            "order_chain": list(order_chain),
                            "is_exit": is_exit,
                        },
                    )
                    new_order_id = str(replaced.id)
                    self._known_order_ids.add(new_order_id)
                    known_successors[current_order_id] = new_order_id
                    current_order_id = new_order_id
                    order_chain.append(current_order_id)
                    if self.risk_manager is not None and hasattr(self.risk_manager, "record_order_intent"):
                        try:
                            self.risk_manager.record_order_intent(
                                client_order_id,
                                symbol=symbol,
                                side=side.value,
                                qty=new_qty,
                                client_order_id=client_order_id,
                                client_order_ids=list(client_order_ids),
                                order_id=current_order_id,
                                order_chain=list(order_chain),
                                is_stop_out=is_stop_out,
                                entry_price=position_entry_price,
                                direction=position_direction,
                                is_exit=is_exit,
                            )
                        except Exception as exc:
                            logger.warning("Failed to update order intent %s after replace %s: %s", client_order_id, current_order_id, exc)
                    current_limit = new_limit
                    target_qty = new_qty
                    latest_order = replaced
                    attempts += 1
                    unacked = self._unacknowledged_mutations.get(client_order_id)
                    if unacked is not None:
                        unacked["order_id"] = current_order_id
                        unacked["order_chain"] = list(order_chain)
                        unacked["client_order_ids"] = list(client_order_ids)
                        unacked["qty"] = target_qty
                except _SubmissionAbortedError:
                    break
                except APIError:
                    latest_order = await self._fetch_order_snapshot(
                        current_order_id,
                        deadline=replace_deadline,
                    )
                    status = _normalize_order_status(latest_order.status)
                    if status == OrderStatus.REPLACED:
                        next_id = getattr(latest_order, "replaced_by", None)
                        if next_id and str(next_id) not in order_chain:
                            current_order_id = str(next_id)
                            order_chain.append(current_order_id)
                            current_limit = new_limit
                            target_qty = new_qty
                            attempts += 1
                            latest_order = await self._fetch_order_snapshot(
                                current_order_id,
                                deadline=replace_deadline,
                            )
                            continue
                        return self._record_unresolved(
                            current_order_id,
                            symbol=symbol,
                            side=side,
                            requested_qty=target_qty,
                            attempts=attempts,
                            status="unresolved_replaced",
                            reason="Predecessor marked REPLACED without confirmable successor",
                            order_id=current_order_id,
                            client_order_id=client_order_id,
                            is_stop_out=is_stop_out,
                            entry_price=position_entry_price,
                            direction=position_direction,
                            order_chain=order_chain,
                            is_exit=is_exit,
                        )
                    if status in _TERMINAL_ORDER_STATUSES:
                        if len(order_chain) > 1:
                            resume_id, chain_res = await self._reconcile_order_chain(
                                order_chain,
                                latest_order,
                                symbol=symbol,
                                side=side,
                                requested_qty=target_qty,
                                attempts=attempts,
                                deadline=replace_deadline,
                                position_entry_price=position_entry_price,
                                position_direction=position_direction,
                            )
                            if resume_id is not None:
                                current_order_id = resume_id
                                order_chain = order_chain[: order_chain.index(resume_id) + 1]
                                continue
                            if chain_res is not None:
                                return chain_res
                        return self._result_from_order(
                            latest_order,
                            symbol=symbol,
                            side=side,
                            requested_qty=target_qty,
                            attempts=attempts,
                            order_chain=order_chain,
                            position_entry_price=position_entry_price,
                            position_direction=position_direction,
                        )
                    raise
        except Exception as exc:
            logger.error("Order lifecycle failed for %s (%s): %s", symbol, current_order_id, exc)
            return self._record_unresolved(
                current_order_id,
                symbol=symbol,
                side=side,
                requested_qty=target_qty,
                attempts=attempts,
                status="unresolved_poll_error",
                reason=str(exc),
                order_id=current_order_id,
                client_order_id=client_order_id,
                client_order_ids=client_order_ids,
                is_stop_out=is_stop_out,
                entry_price=position_entry_price,
                direction=position_direction,
                order_chain=order_chain,
                is_exit=is_exit,
            )

        return await self._cancel_and_await_terminal(
            current_order_id,
            symbol=symbol,
            side=side,
            requested_qty=target_qty,
            attempts=attempts,
            order_chain=order_chain,
            client_order_id=client_order_id,
            client_order_ids=client_order_ids,
            is_stop_out=is_stop_out,
            entry_price=position_entry_price,
            direction=position_direction,
            is_exit=is_exit,
        )

    async def resolve_underlying_symbol(
        self,
        symbol: str,
        *,
        deadline: float | None = None,
        raise_on_lookup_error: bool = False,
    ) -> str | None:
        """Resolve an option symbol's underlying equity ticker using broker metadata."""
        sym_upper = symbol.upper()
        if sym_upper in self._symbol_to_underlying:
            return self._symbol_to_underlying[sym_upper]

        if hasattr(self.trading_client, "get_option_contract"):
            try:
                contract = await self._call_with_retry(
                    "get_option_contract",
                    self.trading_client.get_option_contract,
                    sym_upper,
                    deadline=deadline,
                )
                underlying = getattr(contract, "underlying_symbol", None)
                if underlying:
                    underlying_upper = str(underlying).upper()
                    self._symbol_to_underlying[sym_upper] = underlying_upper
                    return underlying_upper
            except Exception as exc:
                if raise_on_lookup_error:
                    raise
                logger.debug("Option contract metadata lookup failed for %s: %s", sym_upper, exc)

        match = _OCC_OPTION_RE.match(sym_upper)
        if match:
            return match.group(1)
        return None

    async def is_target_option_position_async(
        self,
        pos: Any,
        *,
        deadline: float | None = None,
        fail_closed_on_error: bool = False,
    ) -> bool:
        """Return True iff position is an option whose underlying matches broker.symbol."""
        symbol = str(getattr(pos, "symbol", "")).upper()
        target_underlying = self.config.broker.symbol.upper()
        asset_class = getattr(pos, "asset_class", None)

        if asset_class is not None and asset_class != AssetClass.US_OPTION and str(asset_class).lower() != "us_option":
            return False

        pos_underlying = getattr(pos, "underlying_symbol", None)
        if pos_underlying:
            return str(pos_underlying).upper() == target_underlying

        resolved = await self.resolve_underlying_symbol(
            symbol,
            deadline=deadline,
            raise_on_lookup_error=fail_closed_on_error,
        )
        return resolved == target_underlying

    async def _list_all_open_orders(
        self,
        *,
        deadline: float | None = None,
    ) -> tuple[list[Any], bool]:
        """Paginate through all open orders without skipping identical timestamps."""
        all_orders: list[Any] = []
        seen_ids: set[str] = set()
        page_limit = 500

        use_raw_order_id_cursor = callable(getattr(self.trading_client, "get", None))
        if use_raw_order_id_cursor:
            after_order_id: str | None = None
            for _ in range(20):
                params: dict[str, Any] = {
                    "status": QueryOrderStatus.OPEN.value,
                    "limit": page_limit,
                    "direction": "asc",
                }
                if after_order_id is not None:
                    params["after_order_id"] = after_order_id
                page = await self._call_with_retry(
                    "get_orders",
                    self.trading_client.get,
                    "/orders",
                    params,
                    deadline=deadline,
                )
                raw_batch = list(page or [])
                if not raw_batch:
                    return all_orders, True
                last_id: str | None = None
                new_count = 0
                for raw_item in raw_batch:
                    if isinstance(raw_item, dict):
                        try:
                            o: Any = Order.model_validate(raw_item)
                        except Exception:
                            o = SimpleNamespace(**raw_item)
                    else:
                        o = raw_item
                    oid = str(getattr(o, "id", "") or "")
                    if oid:
                        last_id = oid
                        if oid not in seen_ids:
                            seen_ids.add(oid)
                            all_orders.append(o)
                            new_count += 1
                    else:
                        all_orders.append(o)
                        new_count += 1
                if len(raw_batch) < page_limit:
                    return all_orders, True
                if last_id is None or new_count == 0 or last_id == after_order_id:
                    return all_orders, False
                after_order_id = last_id
            return all_orders, False

        after_cursor: datetime | None = None
        for _ in range(20):
            req = GetOrdersRequest(
                status=QueryOrderStatus.OPEN,
                limit=page_limit,
                direction="asc",
                after=after_cursor,
            )
            page = await self._call_with_retry(
                "get_orders",
                self.trading_client.get_orders,
                req,
                deadline=deadline,
            )
            batch = list(page or [])
            if not batch:
                return all_orders, True

            newest_ts: datetime | None = None
            new_count = 0
            for o in batch:
                oid = str(getattr(o, "id", ""))
                if oid and oid not in seen_ids:
                    seen_ids.add(oid)
                    all_orders.append(o)
                    new_count += 1
                sub_ts = getattr(o, "submitted_at", None) or getattr(o, "created_at", None)
                if isinstance(sub_ts, datetime) and (newest_ts is None or sub_ts > newest_ts):
                    newest_ts = sub_ts

            if len(batch) < page_limit:
                return all_orders, True
            if newest_ts is None or new_count == 0:
                return all_orders, False
            next_cursor = newest_ts - timedelta(microseconds=1)
            if after_cursor is not None and next_cursor <= after_cursor:
                return all_orders, False
            after_cursor = next_cursor

        return all_orders, False

    def is_bot_owned_order(self, order: Any) -> bool:
        """Return True if an order belongs to this bot under current ownership rules."""
        if self.config.broker.exclusive_target_control:
            return True
        coid = str(getattr(order, "client_order_id", "") or "")
        oid = str(getattr(order, "id", "") or "")
        if oid and oid in self._known_order_ids:
            return True
        if coid and coid in self._known_client_order_ids:
            return True

        def _matches_record(info: dict[str, Any]) -> bool:
            if oid and (info.get("order_id") == oid or oid in (info.get("order_chain") or [])):
                return True
            cid = str(info.get("client_order_id") or "")
            cids = info.get("client_order_ids") or ()
            if (cid and cid == coid) or (coid and coid in cids):
                return True
            return False

        for info in self._unacknowledged_mutations.values():
            if _matches_record(info):
                return True
        if self.risk_manager is not None:
            for info in self.risk_manager.unresolved_orders.values():
                if _matches_record(info):
                    return True
            for info in getattr(self.risk_manager, "active_order_identities", {}).values():
                if _matches_record(info):
                    return True
        return False

    async def cancel_and_confirm_all_open_orders_detailed(
        self,
    ) -> tuple[bool, list[str], dict[str, str], dict[str, str]]:
        """Cancel all target open orders using complete pagination.

        Returns ``(confirmed, remaining_ids, remaining_order_symbols, remaining_order_sides)``.
        Refuses to call account-wide ``cancel_orders()`` when open-order listing is absent,
        never persists unrelated non-target orders on lookup errors, and never falls back to a
        stale completed poll after a later poll fails or times out.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.config.options.cancel_confirm_timeout_seconds

        if not hasattr(self.trading_client, "get_orders") and not callable(
            getattr(self.trading_client, "get", None)
        ):
            logger.error(
                "Trading client lacks get_orders()/get(); refusing unsafe account-wide cancel_orders()."
            )
            return False, [], {}, {}

        order_ids_to_verify: list[str] = []
        failed_ids: set[str] = set()
        try:
            open_orders, scan_complete = await self._list_all_open_orders(deadline=deadline)
        except Exception as exc:
            logger.error("Initial open-order listing failed during cancellation: %s", exc)
            return False, [], {}, {}
        if not scan_complete:
            logger.error("Open-order scan incomplete; refusing to assume all target orders cancelled.")
            return False, [], {}, {}

        target_open: list[Any] = []
        try:
            for o in open_orders:
                if await self.is_target_option_position_async(
                    o,
                    deadline=deadline,
                    fail_closed_on_error=True,
                ) and self.is_bot_owned_order(o):
                    target_open.append(o)
        except Exception as exc:
            logger.error("Order scope classification failed within cancellation deadline: %s", exc)
            return False, [], {}, {}

        if not target_open:
            return True, [], {}, {}

        for o in target_open:
            oid = str(getattr(o, "id", ""))
            if not oid:
                continue
            order_ids_to_verify.append(oid)
            try:
                await self._call_with_retry(
                    "cancel_order_by_id",
                    self.trading_client.cancel_order_by_id,
                    oid,
                    deadline=deadline,
                    track_inflight=True,
                )
            except APIError as exc:
                if _extract_status_code(exc) not in {404, 422}:
                    failed_ids.add(oid)
            except Exception:
                failed_ids.add(oid)

        poll_interval = self.config.options.poll_interval_seconds
        remaining_open: list[str] = []
        remaining_order_symbols: dict[str, str] = {}
        remaining_order_sides: dict[str, str] = {}

        while True:
            remaining_open = []
            remaining_order_symbols = {}
            remaining_order_sides = {}
            try:
                open_orders, scan_complete = await self._list_all_open_orders(deadline=deadline)
                if not scan_complete:
                    return False, [], {}, {}
                for o in open_orders:
                    if await self.is_target_option_position_async(
                        o,
                        deadline=deadline,
                        fail_closed_on_error=True,
                    ) and self.is_bot_owned_order(o):
                        oid = str(getattr(o, "id", ""))
                        sym = str(getattr(o, "symbol", "")).upper()
                        raw_side = getattr(o, "side", None)
                        side_norm = (
                            raw_side.value.lower()
                            if isinstance(raw_side, OrderSide)
                            else (str(raw_side).lower() if raw_side is not None else "unknown")
                        )
                        if side_norm not in {"buy", "sell"}:
                            side_norm = "unknown"
                        if oid and oid not in remaining_open:
                            remaining_open.append(oid)
                        if oid and sym:
                            remaining_order_symbols[oid] = sym
                        if oid:
                            remaining_order_sides[oid] = side_norm
            except Exception as exc:
                logger.warning("Failed to list or classify open orders during cancel confirmation: %s", exc)
                return False, [], {}, {}

            if not remaining_open:
                return True, [], {}, {}

            left = deadline - loop.time()
            if left <= poll_interval + 0.03:
                # Return this fresh, complete poll result before sleeping past deadline.
                return False, remaining_open, remaining_order_symbols, remaining_order_sides
            await asyncio.sleep(poll_interval)

    async def cancel_and_confirm_all_open_orders(self) -> tuple[bool, list[str]]:
        """Cancel target open orders and confirm terminal cancellation."""
        confirmed, remaining_ids, _, _ = await self.cancel_and_confirm_all_open_orders_detailed()
        return confirmed, remaining_ids

    async def flatten_all_positions(self) -> tuple[bool, list[ExecutionResult]]:
        """Cancel target open orders and exit target option positions using limit orders only."""
        confirmed_cancelled, remaining_ids, remaining_order_symbols, remaining_order_sides = (
            await self.cancel_and_confirm_all_open_orders_detailed()
        )
        all_flat = confirmed_cancelled
        if not confirmed_cancelled:
            logger.error("Open orders remained uncanceled or scan was incomplete during flatten: %s", remaining_ids)
            has_unscoped = (not remaining_ids) or any(
                not remaining_order_symbols.get(oid) for oid in remaining_ids
            )
            if self.risk_manager is not None:
                for oid in remaining_ids:
                    scoped_sym = remaining_order_symbols.get(oid)
                    if scoped_sym:
                        self.risk_manager.register_unresolved_order(
                            oid,
                            symbol=scoped_sym,
                            side=remaining_order_sides.get(oid, "unknown"),
                            qty=0,
                            order_id=oid,
                            unscoped=False,
                        )
            if has_unscoped:
                # Scan incomplete or unscoped open orders remain; fail closed without persisting unrelated blockers.
                return False, []

        unconfirmed_symbols = {sym.upper() for sym in remaining_order_symbols.values() if sym}

        positions = await self._call_with_retry(
            "get_all_positions",
            self.trading_client.get_all_positions,
        )

        target_positions = []
        for pos in positions or []:
            if await self.is_target_option_position_async(pos):
                sym_upper = str(getattr(pos, "symbol", "")).upper()
                if (
                    not self.config.broker.exclusive_target_control
                    and self.risk_manager is not None
                    and not self.risk_manager.is_owned_position(sym_upper)
                ):
                    continue
                target_positions.append(pos)

        if not target_positions:
            return all_flat, []

        results: list[ExecutionResult] = []
        for pos in target_positions:
            qty_raw = _safe_int(getattr(pos, "qty", 0), 0)
            if qty_raw == 0:
                continue
            sym = str(pos.symbol)
            if sym.upper() in unconfirmed_symbols or (
                self.risk_manager is not None
                and self.risk_manager.has_unresolved_order_for_symbol(
                    sym,
                    include_accounting_only=False,
                )
            ):
                logger.warning(
                    "Skipping duplicate flatten close for %s while cancellation/unresolved order is pending.",
                    sym,
                )
                all_flat = False
                continue

            close_qty = abs(qty_raw)
            side = OrderSide.SELL if qty_raw > 0 else OrderSide.BUY
            entry_px = _safe_float(getattr(pos, "avg_entry_price", 0.0), 0.0) or None
            direction = 1 if qty_raw > 0 else -1
            if not self.config.broker.exclusive_target_control and self.risk_manager is not None:
                owned_qty = self.risk_manager.owned_position_qty(sym)
                if owned_qty <= 0 or direction < 0:
                    logger.error(
                        "Refusing automated flatten close for %s on shared account: bot-owned qty=%d (broker qty=%d).",
                        sym,
                        owned_qty,
                        qty_raw,
                    )
                    all_flat = False
                    continue
                if abs(qty_raw) > owned_qty:
                    tracked = self.risk_manager.open_positions.get(sym)
                    entry_px = (
                        tracked.entry_price
                        if tracked is not None and tracked.entry_price > 0.0
                        else self.risk_manager.get_owned_entry_price(sym)
                    )
                close_qty = min(abs(qty_raw), owned_qty)

            try:
                res = await self.execute_limit_order(
                    symbol=sym,
                    qty=close_qty,
                    side=side,
                    urgent=True,
                    position_entry_price=entry_px,
                    position_direction=direction,
                    is_exit=True,
                )
                results.append(res)
                if res.filled_qty < close_qty or res.unresolved:
                    all_flat = False
            except Exception as exc:
                logger.error("Flatten exit failed for %s: %s", sym, exc)
                all_flat = False
                results.append(
                    ExecutionResult(
                        success=False,
                        symbol=sym,
                        side=side.value,
                        requested_qty=close_qty,
                        filled_qty=0,
                        avg_fill_price=None,
                        order_id=None,
                        status="flatten_error",
                        attempts=1,
                        reason=str(exc),
                        unresolved=True,
                    )
                )

        return all_flat, results

    async def reconcile_unresolved_orders(
        self,
        *,
        now_et: datetime | None = None,
    ) -> list[tuple[str, ExecutionResult | None, dict[str, Any]]]:
        """Inspect unresolved orders against broker state without prematurely clearing keys.

        Returns ``[(order_key, terminal_result_or_none, metadata_dict), ...]``.
        Callers must invoke ``risk_manager.clear_unresolved_order(order_key)`` only
        after durably booking any realized PnL/position updates.
        """
        if self.risk_manager is None:
            return []

        self.handoff_completed_unacknowledged_mutations()
        if hasattr(self.risk_manager, "active_order_identities"):
            active_tokens = set(self._inflight_tokens.values())
            for intent_key, intent_meta in list(self.risk_manager.active_order_identities.items()):
                if intent_key in active_tokens:
                    continue
                if self._handoff_mutation_to_risk_manager(dict(intent_meta)):
                    try:
                        self.risk_manager.clear_order_intent(intent_key)
                    except Exception as exc:
                        logger.warning("Failed to clear promoted order intent %s: %s", intent_key, exc)

        if not self.risk_manager.unresolved_orders:
            return []

        from .models import ET_TZ, to_et

        curr_et = to_et(now_et) if now_et is not None else datetime.now(ET_TZ)
        reconciled: list[tuple[str, ExecutionResult | None, dict[str, Any]]] = []

        for key, info in list(self.risk_manager.unresolved_orders.items()):
            order_id = info.get("order_id")
            client_order_id = info.get("client_order_id")
            fallback_symbol = str(info.get("symbol", self.config.broker.symbol))
            fallback_side_raw = str(info.get("side", "unknown")).lower()
            fallback_qty = int(info.get("qty", 0))
            chain_ids: list[str] = list(info.get("order_chain") or [])
            if order_id and order_id not in chain_ids:
                chain_ids.append(order_id)

            try:
                if order_id:
                    order_obj = await self._fetch_order_snapshot(order_id)
                elif client_order_id and hasattr(self.trading_client, "get_order_by_client_id"):
                    order_obj = await self._call_with_retry(
                        "get_order_by_client_id",
                        self.trading_client.get_order_by_client_id,
                        client_order_id,
                    )
                else:
                    continue
            except APIError as exc:
                if _extract_status_code(exc) == 404:
                    created_raw = info.get("created_at")
                    age_ok = False
                    if created_raw:
                        try:
                            age_ok = (curr_et - to_et(datetime.fromisoformat(created_raw))).total_seconds() >= 30.0
                        except Exception:
                            age_ok = False
                    if age_ok:
                        # Also confirm absent across all known chain IDs before clearing.
                        still_open = False
                        if not hasattr(self.trading_client, "get_orders") and not callable(
                            getattr(self.trading_client, "get", None)
                        ):
                            still_open = True
                        else:
                            known_ids = {str(cid) for cid in chain_ids if cid}
                            if order_id:
                                known_ids.add(str(order_id))
                            known_coids = {str(c) for c in (info.get("client_order_ids") or []) if c}
                            if client_order_id:
                                known_coids.add(str(client_order_id))
                            try:
                                open_orders, scan_ok = await self._list_all_open_orders()
                                if not scan_ok:
                                    still_open = True
                                else:
                                    for o in open_orders:
                                        o_id = str(getattr(o, "id", "") or "")
                                        o_coid = getattr(o, "client_order_id", None)
                                        if (o_coid and str(o_coid) in known_coids) or (
                                            o_id and o_id in known_ids
                                        ):
                                            still_open = True
                                            break
                            except Exception:
                                still_open = True
                        if not still_open:
                            reconciled.append((key, None, info))
                continue
            except Exception as exc:
                logger.warning("Reconciliation lookup failed for %s: %s", key, exc)
                continue

            # Follow replacement successors (replaced_by) before considering the chain settled.
            curr_obj = order_obj
            curr_status = _normalize_order_status(curr_obj.status)
            visited: set[str] = {str(getattr(curr_obj, "id", ""))}
            still_working = False
            aggregated_orders: list[Any] = [curr_obj]

            while curr_status == OrderStatus.REPLACED:
                next_id = getattr(curr_obj, "replaced_by", None)
                if not next_id:
                    curr_id_str = str(getattr(curr_obj, "id", ""))
                    if curr_id_str in chain_ids:
                        idx = chain_ids.index(curr_id_str)
                        if idx + 1 < len(chain_ids):
                            next_id = chain_ids[idx + 1]
                if not next_id:
                    still_working = True
                    break
                next_id_str = str(next_id)
                if next_id_str in visited:
                    still_working = True
                    break
                visited.add(next_id_str)
                try:
                    curr_obj = await self._fetch_order_snapshot(next_id_str)
                    aggregated_orders.append(curr_obj)
                    curr_status = _normalize_order_status(curr_obj.status)
                    if next_id_str not in chain_ids:
                        chain_ids.append(next_id_str)
                except Exception as exc:
                    logger.warning("Failed following replacement successor %s: %s", next_id_str, exc)
                    still_working = True
                    break

            if still_working or curr_status == OrderStatus.REPLACED or curr_status not in _TERMINAL_ORDER_STATUSES:
                # Persist newly discovered successor ID/chain so future restarts track it directly.
                latest_id = str(getattr(curr_obj, "id", order_id or ""))
                if latest_id and latest_id != order_id:
                    self.risk_manager.register_unresolved_order(
                        key,
                        symbol=str(getattr(curr_obj, "symbol", None) or fallback_symbol),
                        side=fallback_side_raw,
                        qty=fallback_qty,
                        client_order_id=client_order_id,
                        order_id=latest_id,
                        is_stop_out=bool(info.get("is_stop_out", False)),
                        entry_price=info.get("entry_price"),
                        direction=int(info.get("direction", 1)),
                        order_chain=chain_ids,
                        is_exit=bool(info.get("is_exit", False)),
                    )
                continue

            # Also pull any earlier chain orders not yet in aggregated_orders.
            seen_agg_ids = {str(getattr(o, "id", "")) for o in aggregated_orders if getattr(o, "id", None)}
            for cid in chain_ids:
                if cid in seen_agg_ids:
                    continue
                try:
                    prev_obj = await self._fetch_order_snapshot(cid)
                    if _normalize_order_status(prev_obj.status) not in _TERMINAL_ORDER_STATUSES:
                        still_working = True
                        break
                    aggregated_orders.append(prev_obj)
                    seen_agg_ids.add(cid)
                except Exception:
                    still_working = True
                    break

            if still_working:
                continue

            order_symbol = str(getattr(curr_obj, "symbol", None) or fallback_symbol)
            raw_side = getattr(curr_obj, "side", None)
            side_str = (
                raw_side.value.lower()
                if isinstance(raw_side, OrderSide)
                else (str(raw_side).lower() if raw_side is not None else fallback_side_raw)
            )
            if side_str == "sell":
                resolved_side = OrderSide.SELL
            elif side_str == "buy":
                resolved_side = OrderSide.BUY
            else:
                logger.warning(
                    "Clearing terminal reconciled order %s with unknown side without mutating positions.",
                    key,
                )
                reconciled.append((key, None, info))
                continue

            req_qty = _safe_int(getattr(curr_obj, "qty", None), fallback_qty)
            total_filled = 0
            weighted_notional = 0.0
            priced_qty = 0
            latest_fill_time: datetime | None = None
            for obj in aggregated_orders:
                f = _safe_int(getattr(obj, "filled_qty", 0), 0)
                if f <= 0:
                    continue
                total_filled += f
                p = (
                    _safe_float(obj.filled_avg_price)
                    if getattr(obj, "filled_avg_price", None) is not None
                    else None
                )
                if p is not None:
                    weighted_notional += f * p
                    priced_qty += f
                ft = getattr(obj, "filled_at", None)
                if isinstance(ft, datetime) and (latest_fill_time is None or ft > latest_fill_time):
                    latest_fill_time = ft

            capped_filled = min(req_qty, total_filled) if req_qty > 0 else total_filled
            avg_px = (
                (weighted_notional / priced_qty)
                if (total_filled > 0 and priced_qty >= total_filled)
                else None
            )
            latest_id = str(getattr(curr_obj, "id", order_id or ""))
            if avg_px is None and capped_filled > 0 and (
                chain_ids != list(info.get("order_chain") or []) or (latest_id and latest_id != order_id)
            ):
                self.risk_manager.register_unresolved_order(
                    key,
                    symbol=order_symbol,
                    side=fallback_side_raw,
                    qty=fallback_qty,
                    client_order_id=client_order_id,
                    order_id=latest_id or order_id,
                    is_stop_out=bool(info.get("is_stop_out", False)),
                    entry_price=info.get("entry_price"),
                    direction=int(info.get("direction", 1)),
                    order_chain=chain_ids,
                    is_exit=bool(info.get("is_exit", False)),
                )
            rep_status = (
                OrderStatus.FILLED.value
                if (req_qty > 0 and capped_filled >= req_qty)
                else (curr_status.value if isinstance(curr_status, OrderStatus) else str(curr_status))
            )
            res = ExecutionResult(
                success=(req_qty > 0 and capped_filled >= req_qty) or curr_status == OrderStatus.FILLED,
                symbol=order_symbol,
                side=resolved_side.value,
                requested_qty=req_qty,
                filled_qty=capped_filled,
                avg_fill_price=avg_px,
                order_id=latest_id,
                status=rep_status,
                attempts=1,
                filled_at=latest_fill_time,
                order_chain=tuple(chain_ids),
            )
            reconciled.append((key, res, info))
        return reconciled

    async def cancel_all_open_orders(self) -> bool:
        """Cancel all target open orders and confirm terminal cancellation."""
        confirmed, _ = await self.cancel_and_confirm_all_open_orders()
        return confirmed
