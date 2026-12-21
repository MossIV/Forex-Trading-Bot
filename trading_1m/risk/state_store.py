"""Cross-process state file locking, atomic JSON persistence, and conflict recovery."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import time as time_module
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..config import BrokerConfig
from ..models import to_et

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


class StateStoreMixin:
    """JSON state persistence, atomic writes, and fail-closed conflict merging."""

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

    def build_state_payload(self) -> dict[str, Any]:
        """Build a deep-copied, thread-safe snapshot payload of persisted risk state."""
        return copy.deepcopy(
            {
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
                "position_ratchet_state": dict(sorted(self._position_ratchet_state.items())),
                "processed_reconciled_keys": self._processed_reconciled_keys,
                "processed_broker_order_ids": self._processed_broker_order_ids,
                "owned_position_symbols": sorted(self._owned_position_symbols),
                "owned_position_qtys": dict(sorted(self._owned_position_qtys.items())),
                "owned_position_entry_prices": dict(sorted(self._owned_position_entry_prices.items())),
                "owned_position_directions": dict(sorted(self._owned_position_directions.items())),
                "accounting_incomplete": self._accounting_incomplete,
            }
        )

    def write_state_payload(self, payload: dict[str, Any]) -> None:
        """Atomically persist a previously snapshotted state payload."""
        if self._state_path is None:
            return
        persist_lock = getattr(self, "_persist_lock", None)
        guard = persist_lock if persist_lock is not None else nullcontext()
        with guard:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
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

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        self.write_state_payload(self.build_state_payload())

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

        try:
            for sym, rec in dict(other.get("position_ratchet_state") or {}).items():
                if not sym or not isinstance(rec, dict):
                    continue
                sym_u = str(sym).upper()
                cur_rec = self._position_ratchet_state.get(sym_u) or {}
                cur_hwm = cur_rec.get("high_water_mark_price")
                oth_hwm_raw = rec.get("high_water_mark_price")
                oth_hwm = float(oth_hwm_raw) if oth_hwm_raw is not None and float(oth_hwm_raw) > 0.0 else None
                direction = self._owned_position_directions.get(sym_u, 1)
                if cur_hwm is not None and oth_hwm is not None:
                    merged_hwm = max(float(cur_hwm), oth_hwm) if direction >= 0 else min(float(cur_hwm), oth_hwm)
                else:
                    merged_hwm = cur_hwm if cur_hwm is not None else oth_hwm
                merged_trailing = bool(cur_rec.get("trailing_stop_active", False)) or bool(
                    rec.get("trailing_stop_active", False)
                )
                self._position_ratchet_state[sym_u] = {
                    "high_water_mark_price": merged_hwm,
                    "trailing_stop_active": merged_trailing,
                }
        except Exception as exc:
            logger.error("Failed to merge legacy position_ratchet_state: %s", exc)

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
            loaded_ratchets: dict[str, dict[str, Any]] = {}
            for sym, rec in (raw.get("position_ratchet_state") or {}).items():
                if not sym or not isinstance(rec, dict):
                    continue
                hwm_raw = rec.get("high_water_mark_price")
                hwm_val = float(hwm_raw) if hwm_raw is not None and float(hwm_raw) > 0.0 else None
                loaded_ratchets[str(sym).upper()] = {
                    "high_water_mark_price": hwm_val,
                    "trailing_stop_active": bool(rec.get("trailing_stop_active", False)),
                }
            self._position_ratchet_state = loaded_ratchets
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

    def _snapshot_pnl_state(self) -> dict[str, Any]:
        return {
            "realized": self._realized_pnl_usd,
            "cooldown": self._cooldown_until,
            "ks": self._kill_switch_active,
            "ks_reason": self._kill_switch_reason,
            "open_positions": dict(self._open_positions),
            "pos_qtys": {k: p.qty for k, p in self._open_positions.items()},
            "entry_times": dict(self._position_entry_times),
            "ratchets": copy.deepcopy(self._position_ratchet_state),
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
        self._position_ratchet_state = snap["ratchets"]
        self._owned_position_symbols = snap["owned_syms"]
        self._owned_position_qtys = snap["owned_qtys"]
        self._owned_position_entry_prices = snap["owned_prices"]
        self._owned_position_directions = snap["owned_dirs"]
        self._unresolved_orders = snap["unresolved"]
        self._active_order_identities = snap["active_intents"]
        self._processed_reconciled_keys = snap["proc_keys"]
        self._processed_broker_order_ids = snap["proc_bids"]
        self._accounting_incomplete = snap["accounting_incomplete"]
