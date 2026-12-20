"""Write-ahead order intents, unresolved order aliases, and contract ownership state."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..models import ET_TZ, to_et


class OrdersStateMixin:
    """Tracks write-ahead order intents, unresolved orders, and bot-owned symbols."""

    def record_order_intent(
        self,
        key: str,
        *,
        symbol: str,
        side: str,
        qty: int,
        client_order_id: str | None = None,
        client_order_ids: list[str] | None = None,
        order_id: str | None = None,
        order_chain: list[str] | None = None,
        is_stop_out: bool = False,
        entry_price: float | None = None,
        direction: int = 1,
        is_exit: bool = False,
    ) -> bool:
        """Persist write-ahead order identity before broker dispatch for restart recovery.

        Returns True only when the identity was durably saved (False when no state file is configured).
        """
        existing = self._active_order_identities.get(key) or {}
        merged_chain: list[str] = []
        for oid in list(existing.get("order_chain") or []) + list(order_chain or []):
            if oid and oid not in merged_chain:
                merged_chain.append(oid)
        final_order_id = order_id if order_id is not None else existing.get("order_id")
        if final_order_id and final_order_id not in merged_chain:
            merged_chain.append(str(final_order_id))

        final_coid = client_order_id if client_order_id is not None else existing.get("client_order_id")
        merged_coids: list[str] = []
        for coid in (
            list(existing.get("client_order_ids") or [])
            + list(client_order_ids or [])
            + ([str(final_coid)] if final_coid else [])
        ):
            if coid and coid not in merged_coids:
                merged_coids.append(coid)

        self._active_order_identities[key] = {
            "order_key": key,
            "symbol": symbol,
            "side": str(side or "unknown").lower(),
            "qty": int(qty),
            "client_order_id": final_coid,
            "client_order_ids": merged_coids,
            "order_id": final_order_id,
            "order_chain": merged_chain,
            "is_stop_out": bool(is_stop_out or existing.get("is_stop_out", False)),
            "entry_price": entry_price if entry_price is not None else existing.get("entry_price"),
            "direction": int(direction),
            "is_exit": bool(is_exit or existing.get("is_exit", False)),
        }
        self._save_state()
        return self._state_path is not None

    def clear_order_intent(self, key: str) -> None:
        """Remove a settled order intent once no longer needed for recovery."""
        if key in self._active_order_identities:
            self._active_order_identities.pop(key, None)
            self._save_state()

    def _append_processed_key(self, order_key: str) -> None:
        if order_key in self._processed_reconciled_keys:
            self._processed_reconciled_keys.remove(order_key)
        self._processed_reconciled_keys.append(order_key)
        if len(self._processed_reconciled_keys) > 200:
            self._processed_reconciled_keys = self._processed_reconciled_keys[-200:]

    def _mark_order_key_processed(
        self,
        order_key: str | None,
        broker_order_ids: list[str] | tuple[str, ...] | None = None,
    ) -> bool:
        removed_any = False
        id_set = {str(bid) for bid in (broker_order_ids or ()) if bid}
        coid_set: set[str] = set()
        if order_key is not None:
            existing = self._unresolved_orders.pop(order_key, None)
            if existing is not None:
                removed_any = True
                if existing.get("order_id"):
                    id_set.add(str(existing["order_id"]))
                for cid in existing.get("order_chain") or []:
                    if cid:
                        id_set.add(str(cid))
                if existing.get("client_order_id"):
                    coid_set.add(str(existing["client_order_id"]))
                for coid in existing.get("client_order_ids") or []:
                    if coid:
                        coid_set.add(str(coid))
            else:
                coid_set.add(order_key)
            self._append_processed_key(order_key)

        for bid in sorted(id_set):
            if bid in self._processed_broker_order_ids:
                self._processed_broker_order_ids.remove(bid)
            self._processed_broker_order_ids.append(bid)
        if len(self._processed_broker_order_ids) > 500:
            self._processed_broker_order_ids = self._processed_broker_order_ids[-500:]

        for alias_key in list(self._unresolved_orders.keys()):
            rec = self._unresolved_orders[alias_key]
            rec_oid = str(rec.get("order_id") or "")
            rec_cid = str(rec.get("client_order_id") or "")
            rec_coids = {str(x) for x in (rec.get("client_order_ids") or []) if x}
            if rec_cid:
                rec_coids.add(rec_cid)
            rec_chain = {str(x) for x in (rec.get("order_chain") or []) if x}
            if (
                (id_set and (rec_oid in id_set or bool(rec_chain & id_set)))
                or (coid_set and bool(rec_coids & coid_set))
                or (order_key is not None and rec_cid == order_key)
            ):
                self._unresolved_orders.pop(alias_key, None)
                self._append_processed_key(alias_key)
                removed_any = True
        return removed_any

    def _find_alias_unresolved_key(
        self,
        order_key: str,
        *,
        client_order_id: str | None,
        client_order_ids: list[str] | None,
        order_id: str | None,
        order_chain: list[str] | None,
    ) -> str:
        if order_key in self._unresolved_orders:
            return order_key
        probe_ids: set[str] = {str(x) for x in (order_chain or []) if x}
        if order_id:
            probe_ids.add(str(order_id))
        probe_coids: set[str] = {str(x) for x in (client_order_ids or []) if x}
        if client_order_id:
            probe_coids.add(str(client_order_id))
        for existing_key, existing in self._unresolved_orders.items():
            ex_coids = {str(x) for x in (existing.get("client_order_ids") or []) if x}
            if existing.get("client_order_id"):
                ex_coids.add(str(existing["client_order_id"]))
            if probe_coids and ((probe_coids & ex_coids) or (existing_key in probe_coids)):
                return existing_key
            if order_id and existing_key == order_id:
                return existing_key
            ex_ids = {str(x) for x in (existing.get("order_chain") or []) if x}
            if existing.get("order_id"):
                ex_ids.add(str(existing["order_id"]))
            if probe_ids and (probe_ids & ex_ids):
                return existing_key
        return order_key

    def is_owned_position(self, symbol: str) -> bool:
        """Return True when symbol belongs to an open, persisted, or pending bot position."""
        sym_upper = symbol.upper()
        if sym_upper in self._owned_position_symbols:
            return True
        if sym_upper in {k.upper() for k in self._open_positions}:
            return True
        if sym_upper in {k.upper() for k in self._position_entry_times}:
            return True
        for info in self._unresolved_orders.values():
            if not bool(info.get("unscoped", False)) and str(info.get("symbol", "")).upper() == sym_upper:
                return True
        return False

    def owned_position_qty(self, symbol: str) -> int:
        """Return attributable bot-owned positive quantity for symbol (adjusted for pending-price fills)."""
        sym_upper = symbol.upper()
        base = self._owned_position_qtys.get(sym_upper)
        if base is None:
            for k, pos in self._open_positions.items():
                if k.upper() == sym_upper:
                    base = pos.qty
                    break
            else:
                base = 0
        delta = 0
        for key, info in self._unresolved_orders.items():
            if bool(info.get("qty_already_applied", False)):
                continue
            is_acct_only = bool(info.get("broker_final", False)) or str(key).startswith("pending-price-")
            if not is_acct_only or bool(info.get("unscoped", False)):
                continue
            if str(info.get("symbol", "")).upper() != sym_upper:
                continue
            q = int(info.get("qty", 0) or 0)
            if q <= 0:
                continue
            if bool(info.get("is_exit", False)) or str(info.get("side", "")).lower() == "sell":
                delta -= q
            elif str(info.get("side", "")).lower() == "buy":
                delta += q
        return max(0, base + delta)

    def get_owned_entry_price(self, symbol: str) -> float | None:
        """Return persisted bot entry price for an owned option contract if positive."""
        sym_upper = symbol.upper()
        persisted = self._owned_position_entry_prices.get(sym_upper)
        if persisted is not None and persisted > 0.0:
            return persisted
        for k, pos in self._open_positions.items():
            if k.upper() == sym_upper and pos.basis_known and pos.entry_price > 0.0:
                return pos.entry_price
        return None

    def get_owned_direction(self, symbol: str) -> int:
        """Return persisted direction (1 or -1) for an owned option contract, defaulting to 1."""
        sym_upper = symbol.upper()
        if sym_upper in self._owned_position_directions:
            return self._owned_position_directions[sym_upper]
        for k, pos in self._open_positions.items():
            if k.upper() == sym_upper:
                return pos.direction
        return 1

    def _decrement_owned_qty_for_untracked_exit(self, sym_upper: str, filled_qty: int) -> None:
        """Decrement persisted bot-owned qty on exit fills when no local ManagedPosition exists."""
        if sym_upper in self._owned_position_qtys:
            rem = self._owned_position_qtys[sym_upper] - filled_qty
            if rem > 0:
                self._owned_position_qtys[sym_upper] = rem
            else:
                self._owned_position_qtys.pop(sym_upper, None)
                self._owned_position_symbols.discard(sym_upper)
                self._owned_position_entry_prices.pop(sym_upper, None)
                self._owned_position_directions.pop(sym_upper, None)

    def register_unresolved_order(
        self,
        order_key: str,
        *,
        symbol: str,
        side: str,
        qty: int,
        client_order_id: str | None = None,
        client_order_ids: list[str] | None = None,
        order_id: str | None = None,
        is_stop_out: bool = False,
        entry_price: float | None = None,
        direction: int = 1,
        order_chain: list[str] | None = None,
        created_at: datetime | None = None,
        unscoped: bool = False,
        is_exit: bool | None = None,
        broker_final: bool = False,
        qty_already_applied: bool = False,
        clear_intent_key: str | None = None,
    ) -> None:
        """Record an order whose terminal outcome is unconfirmed pending broker reconciliation."""
        target_key = self._find_alias_unresolved_key(
            order_key,
            client_order_id=client_order_id,
            client_order_ids=client_order_ids,
            order_id=order_id,
            order_chain=order_chain,
        )
        existing = self._unresolved_orders.get(target_key) or {}
        existing_symbol = str(existing.get("symbol", "")).strip()
        existing_unscoped = bool(existing.get("unscoped", False))
        if unscoped and existing_symbol and not existing_unscoped:
            final_symbol = existing_symbol
            final_unscoped = False
        else:
            final_symbol = symbol
            final_unscoped = unscoped

        existing_side = str(existing.get("side", "unknown")).lower()
        incoming_side = str(side or "unknown").lower()
        final_side = existing_side if (incoming_side == "unknown" and existing_side != "unknown") else incoming_side

        existing_qty = int(existing.get("qty", 0) or 0)
        final_qty = existing_qty if (qty <= 0 and existing_qty > 0) else qty

        final_client_order_id = client_order_id if client_order_id is not None else existing.get("client_order_id")
        final_order_id = order_id if order_id is not None else existing.get("order_id")
        final_is_stop_out = bool(is_stop_out or existing.get("is_stop_out", False))

        existing_entry = existing.get("entry_price")
        final_entry_price = entry_price if entry_price is not None else existing_entry

        if existing and "direction" in existing and (
            existing_entry is not None
            or incoming_side == "unknown"
            or (int(existing.get("direction", 1)) == -1 and is_exit is None)
        ):
            final_direction = int(existing.get("direction", 1))
        else:
            final_direction = direction

        if is_exit is not None:
            final_is_exit = bool(is_exit)
        elif "is_exit" in existing:
            final_is_exit = bool(existing.get("is_exit", False))
        else:
            final_is_exit = False

        merged_chain: list[str] = []
        for cid in list(existing.get("order_chain") or []) + list(order_chain or []):
            if cid and cid not in merged_chain:
                merged_chain.append(cid)
        if final_order_id and final_order_id not in merged_chain:
            merged_chain.append(final_order_id)

        if created_at is not None:
            final_created_at = to_et(created_at).isoformat()
        elif existing.get("created_at"):
            final_created_at = str(existing["created_at"])
        else:
            final_created_at = datetime.now(ET_TZ).isoformat()

        merged_coids: list[str] = []
        for coid in (
            list(existing.get("client_order_ids") or [])
            + list(client_order_ids or [])
            + ([final_client_order_id] if final_client_order_id else [])
        ):
            if coid and coid not in merged_coids:
                merged_coids.append(coid)

        self._unresolved_orders[target_key] = {
            "symbol": final_symbol,
            "side": final_side,
            "qty": final_qty,
            "client_order_id": final_client_order_id,
            "client_order_ids": merged_coids,
            "order_id": final_order_id,
            "is_stop_out": final_is_stop_out,
            "entry_price": final_entry_price,
            "direction": final_direction,
            "order_chain": merged_chain,
            "created_at": final_created_at,
            "unscoped": final_unscoped,
            "is_exit": final_is_exit,
            "broker_final": bool(broker_final),
            "qty_already_applied": bool(qty_already_applied or existing.get("qty_already_applied", False)),
        }
        if clear_intent_key is not None:
            self._active_order_identities.pop(clear_intent_key, None)
        self._save_state()

    def has_unresolved_order_for_symbol(
        self,
        symbol: str,
        *,
        side: str | None = None,
        include_accounting_only: bool = True,
    ) -> bool:
        """Return True if an unresolved order exists for symbol (or an unscoped order)."""
        target_sym = symbol.upper()
        target_side = side.lower() if side is not None else None
        for key, info in self._unresolved_orders.items():
            if not include_accounting_only and (
                bool(info.get("broker_final", False)) or str(key).startswith("pending-price-")
            ):
                continue
            rec_sym = str(info.get("symbol", "")).upper()
            rec_side = str(info.get("side", "unknown")).lower()
            is_unscoped = (
                bool(info.get("unscoped", False))
                or not rec_sym
                or (len(rec_sym) <= 6 and rec_side == "unknown")
            )
            if is_unscoped or rec_sym == target_sym:
                if target_side is None or rec_side in (target_side, "unknown"):
                    return True
        return False

    def clear_unresolved_order(self, order_key: str) -> None:
        """Remove an order from unresolved tracking once reconciled."""
        if order_key in self._unresolved_orders:
            self._unresolved_orders.pop(order_key, None)
            self._save_state()
