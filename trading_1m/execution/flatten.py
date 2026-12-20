"""Order scoping, open-order cancellation, and mandatory limit-only flatten."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
from types import SimpleNamespace
from typing import Any

from alpaca.common.exceptions import APIError
from alpaca.trading.enums import AssetClass, OrderSide, QueryOrderStatus
from alpaca.trading.models import Order
from alpaca.trading.requests import GetOrdersRequest

from ..models import ExecutionResult
from .transport import (
    _OCC_OPTION_RE,
    _extract_status_code,
    _safe_float,
    _safe_int,
)

logger = logging.getLogger("trading_1m.options_executor")


class FlattenMixin:
    """Mixin handling target scope checks, open-order cancellation, and 15:30 ET flatten."""

    config: Any
    trading_client: Any
    risk_manager: Any
    _symbol_to_underlying: dict[str, str]
    _known_order_ids: set[str]
    _known_client_order_ids: set[str]
    _unacknowledged_mutations: dict[str, dict[str, Any]]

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
                contract = await self._call_with_retry(  # type: ignore[attr-defined]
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
                page = await self._call_with_retry(  # type: ignore[attr-defined]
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
            page = await self._call_with_retry(  # type: ignore[attr-defined]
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
        """Cancel all target open orders using complete pagination."""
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
                await self._call_with_retry(  # type: ignore[attr-defined]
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
                return False, []

        unconfirmed_symbols = {sym.upper() for sym in remaining_order_symbols.values() if sym}

        positions = await self._call_with_retry(  # type: ignore[attr-defined]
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
                res = await self.execute_limit_order(  # type: ignore[attr-defined]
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

    async def cancel_all_open_orders(self) -> bool:
        """Cancel all target open orders and confirm terminal cancellation."""
        confirmed, _ = await self.cancel_and_confirm_all_open_orders()
        return confirmed
