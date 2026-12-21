"""Risk limits, kill-switch gates, position sizing, and 15:30 ET mandatory flatten."""

from __future__ import annotations

from collections.abc import Callable
import copy
import logging
import math
from datetime import date, datetime, time
from typing import Any, Protocol

from ..models import ExecutionResult, ManagedPosition, to_et

logger = logging.getLogger(__name__)


class FlattenableExecutor(Protocol):
    """Protocol for an executor capable of flattening all open option positions."""

    async def flatten_all_positions(self) -> tuple[bool, list[ExecutionResult]]: ...


class RiskLimitsMixin:
    """Properties, session schedule controls, pre-trade sizing/gates, and flatten enforcement."""

    @property
    def session_date(self) -> date | None:
        return self._session_date

    @property
    def realized_pnl_usd(self) -> float:
        return self._realized_pnl_usd

    @property
    def open_positions(self) -> dict[str, ManagedPosition]:
        return self._open_positions

    @property
    def total_unrealized_pnl_usd(self) -> float:
        return sum(pos.unrealized_pnl_usd for pos in self._open_positions.values())

    @property
    def daily_pnl_usd(self) -> float:
        return self._realized_pnl_usd + self.total_unrealized_pnl_usd

    @property
    def flattened_today(self) -> bool:
        return self._flattened_today

    @property
    def kill_switch_active(self) -> bool:
        return self._kill_switch_active

    @property
    def kill_switch_reason(self) -> str | None:
        return self._kill_switch_reason

    @property
    def consecutive_api_errors(self) -> int:
        return self._consecutive_api_errors

    @property
    def cooldown_until(self) -> datetime | None:
        return self._cooldown_until

    @property
    def unresolved_orders(self) -> dict[str, dict[str, Any]]:
        return dict(self._unresolved_orders)

    @property
    def has_unresolved_orders(self) -> bool:
        return bool(self._unresolved_orders)

    @property
    def active_order_identities(self) -> dict[str, dict[str, Any]]:
        return dict(self._active_order_identities)

    @property
    def has_active_order_identities(self) -> bool:
        return bool(self._active_order_identities)

    @property
    def has_unknown_pnl(self) -> bool:
        return self._accounting_incomplete or any(
            not pos.basis_known for pos in self._open_positions.values()
        )

    @property
    def persistence_degraded(self) -> bool:
        return self._persistence_degraded

    def reset_session(self, session_date: date, *, clear_kill_switch: bool = False) -> None:
        """Reset intraday counters only when advancing to a genuinely new trading day.

        Same-day restarts preserve restored realized PnL, cooldowns, flatten state,
        kill-switch state, and unresolved orders.
        """
        if self._session_date == session_date:
            if clear_kill_switch:
                self._kill_switch_active = False
                self._kill_switch_reason = None
                self._save_state()
            return
        if self._session_date is not None and session_date < self._session_date:
            return

        self._session_date = session_date
        self._realized_pnl_usd = 0.0
        self._cooldown_until = None
        self._flattened_today = False
        self._consecutive_api_errors = 0
        self._accounting_incomplete = False
        self._position_entry_times.clear()
        if clear_kill_switch:
            self._kill_switch_active = False
            self._kill_switch_reason = None
        self._save_state()

    def invalidate_flatten_for_live_exposure(self) -> None:
        """Clear a restored flatten flag when broker reconciliation finds open target exposure."""
        if self._flattened_today:
            logger.warning(
                "Invalidating restored flattened_today flag because live broker exposure remains."
            )
            self._flattened_today = False
            self._save_state()

    def trigger_kill_switch(self, reason: str) -> None:
        """Latch the kill switch, blocking all new entries."""
        if not self._kill_switch_active:
            logger.critical("KILL SWITCH ACTIVATED: %s", reason)
        self._kill_switch_active = True
        self._kill_switch_reason = reason
        self._save_state()

    def record_api_success(self) -> None:
        """Reset consecutive API error counter after a healthy API call."""
        if self._consecutive_api_errors != 0:
            self._consecutive_api_errors = 0
            self._save_state()

    def record_api_error(self, context: str) -> bool:
        """Increment consecutive API error count and trip kill switch if threshold reached."""
        self._consecutive_api_errors += 1
        logger.warning(
            "API error #%d/%d during %s",
            self._consecutive_api_errors,
            self.risk_config.max_consecutive_api_errors,
            context,
        )
        if self._consecutive_api_errors >= self.risk_config.max_consecutive_api_errors:
            self.trigger_kill_switch(
                f"Consecutive API errors reached {self._consecutive_api_errors} ({context})"
            )
            return True
        self._save_state()
        return False

    def set_session_schedule(
        self,
        session_date: date,
        *,
        market_open: time | None = None,
        market_close: time | None = None,
    ) -> None:
        """Apply exchange calendar close for session_date, shifting cutoff/flatten on half-days."""
        cfg = self.session_config
        ref = date(2000, 1, 1)
        self._effective_schedule_date = session_date
        if market_close is not None and market_close < cfg.market_close:
            flatten_lead = datetime.combine(ref, cfg.market_close) - datetime.combine(
                ref, cfg.flatten_time
            )
            cutoff_lead = datetime.combine(ref, cfg.market_close) - datetime.combine(
                ref, cfg.entry_cutoff_time
            )
            open_dt = datetime.combine(ref, market_open or cfg.market_open)
            close_dt = datetime.combine(ref, market_close)
            adj_flatten = max(open_dt, close_dt - flatten_lead).time()
            adj_cutoff = max(open_dt, close_dt - cutoff_lead).time()
            self._effective_flatten_time = adj_flatten
            self._effective_entry_cutoff = min(adj_cutoff, adj_flatten)
            if adj_flatten != cfg.flatten_time or adj_cutoff != cfg.entry_cutoff_time:
                logger.info(
                    "Adjusted session schedule for shortened day %s (close=%s): entry_cutoff=%s flatten=%s ET",
                    session_date.isoformat(),
                    market_close.strftime("%H:%M"),
                    self._effective_entry_cutoff.strftime("%H:%M"),
                    self._effective_flatten_time.strftime("%H:%M"),
                )
        else:
            self._effective_flatten_time = cfg.flatten_time
            self._effective_entry_cutoff = cfg.entry_cutoff_time

    def effective_flatten_time(self, ts_et: datetime) -> time:
        """Return flatten cutoff time for ts_et's session date."""
        if (
            self._effective_schedule_date == ts_et.date()
            and self._effective_flatten_time is not None
        ):
            return self._effective_flatten_time
        return self.session_config.flatten_time

    def effective_entry_cutoff_time(self, ts_et: datetime) -> time:
        """Return entry cutoff time for ts_et's session date."""
        if (
            self._effective_schedule_date == ts_et.date()
            and self._effective_entry_cutoff is not None
        ):
            return self._effective_entry_cutoff
        return self.session_config.entry_cutoff_time

    def should_flatten(self, now_et: datetime) -> bool:
        """Return True when mandatory flatten window is active and not yet completed."""
        ts_et = to_et(now_et)
        if self._flattened_today:
            return False
        t = ts_et.timetz().replace(tzinfo=None)
        return t >= self.effective_flatten_time(ts_et)

    async def enforce_flatten_if_due(
        self,
        now_et: datetime,
        executor: FlattenableExecutor,
        *,
        dry_run: bool = False,
        on_exit_fill: Callable[[dict[str, Any]], None] | None = None,
    ) -> bool:
        """Cancel open orders and close all positions once flatten cutoff arrives.

        Returns True only if flatten completed and all orders/positions are confirmed flat.
        """
        ts_et = to_et(now_et)
        if self._flattened_today:
            return True
        if not self.should_flatten(ts_et):
            return False

        logger.warning(
            "Mandatory 0DTE flatten triggered at %s ET (cutoff %s).",
            ts_et.strftime("%H:%M:%S"),
            self.effective_flatten_time(ts_et).strftime("%H:%M"),
        )

        if dry_run:
            for symbol in list(self._open_positions.keys()):
                pos = self._open_positions.get(symbol)
                if pos is not None:
                    exit_px = pos.mark_price
                    entry_time = pos.entry_time
                    entry_px = pos.entry_price if pos.basis_known else None
                    qty_closed = pos.qty
                    underlying = pos.underlying_symbol
                    ctype = pos.contract_type
                    realized = self.record_position_closed(
                        symbol,
                        exit_price=exit_px,
                        exit_time=ts_et,
                        is_stop_out=False,
                    )
                    if on_exit_fill is not None:
                        on_exit_fill(
                            {
                                "symbol": symbol,
                                "underlying": underlying,
                                "contract_type": ctype,
                                "qty": qty_closed,
                                "entry_time": entry_time,
                                "exit_time": ts_et,
                                "entry_price": entry_px,
                                "exit_price": exit_px,
                                "realized_pnl_usd": realized,
                                "exit_reason": "flatten",
                                "is_full_close": True,
                            }
                        )
            self._flattened_today = True
            self._save_state()
            return True

        def _try_persist(fn: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                if not self._persistence_degraded:
                    raise
                logger.error("Persistence degraded during flatten; continuing cleanup in memory: %s", exc)
                return None

        all_flat, results = await executor.flatten_all_positions()
        has_unresolved = any(r.unresolved for r in results)
        has_unpriced_fill = False
        for res in results:
            if res.filled_qty <= 0:
                continue
            pos = self._open_positions.get(res.symbol)
            basis_entry = (
                (pos.entry_price if pos.basis_known else None)
                if pos is not None
                else res.position_entry_price
            )
            inferred_dir = 1 if res.side.lower() == "sell" else -1
            direction = (
                pos.direction
                if pos is not None
                else (res.position_direction if res.position_direction in (1, -1) else inferred_dir)
            )
            broker_ids = list(
                dict.fromkeys([*(res.order_chain or ()), *([res.order_id] if res.order_id else [])])
            )
            if res.avg_fill_price is None:
                has_unpriced_fill = True
                order_key = f"pending-price-{res.order_id or res.symbol}"
                _try_persist(
                    self.record_unpriced_exit_fill,
                    res.symbol,
                    order_key=order_key,
                    side=res.side,
                    filled_qty=res.filled_qty,
                    order_id=res.order_id,
                    is_stop_out=False,
                    entry_price=basis_entry,
                    direction=direction,
                    order_chain=broker_ids or None,
                    clear_intent_key=res.client_order_id,
                )
                logger.warning(
                    "Flatten fill for %s x%d missing avg_fill_price; reduced exposure and holding pending for accounting.",
                    res.symbol,
                    res.filled_qty,
                )
                continue
            if pos is not None:
                prior_qty = pos.qty
                pos_entry_time = pos.entry_time
                pos_underlying = pos.underlying_symbol
                pos_ctype = pos.contract_type
                pos_entry_px = pos.entry_price if pos.basis_known else None
                exit_ts = res.filled_at or ts_et
                realized = _try_persist(
                    self.record_partial_exit,
                    res.symbol,
                    filled_qty=res.filled_qty,
                    exit_price=res.avg_fill_price,
                    exit_time=exit_ts,
                    is_stop_out=False,
                    broker_order_ids=broker_ids,
                    clear_intent_key=res.client_order_id,
                )
                if on_exit_fill is not None and realized is not None:
                    is_full_close = res.filled_qty >= prior_qty
                    on_exit_fill(
                        {
                            "symbol": res.symbol,
                            "underlying": pos_underlying,
                            "contract_type": pos_ctype,
                            "qty": res.filled_qty,
                            "entry_time": pos_entry_time,
                            "exit_time": exit_ts,
                            "entry_price": pos_entry_px,
                            "exit_price": res.avg_fill_price,
                            "realized_pnl_usd": realized,
                            "exit_reason": "flatten" if is_full_close else "partial:flatten",
                            "is_full_close": is_full_close,
                        }
                    )
            elif basis_entry is not None:
                exit_ts = res.filled_at or ts_et
                persisted_entry_time = self.get_persisted_entry_time(res.symbol)
                realized = _try_persist(
                    self.record_fill_pnl,
                    res.symbol,
                    filled_qty=res.filled_qty,
                    fill_price=res.avg_fill_price,
                    entry_price=basis_entry,
                    direction=direction,
                    exit_time=exit_ts,
                    is_stop_out=False,
                    broker_order_ids=broker_ids,
                    clear_intent_key=res.client_order_id,
                )
                if on_exit_fill is not None and realized is not None:
                    on_exit_fill(
                        {
                            "symbol": res.symbol,
                            "qty": res.filled_qty,
                            "entry_time": persisted_entry_time or exit_ts,
                            "exit_time": exit_ts,
                            "entry_price": basis_entry,
                            "exit_price": res.avg_fill_price,
                            "realized_pnl_usd": realized,
                            "exit_reason": "flatten",
                            "is_full_close": True,
                        }
                    )
            else:
                logger.warning(
                    "Flatten fill for untracked %s x%d @ %.2f lacked cost basis; recording completion without PnL.",
                    res.symbol,
                    res.filled_qty,
                    res.avg_fill_price,
                )
                self._accounting_incomplete = True
                if res.client_order_id:
                    self._active_order_identities.pop(res.client_order_id, None)
                if broker_ids:
                    self._mark_order_key_processed(None, broker_ids)
                self._decrement_owned_qty_for_untracked_exit(res.symbol.upper(), res.filled_qty)

        if (
            all_flat
            and not has_unresolved
            and not has_unpriced_fill
            and not self.has_unresolved_orders
            and not self.has_active_order_identities
        ):
            self._open_positions.clear()
            self._position_entry_times.clear()
            self._position_ratchet_state.clear()
            self._owned_position_symbols.clear()
            self._owned_position_qtys.clear()
            self._owned_position_entry_prices.clear()
            self._owned_position_directions.clear()
            self._flattened_today = True
            _try_persist(self._save_state)
            logger.info("Mandatory flatten completed; all positions and orders confirmed flat.")
            return True

        _try_persist(self._save_state)
        logger.error("Mandatory flatten incomplete or unresolved orders remain. Will retry.")
        return False

    def compute_contract_qty(
        self,
        option_limit_price: float,
        *,
        stop_loss_pct: float | None = None,
    ) -> int:
        """Compute integer contract count via notional cap or risk-to-stop sizing."""
        if option_limit_price <= 0.0 or not math.isfinite(option_limit_price):
            return 0
        contract_cost_usd = option_limit_price * 100.0
        notional_cap = int(self.risk_config.max_position_size_usd // contract_cost_usd)
        if (
            self.risk_config.sizing_mode != "risk_to_stop"
            or stop_loss_pct is None
            or stop_loss_pct <= 0.0
        ):
            return notional_cap

        risk_per_contract = contract_cost_usd * stop_loss_pct
        if risk_per_contract <= 0.0:
            return notional_cap
        risk_qty = int(self.risk_config.risk_per_trade_usd // risk_per_contract)
        remaining_loss_usd = max(0.0, self.risk_config.max_daily_loss_usd + self.daily_pnl_usd)
        headroom_qty = int(remaining_loss_usd // risk_per_contract)
        return max(0, min(risk_qty, notional_cap, headroom_qty))

    def can_submit_entry(self, now_et: datetime) -> bool:
        """Side-effect-free pre-submit gate checking kill switch, flatten, and entry cutoff."""
        ts_et = to_et(now_et)
        if (
            self._kill_switch_active
            or self._flattened_today
            or self.has_unresolved_orders
            or self.has_unknown_pnl
        ):
            return False
        t = ts_et.timetz().replace(tzinfo=None)
        if not self.session_config.include_extended_hours and t < self.session_config.market_open:
            return False
        flatten_t = self.effective_flatten_time(ts_et)
        cutoff_t = self.effective_entry_cutoff_time(ts_et)
        if t >= flatten_t or t >= cutoff_t:
            return False
        return True

    def check_entry_allowed(
        self,
        now_et: datetime,
        option_limit_price: float,
        *,
        stop_loss_pct: float | None = None,
    ) -> tuple[bool, int, str]:
        """Validate all pre-trade risk checks and return (allowed, qty, reason)."""
        ts_et = to_et(now_et)
        if self._session_date is None or ts_et.date() > self._session_date:
            self.reset_session(ts_et.date())

        if self._kill_switch_active:
            return False, 0, f"Kill switch active: {self._kill_switch_reason}"

        if self.has_unresolved_orders:
            return False, 0, "Unresolved broker orders pending reconciliation."

        if self._flattened_today:
            return False, 0, "Trading halted for the day after mandatory flatten."

        if self.has_unknown_pnl:
            return False, 0, "New entries blocked: incomplete PnL accounting (unknown cost basis)."

        t = ts_et.timetz().replace(tzinfo=None)
        if not self.session_config.include_extended_hours and t < self.session_config.market_open:
            return False, 0, f"Pre-market entry blocked ({t} < {self.session_config.market_open})."

        flatten_t = self.effective_flatten_time(ts_et)
        if t >= flatten_t:
            return False, 0, f"Flatten window active ({t} >= {flatten_t})."

        cutoff_t = self.effective_entry_cutoff_time(ts_et)
        if t >= cutoff_t:
            return (
                False,
                0,
                f"Past entry cutoff ({t} >= {cutoff_t}).",
            )

        if self._cooldown_until is not None and ts_et < self._cooldown_until:
            remaining = (self._cooldown_until - ts_et).total_seconds()
            return False, 0, f"Stop-out cooldown active ({remaining:.0f}s remaining)."

        if len(self._open_positions) >= self.risk_config.max_concurrent_positions:
            return (
                False,
                0,
                f"Max concurrent positions reached ({len(self._open_positions)}/{self.risk_config.max_concurrent_positions}).",
            )

        if self.daily_pnl_usd <= -self.risk_config.max_daily_loss_usd:
            self.trigger_kill_switch(
                f"Max daily loss reached (${self.daily_pnl_usd:.2f} <= -${self.risk_config.max_daily_loss_usd:.2f})"
            )
            return False, 0, f"Max daily loss limit breached (${self.daily_pnl_usd:.2f})."

        qty = self.compute_contract_qty(option_limit_price, stop_loss_pct=stop_loss_pct)
        if qty < 1:
            if (
                self.risk_config.sizing_mode == "risk_to_stop"
                and stop_loss_pct is not None
                and stop_loss_pct > 0.0
            ):
                risk_per_contract = option_limit_price * 100.0 * stop_loss_pct
                return (
                    False,
                    0,
                    (
                        f"Risk per contract ${risk_per_contract:.2f} or cost ${option_limit_price * 100.0:.2f} "
                        f"exceeds risk budget/headroom or max_position_size_usd."
                    ),
                )
            return (
                False,
                0,
                (
                    f"Option cost ${option_limit_price * 100.0:.2f} exceeds "
                    f"max_position_size_usd ${self.risk_config.max_position_size_usd:.2f}."
                ),
            )

        return True, qty, "OK"

    def get_persisted_entry_time(self, symbol: str) -> datetime | None:
        """Return persisted ET entry_time for symbol across same-day restarts, if any."""
        raw = self._position_entry_times.get(symbol)
        if not raw:
            return None
        try:
            return to_et(datetime.fromisoformat(raw))
        except Exception:
            return None

    def get_persisted_ratchet_state(self, symbol: str) -> tuple[float | None, bool]:
        """Return persisted (high_water_mark_price, trailing_stop_active) for symbol."""
        rec = self._position_ratchet_state.get(symbol.upper())
        if not isinstance(rec, dict):
            return None, False
        hwm_raw = rec.get("high_water_mark_price")
        hwm = float(hwm_raw) if hwm_raw is not None and float(hwm_raw) > 0.0 else None
        return hwm, bool(rec.get("trailing_stop_active", False))

    def rollback_ratchet_cache(
        self,
        sym_upper: str,
        prev_payload: dict[str, Any] | None,
        failed_payload: dict[str, Any] | None = None,
    ) -> None:
        """Restore prior ratchet cache record after failed save so subsequent ticks retry."""
        if failed_payload is not None and self._position_ratchet_state.get(sym_upper) != failed_payload:
            return
        if prev_payload is None:
            self._position_ratchet_state.pop(sym_upper, None)
        else:
            self._position_ratchet_state[sym_upper] = prev_payload

    def sync_position_ratchet(
        self,
        position: ManagedPosition,
        *,
        persist: bool = True,
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any], dict[str, Any]] | None:
        """Update cached HWM/trailing ratchet state; persist inline or return off-loop snapshot."""
        if position.symbol not in self._open_positions:
            return None
        sym_upper = position.symbol.upper()
        payload = {
            "high_water_mark_price": (
                float(position.high_water_mark_price)
                if position.high_water_mark_price is not None and position.high_water_mark_price > 0.0
                else None
            ),
            "trailing_stop_active": bool(position.trailing_stop_active),
        }
        prev_payload = copy.deepcopy(self._position_ratchet_state.get(sym_upper))
        if prev_payload == payload:
            return None
        self._position_ratchet_state[sym_upper] = payload
        if not persist:
            if self._state_path is None:
                return None
            return (sym_upper, prev_payload, payload, self.build_state_payload())
        try:
            self._save_state()
        except Exception as exc:
            self.rollback_ratchet_cache(sym_upper, prev_payload, payload)
            if not self._persistence_degraded:
                raise
            logger.error("Persistence degraded while syncing ratchet for %s: %s", position.symbol, exc)
        return None

    def check_daily_loss_breached(self) -> bool:
        """Return True (and trip kill switch) if realized + unrealized PnL breaches limit."""
        if self.daily_pnl_usd <= -self.risk_config.max_daily_loss_usd:
            self.trigger_kill_switch(
                f"Max daily loss reached (${self.daily_pnl_usd:.2f} <= -${self.risk_config.max_daily_loss_usd:.2f})"
            )
            return True
        return False
