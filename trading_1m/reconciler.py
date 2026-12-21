"""Broker order/position reconciliation and unresolved mutation persistence."""

from __future__ import annotations

import logging
import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from .models import ManagedPosition, OptionSideType, to_et

logger = logging.getLogger("trading_1m")

_OCC_SIDE_RE = re.compile(r"^[A-Z]{1,6}\d{6}([CP])\d{8}$")


class ReconcilerMixin:
    """Synchronizes open broker option positions and unresolved order chains with RiskManager."""

    def _infer_option_side(self, symbol: str) -> OptionSideType:
        match = _OCC_SIDE_RE.match(symbol.upper())
        if match and match.group(1) == "P":
            return OptionSideType.PUT
        return OptionSideType.CALL

    async def reconcile_broker_positions(
        self,
        *,
        now_et: datetime | None = None,
        trip_kill_switch_on_error: bool = False,
    ) -> bool:
        """Reconcile unresolved orders and synchronize open broker option positions into RiskManager."""
        if self.dry_run:
            return True
        ts_et = to_et(now_et or self._clock())

        try:
            reconciled_orders = await self.executor.reconcile_unresolved_orders(now_et=ts_et)
            coalesced_groups: list[dict[str, Any]] = []
            for key, res, info in reconciled_orders:
                if res is None or res.filled_qty <= 0:
                    self.risk_manager.clear_unresolved_order(key)
                    continue

                entry_bids: set[str] = set()
                if res.order_id:
                    entry_bids.add(str(res.order_id))
                entry_bids.update(str(cid) for cid in (res.order_chain or ()) if cid)
                if info.get("order_id"):
                    entry_bids.add(str(info["order_id"]))
                entry_bids.update(str(cid) for cid in (info.get("order_chain") or []) if cid)

                matched_group: dict[str, Any] | None = None
                if entry_bids:
                    for grp in coalesced_groups:
                        if grp["broker_ids"] & entry_bids:
                            matched_group = grp
                            break

                if matched_group is None:
                    coalesced_groups.append(
                        {
                            "keys": [key],
                            "res": res,
                            "info": dict(info),
                            "broker_ids": set(entry_bids),
                        }
                    )
                else:
                    matched_group["keys"].append(key)
                    matched_group["broker_ids"].update(entry_bids)
                    m_info = matched_group["info"]
                    if m_info.get("entry_price") is None and info.get("entry_price") is not None:
                        m_info["entry_price"] = info.get("entry_price")
                    if bool(info.get("is_stop_out", False)):
                        m_info["is_stop_out"] = True
                    if bool(info.get("is_exit", False)):
                        m_info["is_exit"] = True
                    if bool(info.get("qty_already_applied", False)):
                        m_info["qty_already_applied"] = True
                    if int(info.get("direction", 1)) == -1:
                        m_info["direction"] = -1
                    prev_res = matched_group["res"]
                    prev_ids = set(prev_res.order_chain or ()) | (
                        {str(prev_res.order_id)} if prev_res.order_id else set()
                    )
                    curr_ids = set(res.order_chain or ()) | (
                        {str(res.order_id)} if res.order_id else set()
                    )
                    if res.filled_qty > prev_res.filled_qty:
                        matched_group["res"] = res
                    elif (
                        res.filled_qty == prev_res.filled_qty
                        and prev_res.avg_fill_price is None
                        and res.avg_fill_price is not None
                        and (not prev_ids or curr_ids >= prev_ids)
                    ):
                        matched_group["res"] = res
                    elif (
                        res.filled_qty == prev_res.filled_qty
                        and (res.avg_fill_price is not None or prev_res.avg_fill_price is None)
                        and len(curr_ids) > len(prev_ids)
                        and curr_ids >= prev_ids
                    ):
                        matched_group["res"] = res

            for grp in coalesced_groups:
                keys: list[str] = grp["keys"]
                primary_key = keys[0]
                res = grp["res"]
                info = grp["info"]
                broker_ids = sorted(grp["broker_ids"])
                side_lower = res.side.lower()
                tracked = self.risk_manager.open_positions.get(res.symbol)
                is_short_cover = (side_lower == "buy") and (
                    bool(info.get("is_exit", False)) or int(info.get("direction", 1)) == -1
                )
                is_exit_fill = (side_lower == "sell") or is_short_cover

                if is_exit_fill:
                    if res.avg_fill_price is None:
                        logger.warning(
                            "Reconciled %s %s x%d missing avg_fill_price; retaining unresolved record.",
                            res.side.upper(),
                            res.symbol,
                            res.filled_qty,
                        )
                        continue
                    basis_entry = info.get("entry_price")
                    if (
                        basis_entry is None
                        and tracked is not None
                        and tracked.basis_known
                        and tracked.entry_price > 0.0
                    ):
                        basis_entry = tracked.entry_price
                    if basis_entry is not None:
                        direction = (
                            -1
                            if is_short_cover
                            else int(info.get("direction", tracked.direction if tracked else 1))
                        )
                        is_stop_out = bool(info.get("is_stop_out", False))
                        exit_dt = to_et(res.filled_at or ts_et)
                        prior_qty = tracked.qty if tracked is not None else res.filled_qty
                        pos_entry_time = (
                            tracked.entry_time
                            if tracked is not None
                            else self.risk_manager.get_persisted_entry_time(res.symbol)
                        )
                        pos_underlying = tracked.underlying_symbol if tracked is not None else None
                        pos_ctype = tracked.contract_type if tracked is not None else None
                        processed_keys = getattr(self.risk_manager, "_processed_reconciled_keys", ())
                        processed_bids = getattr(self.risk_manager, "_processed_broker_order_ids", ())
                        already_processed = (
                            primary_key in processed_keys
                            or any(bid in processed_bids for bid in broker_ids)
                        )
                        realized = self.risk_manager.record_fill_pnl(
                            res.symbol,
                            filled_qty=res.filled_qty,
                            fill_price=res.avg_fill_price,
                            entry_price=float(basis_entry),
                            direction=direction,
                            exit_time=exit_dt,
                            is_stop_out=is_stop_out,
                            clear_order_key=primary_key,
                            broker_order_ids=broker_ids,
                            qty_already_applied=bool(info.get("qty_already_applied", False)),
                        )
                        if not already_processed and hasattr(self, "_journal_exit_fill"):
                            self._journal_exit_fill(
                                symbol=res.symbol,
                                underlying=pos_underlying,
                                contract_type=pos_ctype,
                                qty=res.filled_qty,
                                entry_time=pos_entry_time,
                                exit_time=exit_dt,
                                entry_price=float(basis_entry),
                                exit_price=res.avg_fill_price,
                                realized_pnl_usd=realized,
                                exit_reason="reconciled_stop_loss" if is_stop_out else "reconciled_exit",
                                pop_telemetry=(tracked is None or res.filled_qty >= prior_qty),
                            )
                    else:
                        exit_dt = to_et(res.filled_at or ts_et)
                        same_session = (
                            self.risk_manager.session_date is None
                            or exit_dt.date() == self.risk_manager.session_date
                        )
                        logger.warning(
                            "Reconciled %s %s x%d has no persisted entry basis; clearing without PnL (same_session=%s).",
                            res.side.upper(),
                            res.symbol,
                            res.filled_qty,
                            same_session,
                        )
                        if same_session and hasattr(self.risk_manager, "mark_accounting_incomplete"):
                            self.risk_manager.mark_accounting_incomplete(
                                f"Reconciled exit fill for {res.symbol} lacked entry basis"
                            )
                        if not bool(info.get("qty_already_applied", False)):
                            if tracked is not None:
                                prior_qty = tracked.qty
                                pos_entry_time = tracked.entry_time
                                pos_underlying = tracked.underlying_symbol
                                pos_ctype = tracked.contract_type
                                is_stop_out = bool(info.get("is_stop_out", False))
                                if res.filled_qty >= tracked.qty:
                                    realized = self.risk_manager.record_position_closed(
                                        res.symbol,
                                        exit_price=res.avg_fill_price,
                                        exit_time=exit_dt,
                                        is_stop_out=is_stop_out,
                                        broker_order_ids=broker_ids,
                                    )
                                else:
                                    realized = self.risk_manager.record_partial_exit(
                                        res.symbol,
                                        filled_qty=res.filled_qty,
                                        exit_price=res.avg_fill_price,
                                        exit_time=exit_dt,
                                        is_stop_out=is_stop_out,
                                        broker_order_ids=broker_ids,
                                    )
                                if hasattr(self, "_journal_exit_fill"):
                                    self._journal_exit_fill(
                                        symbol=res.symbol,
                                        underlying=pos_underlying,
                                        contract_type=pos_ctype,
                                        qty=res.filled_qty,
                                        entry_time=pos_entry_time,
                                        exit_time=exit_dt,
                                        entry_price=None,
                                        exit_price=res.avg_fill_price,
                                        realized_pnl_usd=realized,
                                        exit_reason="reconciled_stop_loss" if is_stop_out else "reconciled_exit",
                                        pop_telemetry=(res.filled_qty >= prior_qty),
                                    )
                            else:
                                self.risk_manager._decrement_owned_qty_for_untracked_exit(
                                    res.symbol.upper(),
                                    res.filled_qty,
                                )
                        for k in keys:
                            self.risk_manager.clear_unresolved_order(k)
                elif side_lower == "buy":
                    if res.avg_fill_price is None:
                        logger.warning(
                            "Reconciled BUY %s x%d missing avg_fill_price; retaining unresolved record.",
                            res.symbol,
                            res.filled_qty,
                        )
                        continue
                    if await self.executor.is_target_option_position_async(
                        SimpleNamespace(symbol=res.symbol, asset_class="us_option")
                    ):
                        if (
                            tracked is not None
                            and tracked.direction == 1
                            and (tracked.entry_order_id == res.order_id or primary_key.startswith("pending-price-"))
                        ):
                            tracked.entry_price = res.avg_fill_price
                            tracked.current_price = res.avg_fill_price
                            tracked.entry_order_id = res.order_id
                            self.risk_manager.record_position_opened(
                                tracked,
                                clear_order_key=primary_key,
                                broker_order_ids=broker_ids,
                            )
                        else:
                            entry_time = (
                                res.filled_at
                                or self.risk_manager.get_persisted_entry_time(res.symbol)
                                or ts_et
                            )
                            self.risk_manager.record_or_merge_position(
                                ManagedPosition(
                                    symbol=res.symbol,
                                    underlying_symbol=self.config.broker.symbol,
                                    contract_type=self._infer_option_side(res.symbol),
                                    qty=res.filled_qty,
                                    entry_price=res.avg_fill_price,
                                    entry_time=entry_time,
                                    current_price=res.avg_fill_price,
                                    entry_order_id=res.order_id,
                                ),
                                clear_order_key=primary_key,
                                broker_order_ids=broker_ids,
                            )
                    else:
                        for k in keys:
                            self.risk_manager.clear_unresolved_order(k)

            positions = await self.executor._call_with_retry(
                "get_all_positions",
                self.executor.trading_client.get_all_positions,
            )
            broker_symbols: set[str] = set()
            for pos in positions or []:
                if not await self.executor.is_target_option_position_async(pos):
                    continue
                qty_raw = int(float(str(getattr(pos, "qty", 0))))
                if qty_raw == 0:
                    continue
                sym = str(pos.symbol)
                exclusive_control = self.config.broker.exclusive_target_control
                owned_qty = self.risk_manager.owned_position_qty(sym) if not exclusive_control else abs(qty_raw)
                direction = 1 if qty_raw > 0 else -1
                if (
                    not exclusive_control
                    and sym not in self.risk_manager.open_positions
                    and not self.risk_manager.is_owned_position(sym)
                ):
                    logger.info(
                        "Skipping adoption of foreign option position %s (EXCLUSIVE_TARGET_CONTROL=false).",
                        sym,
                    )
                    continue
                if not exclusive_control and direction != self.risk_manager.get_owned_direction(sym):
                    logger.warning(
                        "Skipping shared-account position %s because broker direction (%+d) differs from bot-owned direction (%+d).",
                        sym,
                        direction,
                        self.risk_manager.get_owned_direction(sym),
                    )
                    continue
                broker_symbols.add(sym)
                entry_px = float(str(getattr(pos, "avg_entry_price", 0.0) or 0.0))
                curr_px_raw = getattr(pos, "current_price", None)
                curr_px = float(str(curr_px_raw)) if curr_px_raw is not None else entry_px

                if self.risk_manager.flattened_today:
                    self.risk_manager.invalidate_flatten_for_live_exposure()

                if sym not in self.risk_manager.open_positions:
                    if not exclusive_control and owned_qty <= 0:
                        if self.risk_manager.has_unresolved_order_for_symbol(sym, side="buy"):
                            logger.warning(
                                "Deferring adoption of %s pending bot BUY order reconciliation.",
                                sym,
                            )
                        else:
                            logger.error(
                                "Refusing to adopt shared-account position %s with unattributed bot-owned quantity (broker qty=%d).",
                                sym,
                                qty_raw,
                            )
                        continue
                    if not exclusive_control:
                        persisted_basis = self.risk_manager.get_owned_entry_price(sym)
                        if persisted_basis is not None and persisted_basis > 0.0:
                            adopt_entry_px = persisted_basis
                            adopt_basis_known = True
                        elif abs(qty_raw) > owned_qty:
                            adopt_entry_px = 0.0
                            adopt_basis_known = False
                        else:
                            adopt_entry_px = entry_px
                            adopt_basis_known = entry_px > 0.0
                    else:
                        adopt_entry_px = entry_px
                        adopt_basis_known = entry_px > 0.0
                    if not adopt_basis_known and self.risk_manager.has_unresolved_order_for_symbol(sym, side="buy"):
                        logger.warning(
                            "Deferring adoption of %s pending broker fill pricing.",
                            sym,
                        )
                        continue
                    adopt_qty = min(abs(qty_raw), owned_qty) if not exclusive_control else abs(qty_raw)
                    restored_entry = self.risk_manager.get_persisted_entry_time(sym) or ts_et
                    persisted_hwm, persisted_trailing = (
                        self.risk_manager.get_persisted_ratchet_state(sym)
                        if hasattr(self.risk_manager, "get_persisted_ratchet_state")
                        else (None, False)
                    )
                    hwm_candidates = [
                        p
                        for p in (
                            persisted_hwm,
                            curr_px if curr_px > 0.0 else None,
                            adopt_entry_px if adopt_basis_known and adopt_entry_px > 0.0 else None,
                        )
                        if p is not None
                    ]
                    restored_hwm = (
                        (max(hwm_candidates) if direction > 0 else min(hwm_candidates))
                        if hwm_candidates
                        else None
                    )
                    adopted_pos = ManagedPosition(
                        symbol=sym,
                        underlying_symbol=self.config.broker.symbol,
                        contract_type=self._infer_option_side(sym),
                        qty=adopt_qty,
                        entry_price=adopt_entry_px,
                        entry_time=restored_entry,
                        current_price=curr_px,
                        direction=direction,
                        basis_known=adopt_basis_known,
                        high_water_mark_price=restored_hwm,
                        trailing_stop_active=persisted_trailing,
                    )
                    try:
                        self.risk_manager.record_position_opened(
                            adopted_pos,
                            set_owned_qty=adopt_qty if not exclusive_control else None,
                            preserve_owned_basis=not exclusive_control,
                        )
                    except Exception as persist_exc:
                        if not self.risk_manager.persistence_degraded:
                            raise
                        self.risk_manager.open_positions[sym] = adopted_pos
                        logger.error(
                            "Persistence degraded while adopting %s; tracking in memory for flatten: %s",
                            sym,
                            persist_exc,
                        )
                    logger.warning(
                        "Reconciled existing broker option position %s x%d (dir=%+d) @ %s into RiskManager.",
                        sym,
                        adopt_qty,
                        direction,
                        f"{adopt_entry_px:.2f}" if adopt_basis_known else "unknown",
                    )
                else:
                    tracked = self.risk_manager.open_positions[sym]
                    if exclusive_control:
                        tracked.qty = abs(qty_raw)
                        tracked.direction = direction
                        if entry_px > 0.0:
                            tracked.entry_price = entry_px
                            tracked.basis_known = True
                    else:
                        cap_qty = owned_qty if owned_qty > 0 else tracked.qty
                        tracked.qty = min(abs(qty_raw), cap_qty)
                        if abs(qty_raw) <= owned_qty:
                            tracked.direction = direction
                            if entry_px > 0.0:
                                tracked.entry_price = entry_px
                                tracked.basis_known = True
                    try:
                        tracked.update_mark(curr_px)
                        if hasattr(self.risk_manager, "sync_position_ratchet"):
                            self.risk_manager.sync_position_ratchet(tracked)
                    except ValueError:
                        pass

            for local_sym in list(self.risk_manager.open_positions.keys()):
                if local_sym not in broker_symbols:
                    self.risk_manager.remove_externally_closed_position(local_sym)
                    logger.warning(
                        "Pruned local position %s absent from broker positions.",
                        local_sym,
                    )
            return True
        except Exception as exc:
            logger.error("Broker position reconciliation failed: %s", exc)
            if trip_kill_switch_on_error:
                if self.risk_manager.persistence_degraded:
                    self.risk_manager.mark_persistence_degraded(
                        f"Startup broker position reconciliation failed: {exc}"
                    )
                else:
                    self.risk_manager.trigger_kill_switch(
                        f"Startup broker position reconciliation failed: {exc}"
                    )
            return False

    def _register_unresolved_mutations(self, mutations: list[dict[str, Any]]) -> int:
        """Persist executor mutation metadata into RiskManager.unresolved_orders."""
        registered = 0
        for meta in mutations:
            oid = meta.get("order_id")
            coid = meta.get("client_order_id")
            key = meta.get("order_key") or oid or coid
            if not key:
                continue
            self.risk_manager.register_unresolved_order(
                str(key),
                symbol=str(meta.get("symbol") or self.config.broker.symbol),
                side=str(meta.get("side") or "unknown"),
                qty=int(meta.get("qty") or 0),
                client_order_id=coid,
                client_order_ids=list(meta.get("client_order_ids") or []),
                order_id=oid,
                is_stop_out=bool(meta.get("is_stop_out", False)),
                entry_price=meta.get("entry_price"),
                direction=int(meta.get("direction", 1)),
                order_chain=list(meta.get("order_chain") or []),
                unscoped=not bool(meta.get("symbol")),
                is_exit=bool(meta.get("is_exit", False)),
            )
            registered += 1
        return registered
