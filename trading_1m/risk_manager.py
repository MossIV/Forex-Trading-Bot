"""Risk guardrails, persistent daily state, API kill-switch, and 15:30 ET flatten."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import time as time_module
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from .config import BrokerConfig, RiskConfig, SessionConfig
from .models import ET_TZ, ExecutionResult, ManagedPosition, to_et

logger = logging.getLogger(__name__)


@contextmanager
def _state_file_lock(state_path: Path):
    """Cross-process advisory lock protecting multi-context read-modify-write."""
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            deadline = time_module.monotonic() + 5.0
            while True:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time_module.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring state lock {lock_path}")
                    time_module.sleep(0.01)
            try:
                yield
            finally:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def build_state_context(broker: BrokerConfig) -> str:
    """Return a non-secret state fingerprint scoping RiskManager state to mode, symbol, and key."""
    mode = "paper" if broker.paper else "live"
    symbol = broker.symbol.upper()
    key_id = broker.api_key_id.get_secret_value()
    key_hash = hashlib.sha256(key_id.encode("utf-8")).hexdigest()[:16] if key_id else "nokey"
    return f"{mode}:{symbol}:{key_hash}"


class FlattenableExecutor(Protocol):
    """Protocol for an executor capable of flattening all open option positions."""

    async def flatten_all_positions(self) -> tuple[bool, list[ExecutionResult]]: ...


class RiskManager:
    """Enforces daily loss limits, sizing, cooldowns, persistent state, and 15:30 ET flatten."""

    def __init__(
        self,
        risk_config: RiskConfig | None = None,
        session_config: SessionConfig | None = None,
        *,
        state_file: str | Path | None = None,
        state_context: str | None = None,
        legacy_state_context: str | None = None,
    ) -> None:
        self.risk_config = risk_config or RiskConfig()
        self.session_config = session_config or SessionConfig()
        resolved_state = state_file if state_file is not None else self.risk_config.state_file
        self._state_path: Path | None = Path(resolved_state) if resolved_state else None
        self._state_context: str | None = state_context
        self._legacy_state_context: str | None = legacy_state_context
        self._mirror_legacy_key: str | None = None

        self._session_date: date | None = None
        self._realized_pnl_usd: float = 0.0
        self._open_positions: dict[str, ManagedPosition] = {}
        self._cooldown_until: datetime | None = None
        self._flattened_today: bool = False
        self._kill_switch_active: bool = False
        self._kill_switch_reason: str | None = None
        self._consecutive_api_errors: int = 0
        self._unresolved_orders: dict[str, dict[str, Any]] = {}
        self._active_order_identities: dict[str, dict[str, Any]] = {}
        self._position_entry_times: dict[str, str] = {}
        self._processed_reconciled_keys: list[str] = []
        self._processed_broker_order_ids: list[str] = []
        self._owned_position_symbols: set[str] = set()
        self._owned_position_qtys: dict[str, int] = {}
        self._owned_position_entry_prices: dict[str, float] = {}
        self._owned_position_directions: dict[str, int] = {}
        self._accounting_incomplete: bool = False
        self._persistence_degraded: bool = False
        self._effective_schedule_date: date | None = None
        self._effective_entry_cutoff: time | None = None
        self._effective_flatten_time: time | None = None

        if self._state_path is not None and self._state_path.exists():
            self._load_state()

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

    def mark_accounting_incomplete(self, reason: str) -> None:
        """Flag session PnL accounting incomplete, blocking new entries until next session."""
        if not self._accounting_incomplete:
            logger.warning("Marking PnL accounting incomplete: %s", reason)
        self._accounting_incomplete = True
        self._save_state()

    def mark_persistence_degraded(self, reason: str) -> None:
        """Enter in-memory degraded persistence mode, latching kill switch without clobbering disk."""
        self._persistence_degraded = True
        if not self._kill_switch_active:
            logger.critical("PERSISTENCE DEGRADED (KILL SWITCH LATCHED): %s", reason)
        self._kill_switch_active = True
        self._kill_switch_reason = reason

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

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "state_context": self._state_context,
            "session_date": self._session_date.isoformat() if self._session_date else None,
            "realized_pnl_usd": self._realized_pnl_usd,
            "cooldown_until": self._cooldown_until.isoformat() if self._cooldown_until else None,
            "flattened_today": self._flattened_today,
            "kill_switch_active": self._kill_switch_active,
            "kill_switch_reason": self._kill_switch_reason,
            "consecutive_api_errors": self._consecutive_api_errors,
            "unresolved_orders": self._unresolved_orders,
            "active_order_identities": self._active_order_identities,
            "position_entry_times": self._position_entry_times,
            "processed_reconciled_keys": self._processed_reconciled_keys,
            "processed_broker_order_ids": self._processed_broker_order_ids,
            "owned_position_symbols": sorted(self._owned_position_symbols),
            "owned_position_qtys": dict(sorted(self._owned_position_qtys.items())),
            "owned_position_entry_prices": dict(sorted(self._owned_position_entry_prices.items())),
            "owned_position_directions": dict(sorted(self._owned_position_directions.items())),
            "accounting_incomplete": self._accounting_incomplete,
        }
        with _state_file_lock(self._state_path):
            if self._state_context is not None:
                contexts: dict[str, Any] = {}
                if self._state_path.exists():
                    try:
                        existing = json.loads(self._state_path.read_text(encoding="utf-8"))
                    except Exception as exc:
                        logger.error(
                            "Aborting state save because existing state file %s could not be read: %s",
                            self._state_path,
                            exc,
                        )
                        raise
                    if not isinstance(existing, dict):
                        raise ValueError(
                            f"Aborting state save because existing state file {self._state_path} is not a JSON object."
                        )
                    if isinstance(existing.get("contexts"), dict):
                        contexts = dict(existing["contexts"])
                    else:
                        legacy_ctx = existing.get("state_context")
                        if isinstance(legacy_ctx, str) and legacy_ctx:
                            contexts[legacy_ctx] = existing
                contexts[self._state_context] = payload
                if self._mirror_legacy_key and self._mirror_legacy_key != self._state_context:
                    contexts[self._mirror_legacy_key] = {
                        **payload,
                        "state_context": self._mirror_legacy_key,
                        "mirrored_to": self._state_context,
                    }
                file_data: dict[str, Any] = {"version": 2, "contexts": contexts}
            else:
                file_data = payload

            tmp_path = self._state_path.with_name(
                f"{self._state_path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp"
            )
            tmp_path.write_text(json.dumps(file_data, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._state_path)

    def _merge_conflicting_state(self, other: dict[str, Any]) -> None:
        """Fail closed on two persisted ledgers, quarantining disputed ownership while unioning safeguards."""
        logger.error(
            "Ambiguous persisted risk state: both current and legacy contexts exist in %s; latching kill switch.",
            self._state_path,
        )
        self._kill_switch_active = True
        self._kill_switch_reason = (
            "Ambiguous persisted risk state (current and legacy contexts both present); "
            "manual review required before trading."
        )
        try:
            other_pnl = float(other.get("realized_pnl_usd", 0.0))
            if other_pnl < self._realized_pnl_usd:
                self._realized_pnl_usd = other_pnl
        except Exception as exc:
            logger.error("Failed to parse legacy realized_pnl_usd during conflict merge: %s", exc)

        try:
            for key, info in dict(other.get("unresolved_orders") or {}).items():
                self._unresolved_orders.setdefault(key, info)
        except Exception as exc:
            logger.error("Failed to merge legacy unresolved_orders during conflict merge: %s", exc)

        try:
            for key, info in dict(other.get("active_order_identities") or {}).items():
                self._active_order_identities.setdefault(key, info)
        except Exception as exc:
            logger.error("Failed to merge legacy active_order_identities during conflict merge: %s", exc)

        try:
            cur_qtys = dict(self._owned_position_qtys)
            other_qtys: dict[str, int] = {}
            for sym, q in dict(other.get("owned_position_qtys") or {}).items():
                if sym:
                    q_int = int(q)
                    if q_int > 0:
                        other_qtys[str(sym).upper()] = q_int
            all_owned_syms = (
                set(self._owned_position_symbols)
                | set(cur_qtys.keys())
                | {str(s).upper() for s in (other.get("owned_position_symbols") or []) if s}
                | set(other_qtys.keys())
            )
            for sym in all_owned_syms:
                q_cur = cur_qtys.get(sym, 0)
                q_other = other_qtys.get(sym, 0)
                agreed = min(q_cur, q_other)
                if q_cur != q_other:
                    logger.warning(
                        "Quarantining disputed ownership for %s (current_qty=%d, legacy_qty=%d -> agreed=%d).",
                        sym,
                        q_cur,
                        q_other,
                        agreed,
                    )
                if agreed > 0:
                    self._owned_position_symbols.add(sym)
                    self._owned_position_qtys[sym] = agreed
                else:
                    self._owned_position_symbols.discard(sym)
                    self._owned_position_qtys.pop(sym, None)
                    self._owned_position_entry_prices.pop(sym, None)
                    self._owned_position_directions.pop(sym, None)
        except Exception as exc:
            logger.error("Failed to reconcile legacy ownership quantities during conflict merge: %s", exc)

        try:
            for sym, px in dict(other.get("owned_position_entry_prices") or {}).items():
                if sym and float(px) > 0.0:
                    sym_u = str(sym).upper()
                    if sym_u in self._owned_position_qtys:
                        self._owned_position_entry_prices.setdefault(sym_u, float(px))
        except Exception as exc:
            logger.error("Failed to merge legacy owned_position_entry_prices: %s", exc)

        try:
            for sym, d in dict(other.get("owned_position_directions") or {}).items():
                if sym:
                    sym_u = str(sym).upper()
                    if sym_u in self._owned_position_qtys:
                        self._owned_position_directions.setdefault(sym_u, 1 if int(d) >= 0 else -1)
        except Exception as exc:
            logger.error("Failed to merge legacy owned_position_directions: %s", exc)

        try:
            for sym, ts in dict(other.get("position_entry_times") or {}).items():
                self._position_entry_times.setdefault(sym, ts)
        except Exception as exc:
            logger.error("Failed to merge legacy position_entry_times: %s", exc)

        if bool(other.get("accounting_incomplete", False)):
            self._accounting_incomplete = True
        if not bool(other.get("flattened_today", False)):
            self._flattened_today = False

    def _load_state(self) -> None:
        assert self._state_path is not None
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            extra_raw: dict[str, Any] | None = None
            if self._state_context is not None:
                if isinstance(raw, dict) and isinstance(raw.get("contexts"), dict):
                    contexts_map = raw["contexts"]
                    ctx_data = contexts_map.get(self._state_context)
                    legacy_data = (
                        contexts_map.get(self._legacy_state_context)
                        if self._legacy_state_context
                        and self._legacy_state_context != self._state_context
                        else None
                    )
                    if not isinstance(legacy_data, dict):
                        legacy_data = None
                    if not isinstance(ctx_data, dict):
                        if legacy_data is None:
                            logger.info(
                                "No persisted risk state entry for context %s in %s; starting fresh.",
                                self._state_context,
                                self._state_path,
                            )
                            return
                        logger.warning(
                            "Migrating persisted risk state from legacy context %s to %s.",
                            self._legacy_state_context,
                            self._state_context,
                        )
                        ctx_data = legacy_data
                        self._mirror_legacy_key = self._legacy_state_context
                    elif legacy_data is not None:
                        if legacy_data.get("mirrored_to") == self._state_context:
                            self._mirror_legacy_key = self._legacy_state_context
                        else:
                            extra_raw = legacy_data
                            self._mirror_legacy_key = None
                    raw = ctx_data
                else:
                    saved_context = raw.get("state_context") if isinstance(raw, dict) else None
                    if saved_context != self._state_context:
                        logger.warning(
                            "Ignoring persisted risk state %s due to account/mode context mismatch (saved=%s current=%s); starting fresh.",
                            self._state_path,
                            saved_context,
                            self._state_context,
                        )
                        return
            self._session_date = (
                date.fromisoformat(raw["session_date"]) if raw.get("session_date") else None
            )
            self._realized_pnl_usd = float(raw.get("realized_pnl_usd", 0.0))
            self._cooldown_until = (
                to_et(datetime.fromisoformat(raw["cooldown_until"]))
                if raw.get("cooldown_until")
                else None
            )
            self._flattened_today = bool(raw.get("flattened_today", False))
            self._kill_switch_active = bool(raw.get("kill_switch_active", False))
            self._kill_switch_reason = raw.get("kill_switch_reason")
            self._consecutive_api_errors = int(raw.get("consecutive_api_errors", 0))
            self._unresolved_orders = dict(raw.get("unresolved_orders") or {})
            self._active_order_identities = dict(raw.get("active_order_identities") or {})
            self._position_entry_times = dict(raw.get("position_entry_times") or {})
            self._accounting_incomplete = bool(raw.get("accounting_incomplete", False))
            self._processed_reconciled_keys = [
                str(k) for k in (raw.get("processed_reconciled_keys") or []) if k
            ][-200:]
            self._processed_broker_order_ids = [
                str(bid) for bid in (raw.get("processed_broker_order_ids") or []) if bid
            ][-500:]
            self._owned_position_symbols = {
                str(sym).upper() for sym in (raw.get("owned_position_symbols") or []) if sym
            }
            self._owned_position_qtys = {
                str(sym).upper(): int(q)
                for sym, q in (raw.get("owned_position_qtys") or {}).items()
                if sym and int(q) > 0
            }
            self._owned_position_entry_prices = {
                str(sym).upper(): float(px)
                for sym, px in (raw.get("owned_position_entry_prices") or {}).items()
                if sym and float(px) > 0.0
            }
            self._owned_position_directions = {
                str(sym).upper(): (1 if int(d) >= 0 else -1)
                for sym, d in (raw.get("owned_position_directions") or {}).items()
                if sym
            }
            if extra_raw is not None:
                self._merge_conflicting_state(extra_raw)
            logger.info(
                "Loaded persisted risk state (session=%s realized_pnl=$%.2f flattened=%s kill_switch=%s unresolved=%d)",
                self._session_date,
                self._realized_pnl_usd,
                self._flattened_today,
                self._kill_switch_active,
                len(self._unresolved_orders),
            )
        except Exception as exc:
            logger.error("Failed to load risk state file %s: %s", self._state_path, exc)
            self._persistence_degraded = True
            self._kill_switch_active = True
            self._kill_switch_reason = f"Corrupted risk state file: {exc}"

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

    def invalidate_flatten_for_live_exposure(self) -> None:
        """Clear a restored flatten flag when broker reconciliation finds open target exposure."""
        if self._flattened_today:
            logger.warning(
                "Invalidating restored flattened_today flag because live broker exposure remains."
            )
            self._flattened_today = False
            self._save_state()

    def clear_unresolved_order(self, order_key: str) -> None:
        """Remove an order from unresolved tracking once reconciled."""
        if order_key in self._unresolved_orders:
            self._unresolved_orders.pop(order_key, None)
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
                    self.record_position_closed(
                        symbol,
                        exit_price=pos.mark_price,
                        exit_time=ts_et,
                        is_stop_out=False,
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
                _try_persist(
                    self.record_partial_exit,
                    res.symbol,
                    filled_qty=res.filled_qty,
                    exit_price=res.avg_fill_price,
                    exit_time=res.filled_at or ts_et,
                    is_stop_out=False,
                    broker_order_ids=broker_ids,
                    clear_intent_key=res.client_order_id,
                )
            elif basis_entry is not None:
                _try_persist(
                    self.record_fill_pnl,
                    res.symbol,
                    filled_qty=res.filled_qty,
                    fill_price=res.avg_fill_price,
                    entry_price=basis_entry,
                    direction=direction,
                    exit_time=res.filled_at or ts_et,
                    is_stop_out=False,
                    broker_order_ids=broker_ids,
                    clear_intent_key=res.client_order_id,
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

    def check_daily_loss_breached(self) -> bool:
        """Return True (and trip kill switch) if realized + unrealized PnL breaches limit."""
        if self.daily_pnl_usd <= -self.risk_config.max_daily_loss_usd:
            self.trigger_kill_switch(
                f"Max daily loss reached (${self.daily_pnl_usd:.2f} <= -${self.risk_config.max_daily_loss_usd:.2f})"
            )
            return True
        return False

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
        if entry_changed or key_changed or owned_changed or intent_removed:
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

    def _snapshot_pnl_state(self) -> dict[str, Any]:
        return {
            "realized": self._realized_pnl_usd,
            "cooldown": self._cooldown_until,
            "ks": self._kill_switch_active,
            "ks_reason": self._kill_switch_reason,
            "open_positions": dict(self._open_positions),
            "pos_qtys": {k: p.qty for k, p in self._open_positions.items()},
            "entry_times": dict(self._position_entry_times),
            "owned_syms": set(self._owned_position_symbols),
            "owned_qtys": dict(self._owned_position_qtys),
            "owned_prices": dict(self._owned_position_entry_prices),
            "owned_dirs": dict(self._owned_position_directions),
            "unresolved": copy.deepcopy(self._unresolved_orders),
            "active_intents": copy.deepcopy(self._active_order_identities),
            "proc_keys": list(self._processed_reconciled_keys),
            "proc_bids": list(self._processed_broker_order_ids),
            "accounting_incomplete": self._accounting_incomplete,
        }

    def _restore_pnl_state(self, snap: dict[str, Any]) -> None:
        self._realized_pnl_usd = snap["realized"]
        self._cooldown_until = snap["cooldown"]
        self._kill_switch_active = snap["ks"]
        self._kill_switch_reason = snap["ks_reason"]
        self._open_positions = snap["open_positions"]
        for k, q in snap["pos_qtys"].items():
            if k in self._open_positions:
                self._open_positions[k].qty = q
        self._position_entry_times = snap["entry_times"]
        self._owned_position_symbols = snap["owned_syms"]
        self._owned_position_qtys = snap["owned_qtys"]
        self._owned_position_entry_prices = snap["owned_prices"]
        self._owned_position_directions = snap["owned_dirs"]
        self._unresolved_orders = snap["unresolved"]
        self._active_order_identities = snap["active_intents"]
        self._processed_reconciled_keys = snap["proc_keys"]
        self._processed_broker_order_ids = snap["proc_bids"]
        self._accounting_incomplete = snap["accounting_incomplete"]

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
            or (sym_upper in self._owned_position_symbols)
            or (sym_upper in self._owned_position_qtys)
            or (sym_upper in self._owned_position_entry_prices)
            or (sym_upper in self._owned_position_directions)
        )
        self._position_entry_times.pop(symbol, None)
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
