"""Limit-price rounding, order chain reconciliation, cancel confirmation, and entrypoints."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import dataclasses
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import logging
from typing import Any
from uuid import uuid4

from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderSide, OrderStatus

from ..models import ExecutionResult, OptionQuote
from .transport import (
    _TERMINAL_ORDER_STATUSES,
    _AbortRequestedError,
    _await_or_abort,
    _normalize_order_status,
    _safe_float,
    _safe_int,
)

logger = logging.getLogger("trading_1m.options_executor")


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


class OrdersMixin:
    """Mixin for limit-order entrypoints, cancel confirmation, and chain aggregation."""

    config: Any
    trading_client: Any
    risk_manager: Any
    _known_client_order_ids: set[str]
    _inflight_tokens: dict[asyncio.Task[Any], str]
    _unacknowledged_mutations: dict[str, dict[str, Any]]

    async def _fetch_order_snapshot(
        self,
        order_id: str,
        *,
        deadline: float | None = None,
    ) -> Any:
        return await self._call_with_retry(  # type: ignore[attr-defined]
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
        """Reconcile fills across a replacement chain without double-counting."""
        if len(order_chain) <= 1:
            return None, None

        latest_filled = _safe_int(getattr(latest_order, "filled_qty", 0), 0)
        latest_avg = (
            _safe_float(latest_order.filled_avg_price)
            if getattr(latest_order, "filled_avg_price", None) is not None
            else None
        )
        latest_status = _normalize_order_status(getattr(latest_order, "status", "unknown"))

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
            await self._call_with_retry(  # type: ignore[attr-defined]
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
        """Submit a limit order at mid±offset and poll/replace until filled or exhausted."""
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
                quotes = await _await_or_abort(self.get_latest_quotes([symbol]), abort_event)  # type: ignore[attr-defined]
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
            result = await self._execute_limit_order_lifecycle(  # type: ignore[attr-defined]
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
