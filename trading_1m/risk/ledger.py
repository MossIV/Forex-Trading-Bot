"""Position lifecycle accounting, realized PnL booking, and rollback-safe fills."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from ..models import ManagedPosition, to_et

logger = logging.getLogger(__name__)


class LedgerMixin:
    """Tracks position opens, merges, partial/full exits, and realized PnL."""

    def record_position_opened(
        self,
        position: ManagedPosition,
        *,
        clear_order_key: str | None = None,
        broker_order_ids: list[str] | tuple[str, ...] | None = None,
        set_owned_qty: int | None = None,
        owned_entry_price: float | None = None,
        preserve_owned_basis: bool = False,
        clear_intent_key: str | None = None,
    ) -> None:
        """Track a newly opened option position and persist its entry_time and owned basis."""
        sym_upper = position.symbol.upper()
        self._open_positions[position.symbol] = position
        target_owned = max(0, set_owned_qty if set_owned_qty is not None else position.qty)
        basis_px = (
            owned_entry_price
            if owned_entry_price is not None
            else (position.entry_price if position.basis_known else 0.0)
        )
        owned_changed = (
            (sym_upper not in self._owned_position_symbols)
            or (target_owned > 0 and self._owned_position_qtys.get(sym_upper) != target_owned)
            or (self._owned_position_directions.get(sym_upper) != position.direction)
        )
        self._owned_position_symbols.add(sym_upper)
        if target_owned > 0:
            self._owned_position_qtys[sym_upper] = target_owned
        self._owned_position_directions[sym_upper] = position.direction
        if basis_px > 0.0 and (
            not preserve_owned_basis or sym_upper not in self._owned_position_entry_prices
        ):
            if self._owned_position_entry_prices.get(sym_upper) != basis_px:
                owned_changed = True
            self._owned_position_entry_prices[sym_upper] = basis_px
        iso_entry = position.entry_time.isoformat()
        entry_changed = self._position_entry_times.get(position.symbol) != iso_entry
        if entry_changed:
            self._position_entry_times[position.symbol] = iso_entry
        ratchet_payload = {
            "high_water_mark_price": (
                float(position.high_water_mark_price)
                if position.high_water_mark_price is not None and position.high_water_mark_price > 0.0
                else None
            ),
            "trailing_stop_active": bool(position.trailing_stop_active),
        }
        ratchet_changed = self._position_ratchet_state.get(sym_upper) != ratchet_payload
        if ratchet_changed:
            self._position_ratchet_state[sym_upper] = ratchet_payload
        key_changed = False
        if clear_order_key is not None or broker_order_ids:
            already_tracked = (
                clear_order_key is not None
                and clear_order_key not in self._unresolved_orders
                and clear_order_key in self._processed_reconciled_keys
            )
            removed = self._mark_order_key_processed(clear_order_key, broker_order_ids)
            key_changed = removed or (not already_tracked)
        intent_removed = (
            clear_intent_key is not None
            and self._active_order_identities.pop(clear_intent_key, None) is not None
        )
        if entry_changed or ratchet_changed or key_changed or owned_changed or intent_removed:
            self._save_state()

    def record_or_merge_position(
        self,
        position: ManagedPosition,
        *,
        clear_order_key: str | None = None,
        broker_order_ids: list[str] | tuple[str, ...] | None = None,
        clear_intent_key: str | None = None,
    ) -> None:
        """Open a new position or merge an additional fill into the same contract."""
        probe_bids = {str(bid) for bid in (broker_order_ids or ()) if bid}
        already_processed = (
            clear_order_key is not None and clear_order_key in self._processed_reconciled_keys
        ) or any(bid in self._processed_broker_order_ids for bid in probe_bids)
        if already_processed:
            intent_dropped = (
                clear_intent_key is not None
                and self._active_order_identities.pop(clear_intent_key, None) is not None
            )
            if self._mark_order_key_processed(clear_order_key, broker_order_ids) or intent_dropped:
                self._save_state()
            return

        sym_upper = position.symbol.upper()
        existing = self._open_positions.get(position.symbol)
        if existing is not None and existing.direction == position.direction:
            existing.merge_fill(position.qty, position.entry_price, position.entry_time)
            self._owned_position_symbols.add(sym_upper)
            self._owned_position_qtys[sym_upper] = existing.qty
            self._owned_position_directions[sym_upper] = existing.direction
            if existing.entry_price > 0.0:
                self._owned_position_entry_prices[sym_upper] = existing.entry_price
            self._position_entry_times[position.symbol] = existing.entry_time.isoformat()
            if clear_order_key is not None or broker_order_ids:
                self._mark_order_key_processed(clear_order_key, broker_order_ids)
            if clear_intent_key is not None:
                self._active_order_identities.pop(clear_intent_key, None)
            self._save_state()
            return

        prior_qty = self._owned_position_qtys.get(sym_upper, 0)
        prior_px = self._owned_position_entry_prices.get(sym_upper)
        new_owned = prior_qty + position.qty
        merged_owned_px: float | None = None
        if prior_qty > 0 and prior_px is not None and prior_px > 0.0 and position.basis_known and position.entry_price > 0.0:
            merged_owned_px = (prior_qty * prior_px + position.qty * position.entry_price) / new_owned
        open_position = position
        if prior_qty > 0:
            persisted_entry = self.get_persisted_entry_time(position.symbol)
            merged_entry_time = (
                min(persisted_entry, position.entry_time)
                if persisted_entry is not None
                else position.entry_time
            )
            open_position = ManagedPosition(
                symbol=position.symbol,
                underlying_symbol=position.underlying_symbol,
                contract_type=position.contract_type,
                qty=new_owned,
                entry_price=merged_owned_px if merged_owned_px is not None else 0.0,
                entry_time=merged_entry_time,
                current_price=position.current_price,
                entry_order_id=position.entry_order_id,
                direction=position.direction,
                signal_timestamp=position.signal_timestamp,
                basis_known=(merged_owned_px is not None),
            )
        self.record_position_opened(
            open_position,
            clear_order_key=clear_order_key,
            broker_order_ids=broker_order_ids,
            set_owned_qty=new_owned,
            owned_entry_price=merged_owned_px,
            clear_intent_key=clear_intent_key,
        )

    def record_unpriced_exit_fill(
        self,
        symbol: str,
        *,
        order_key: str,
        side: str,
        filled_qty: int,
        order_id: str | None,
        is_stop_out: bool,
        entry_price: float | None,
        direction: int,
        order_chain: list[str] | tuple[str, ...] | None = None,
        clear_intent_key: str | None = None,
    ) -> None:
        """Apply confirmed exit fill qty immediately and hold accounting-only record for pricing."""
        snap = self._snapshot_pnl_state()
        try:
            if filled_qty > 0:
                sym_upper = symbol.upper()
                pos = self._open_positions.get(symbol)
                if pos is not None:
                    if filled_qty >= pos.qty:
                        self._open_positions.pop(symbol, None)
                        self._position_entry_times.pop(symbol, None)
                        self._position_ratchet_state.pop(sym_upper, None)
                        self._owned_position_symbols.discard(sym_upper)
                        self._owned_position_qtys.pop(sym_upper, None)
                        self._owned_position_entry_prices.pop(sym_upper, None)
                        self._owned_position_directions.pop(sym_upper, None)
                    else:
                        pos.qty -= filled_qty
                        self._owned_position_qtys[sym_upper] = pos.qty
                else:
                    self._decrement_owned_qty_for_untracked_exit(sym_upper, filled_qty)
            self.register_unresolved_order(
                order_key,
                symbol=symbol,
                side=side,
                qty=filled_qty,
                order_id=order_id,
                is_stop_out=is_stop_out,
                entry_price=entry_price,
                direction=direction,
                order_chain=list(order_chain) if order_chain else None,
                is_exit=True,
                broker_final=True,
                qty_already_applied=filled_qty > 0,
                clear_intent_key=clear_intent_key,
            )
        except Exception:
            if not self._persistence_degraded:
                self._restore_pnl_state(snap)
            raise

    def record_fill_pnl(
        self,
        symbol: str,
        *,
        filled_qty: int,
        fill_price: float,
        entry_price: float,
        direction: int,
        exit_time: datetime,
        is_stop_out: bool,
        clear_order_key: str | None = None,
        broker_order_ids: list[str] | tuple[str, ...] | None = None,
        qty_already_applied: bool = False,
        clear_intent_key: str | None = None,
    ) -> float:
        """Book realized PnL for a reconciled exit fill atomically with state persistence."""
        probe_bids = {str(bid) for bid in (broker_order_ids or ()) if bid}
        already_processed = (
            clear_order_key is not None and clear_order_key in self._processed_reconciled_keys
        ) or any(bid in self._processed_broker_order_ids for bid in probe_bids)
        if already_processed:
            snap = self._snapshot_pnl_state()
            try:
                if self._mark_order_key_processed(clear_order_key, broker_order_ids):
                    self._save_state()
            except Exception:
                self._restore_pnl_state(snap)
                raise
            return 0.0

        if filled_qty <= 0:
            if clear_order_key is not None or probe_bids:
                snap = self._snapshot_pnl_state()
                try:
                    self._mark_order_key_processed(clear_order_key, broker_order_ids)
                    self._save_state()
                except Exception:
                    self._restore_pnl_state(snap)
                    raise
            return 0.0

        ts_et = to_et(exit_time)
        realized = (fill_price - entry_price) * filled_qty * 100.0 * direction
        same_session = (self._session_date is None) or (ts_et.date() == self._session_date)

        snap = self._snapshot_pnl_state()
        try:
            if clear_intent_key is not None:
                self._active_order_identities.pop(clear_intent_key, None)
            if not qty_already_applied:
                sym_upper = symbol.upper()
                pos = self._open_positions.get(symbol)
                if pos is not None:
                    if filled_qty >= pos.qty:
                        self._open_positions.pop(symbol, None)
                        self._position_entry_times.pop(symbol, None)
                        self._position_ratchet_state.pop(sym_upper, None)
                        self._owned_position_symbols.discard(sym_upper)
                        self._owned_position_qtys.pop(sym_upper, None)
                        self._owned_position_entry_prices.pop(sym_upper, None)
                        self._owned_position_directions.pop(sym_upper, None)
                    else:
                        pos.qty -= filled_qty
                        self._owned_position_qtys[sym_upper] = pos.qty
                else:
                    self._decrement_owned_qty_for_untracked_exit(sym_upper, filled_qty)

            if clear_order_key is not None or probe_bids:
                self._mark_order_key_processed(clear_order_key, broker_order_ids)

            if not same_session:
                logger.info(
                    "Reconciled fill for %s from prior session %s excluded from active session %s daily PnL ($%.2f).",
                    symbol,
                    ts_et.date().isoformat(),
                    self._session_date.isoformat() if self._session_date else "None",
                    realized,
                )
                self._save_state()
                return realized

            self._realized_pnl_usd += realized

            if is_stop_out and self.risk_config.cooldown_after_stopout_seconds > 0:
                self._cooldown_until = ts_et + timedelta(
                    seconds=self.risk_config.cooldown_after_stopout_seconds
                )

            if self.daily_pnl_usd <= -self.risk_config.max_daily_loss_usd:
                self.trigger_kill_switch(
                    f"Max daily loss reached (${self.daily_pnl_usd:.2f} <= -${self.risk_config.max_daily_loss_usd:.2f})"
                )
            else:
                self._save_state()
            return realized
        except Exception:
            if not self._persistence_degraded:
                self._restore_pnl_state(snap)
            raise

    def remove_externally_closed_position(self, symbol: str) -> ManagedPosition | None:
        """Remove a position no longer present at the broker without submitting an exit."""
        sym_upper = symbol.upper()
        pos = self._open_positions.pop(symbol, None)
        changed = (
            pos is not None
            or (symbol in self._position_entry_times)
            or (sym_upper in self._position_ratchet_state)
            or (sym_upper in self._owned_position_symbols)
            or (sym_upper in self._owned_position_qtys)
            or (sym_upper in self._owned_position_entry_prices)
            or (sym_upper in self._owned_position_directions)
        )
        self._position_entry_times.pop(symbol, None)
        self._position_ratchet_state.pop(sym_upper, None)
        self._owned_position_symbols.discard(sym_upper)
        self._owned_position_qtys.pop(sym_upper, None)
        self._owned_position_entry_prices.pop(sym_upper, None)
        self._owned_position_directions.pop(sym_upper, None)
        if changed:
            self._save_state()
        return pos

    def record_partial_exit(
        self,
        symbol: str,
        *,
        filled_qty: int,
        exit_price: float,
        exit_time: datetime,
        is_stop_out: bool,
        broker_order_ids: list[str] | tuple[str, ...] | None = None,
        clear_intent_key: str | None = None,
    ) -> float:
        """Record a partial exit, reducing tracked quantity and updating daily PnL/cooldown."""
        ts_et = to_et(exit_time)
        pos = self._open_positions.get(symbol)
        if pos is None or filled_qty <= 0:
            return 0.0
        if filled_qty >= pos.qty:
            return self.record_position_closed(
                symbol,
                exit_price=exit_price,
                exit_time=ts_et,
                is_stop_out=is_stop_out,
                broker_order_ids=broker_order_ids,
                clear_intent_key=clear_intent_key,
            )
        same_session = (self._session_date is None) or (ts_et.date() == self._session_date)
        if pos.basis_known:
            realized = (exit_price - pos.entry_price) * filled_qty * 100.0 * pos.direction
            if same_session:
                self._realized_pnl_usd += realized
        else:
            realized = 0.0
            if same_session:
                self._accounting_incomplete = True
            logger.warning(
                "Partial exit %s x%d @ %.2f lacked cost basis; reducing exposure without booking realized PnL (same_session=%s).",
                symbol,
                filled_qty,
                exit_price,
                same_session,
            )
        pos.qty -= filled_qty
        self._owned_position_qtys[symbol.upper()] = pos.qty
        if clear_intent_key is not None:
            self._active_order_identities.pop(clear_intent_key, None)
        if broker_order_ids:
            self._mark_order_key_processed(None, broker_order_ids)

        if is_stop_out and self.risk_config.cooldown_after_stopout_seconds > 0:
            self._cooldown_until = ts_et + timedelta(
                seconds=self.risk_config.cooldown_after_stopout_seconds
            )

        if self.daily_pnl_usd <= -self.risk_config.max_daily_loss_usd:
            self.trigger_kill_switch(
                f"Max daily loss reached (${self.daily_pnl_usd:.2f} <= -${self.risk_config.max_daily_loss_usd:.2f})"
            )
        else:
            self._save_state()
        return realized

    def record_position_closed(
        self,
        symbol: str,
        *,
        exit_price: float,
        exit_time: datetime,
        is_stop_out: bool,
        broker_order_ids: list[str] | tuple[str, ...] | None = None,
        clear_intent_key: str | None = None,
    ) -> float:
        """Remove closed position, realize PnL, and enforce cooldown/daily loss limits."""
        ts_et = to_et(exit_time)
        pos = self._open_positions.pop(symbol, None)
        if pos is None:
            return 0.0

        if clear_intent_key is not None:
            self._active_order_identities.pop(clear_intent_key, None)
        sym_upper = symbol.upper()
        self._position_entry_times.pop(symbol, None)
        self._position_ratchet_state.pop(sym_upper, None)
        self._owned_position_symbols.discard(sym_upper)
        self._owned_position_qtys.pop(sym_upper, None)
        self._owned_position_entry_prices.pop(sym_upper, None)
        self._owned_position_directions.pop(sym_upper, None)
        if broker_order_ids:
            self._mark_order_key_processed(None, broker_order_ids)

        same_session = (self._session_date is None) or (ts_et.date() == self._session_date)
        if pos.basis_known:
            realized = (exit_price - pos.entry_price) * pos.qty * 100.0 * pos.direction
            if same_session:
                self._realized_pnl_usd += realized
        else:
            realized = 0.0
            if same_session:
                self._accounting_incomplete = True
            logger.warning(
                "Closed position %s x%d @ %.2f lacked cost basis; clearing exposure without booking realized PnL (same_session=%s).",
                symbol,
                pos.qty,
                exit_price,
                same_session,
            )

        if is_stop_out and self.risk_config.cooldown_after_stopout_seconds > 0:
            self._cooldown_until = ts_et + timedelta(
                seconds=self.risk_config.cooldown_after_stopout_seconds
            )
            logger.info(
                "Stop-out cooldown active until %s ET.",
                self._cooldown_until.strftime("%H:%M:%S"),
            )

        if self.daily_pnl_usd <= -self.risk_config.max_daily_loss_usd:
            self.trigger_kill_switch(
                f"Max daily loss reached (${self.daily_pnl_usd:.2f} <= -${self.risk_config.max_daily_loss_usd:.2f})"
            )
        else:
            self._save_state()

        return realized
