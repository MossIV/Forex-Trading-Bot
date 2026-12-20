"""Limit-order submission, polling, and reprice-replace lifecycle loop."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any
from uuid import uuid4

from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderSide, OrderStatus, TimeInForce
from alpaca.trading.requests import LimitOrderRequest, ReplaceOrderRequest

from ..models import ExecutionResult
from .orders import compute_limit_price
from .transport import (
    _TERMINAL_ORDER_STATUSES,
    _AbortRequestedError,
    _SubmissionAbortedError,
    _await_or_abort,
    _extract_status_code,
    _normalize_order_status,
    _safe_float,
    _safe_int,
)

logger = logging.getLogger("trading_1m.options_executor")


class OrderLifecycleMixin:
    """Mixin implementing limit-order submission, polling, and replace loop."""

    config: Any
    trading_client: Any
    risk_manager: Any
    _known_order_ids: set[str]
    _known_client_order_ids: set[str]
    _unacknowledged_mutations: dict[str, dict[str, Any]]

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
            order = await self._call_with_retry(  # type: ignore[attr-defined]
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
                    order = await self._call_with_retry(  # type: ignore[attr-defined]
                        "get_order_by_client_id",
                        self.trading_client.get_order_by_client_id,
                        client_order_id,
                    )
                except Exception as lookup_exc:
                    return self._record_unresolved(  # type: ignore[attr-defined]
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
                    return self._record_unresolved(  # type: ignore[attr-defined]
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
                                self._fetch_order_snapshot(current_order_id, deadline=deadline),  # type: ignore[attr-defined]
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
                            return self._record_unresolved(  # type: ignore[attr-defined]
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
                                resume_id, chain_res = await self._reconcile_order_chain(  # type: ignore[attr-defined]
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

                            return self._result_from_order(  # type: ignore[attr-defined]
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
                        self.get_latest_quotes([symbol], deadline=quote_deadline),  # type: ignore[attr-defined]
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
                    replaced = await self._call_with_retry(  # type: ignore[attr-defined]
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
                    latest_order = await self._fetch_order_snapshot(  # type: ignore[attr-defined]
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
                            latest_order = await self._fetch_order_snapshot(  # type: ignore[attr-defined]
                                current_order_id,
                                deadline=replace_deadline,
                            )
                            continue
                        return self._record_unresolved(  # type: ignore[attr-defined]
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
                            resume_id, chain_res = await self._reconcile_order_chain(  # type: ignore[attr-defined]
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
                        return self._result_from_order(  # type: ignore[attr-defined]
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
            return self._record_unresolved(  # type: ignore[attr-defined]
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

        return await self._cancel_and_await_terminal(  # type: ignore[attr-defined]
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
