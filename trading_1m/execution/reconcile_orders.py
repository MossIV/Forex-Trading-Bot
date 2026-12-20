"""Unresolved broker order reconciliation across replacement chains."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import Any

from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderSide, OrderStatus

from ..models import ET_TZ, ExecutionResult, to_et
from .transport import (
    _TERMINAL_ORDER_STATUSES,
    _extract_status_code,
    _normalize_order_status,
    _safe_float,
    _safe_int,
)

logger = logging.getLogger("trading_1m.options_executor")


class OrderReconcileMixin:
    """Mixin inspecting unresolved orders and replacement chains against broker state."""

    config: Any
    trading_client: Any
    risk_manager: Any
    _inflight_tokens: dict[asyncio.Task[Any], str]

    async def reconcile_unresolved_orders(
        self,
        *,
        now_et: datetime | None = None,
    ) -> list[tuple[str, ExecutionResult | None, dict[str, Any]]]:
        """Inspect unresolved orders against broker state without prematurely clearing keys."""
        if self.risk_manager is None:
            return []

        self.handoff_completed_unacknowledged_mutations()  # type: ignore[attr-defined]
        if hasattr(self.risk_manager, "active_order_identities"):
            active_tokens = set(self._inflight_tokens.values())
            for intent_key, intent_meta in list(self.risk_manager.active_order_identities.items()):
                if intent_key in active_tokens:
                    continue
                if self._handoff_mutation_to_risk_manager(dict(intent_meta)):  # type: ignore[attr-defined]
                    try:
                        self.risk_manager.clear_order_intent(intent_key)
                    except Exception as exc:
                        logger.warning("Failed to clear promoted order intent %s: %s", intent_key, exc)

        if not self.risk_manager.unresolved_orders:
            return []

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
                    order_obj = await self._fetch_order_snapshot(order_id)  # type: ignore[attr-defined]
                elif client_order_id and hasattr(self.trading_client, "get_order_by_client_id"):
                    order_obj = await self._call_with_retry(  # type: ignore[attr-defined]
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
                                open_orders, scan_ok = await self._list_all_open_orders()  # type: ignore[attr-defined]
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
                    curr_obj = await self._fetch_order_snapshot(next_id_str)  # type: ignore[attr-defined]
                    aggregated_orders.append(curr_obj)
                    curr_status = _normalize_order_status(curr_obj.status)
                    if next_id_str not in chain_ids:
                        chain_ids.append(next_id_str)
                except Exception as exc:
                    logger.warning("Failed following replacement successor %s: %s", next_id_str, exc)
                    still_working = True
                    break

            if still_working or curr_status == OrderStatus.REPLACED or curr_status not in _TERMINAL_ORDER_STATUSES:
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

            seen_agg_ids = {str(getattr(o, "id", "")) for o in aggregated_orders if getattr(o, "id", None)}
            for cid in chain_ids:
                if cid in seen_agg_ids:
                    continue
                try:
                    prev_obj = await self._fetch_order_snapshot(cid)  # type: ignore[attr-defined]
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
