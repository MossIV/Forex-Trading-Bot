"""Risk guardrails, persistent daily state, API kill-switch, and 15:30 ET flatten."""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path
import threading
from typing import Any

from .config import RiskConfig, SessionConfig
from .models import ManagedPosition
from .risk import (
    FlattenableExecutor,
    LedgerMixin,
    OrdersStateMixin,
    RiskLimitsMixin,
    StateStoreMixin,
    _state_file_lock,
    build_state_context,
)


class RiskManager(
    StateStoreMixin,
    OrdersStateMixin,
    LedgerMixin,
    RiskLimitsMixin,
):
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
        self._persist_lock = threading.Lock()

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
        self._position_ratchet_state: dict[str, dict[str, Any]] = {}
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


__all__ = [
    "FlattenableExecutor",
    "RiskManager",
    "_state_file_lock",
    "build_state_context",
]
