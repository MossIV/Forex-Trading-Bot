"""Broker adapter contract.

Every broker integration MUST inherit from :class:`BrokerAdapter`. A standalone
adapter class silently breaks the orchestrator factory — this was a real bug in
the prior project (see docs/DECISIONS.md D-001, lesson 1). The ABC exists so that
mistake is impossible to make quietly.

Spec references:
  - §3.1        broker adapter responsibilities
  - R-7.1       strategies never talk to the broker; only the execution engine does
  - R-7.2       adapters inherit one ABC (enforced here)
  - R-7.4       broker-agnostic: no broker types leak upward
  - R-12.3      startup reconciliation: adopt orphans, refuse to trade until agreed
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from core.contracts import (
    AccountState,
    BrokerHealth,
    Candle,
    OrderIntent,
    OrderResult,
    Position,
    SymbolInfo,
    Timeframe,
)

__all__ = ["BrokerAdapter"]


class BrokerAdapter(ABC):
    """Abstract broker interface.

    Implementations wrap exactly one broker SDK (cTrader Open API first, per
    D-003) and are the ONLY modules permitted to import that SDK.
    """

    #: Human-readable adapter name, used in logs and the state store.
    name: str = "abstract"

    # ------------------------------------------------------------------ #
    # Connection lifecycle
    # ------------------------------------------------------------------ #

    @abstractmethod
    def connect(self) -> bool:
        """Establish a session. Returns True on success. Must be idempotent."""

    @abstractmethod
    def disconnect(self) -> None:
        """Tear down the session. Must be safe to call when already disconnected."""

    @abstractmethod
    def is_connected(self) -> bool:
        """Live connectivity check.

        Must query the underlying terminal/socket at call time. Do NOT return a
        cached flag — a cached flag was a documented bug in the prior project
        (D-001, lesson 1).
        """

    @abstractmethod
    def health(self) -> BrokerHealth:
        """Broker-neutral health verdict, includable in the system health check."""

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #

    @abstractmethod
    def get_account_state(self) -> AccountState:
        """Current balance/equity/margin snapshot."""

    @abstractmethod
    def get_symbol_info(self, symbol: str) -> SymbolInfo:
        """Instrument specification. Required by the risk manager for sizing."""

    @abstractmethod
    def get_ohlcv(
        self,
        symbol: str,
        timeframe: Timeframe,
        count: int = 500,
        end: datetime | None = None,
    ) -> list[Candle]:
        """Historical bars, oldest first. ``end`` defaults to now."""

    @abstractmethod
    def get_open_positions(self) -> list[Position]:
        """All currently open positions. Used for reconciliation (R-12.3)."""

    # ------------------------------------------------------------------ #
    # Writes
    # ------------------------------------------------------------------ #

    @abstractmethod
    def submit_order(self, intent: OrderIntent) -> OrderResult:
        """Submit a risk-approved order.

        Implementations MUST reuse ``intent.client_order_id`` as the idempotency
        key so a retry cannot double-submit (R-12.1), and MUST reconcile broker
        state after submission rather than assuming success (R-12.2).
        """

    @abstractmethod
    def modify_position(
        self,
        ticket: int,
        sl: float | None = None,
        tp: float | None = None,
    ) -> bool:
        """Amend an open position's stop-loss and/or take-profit."""

    @abstractmethod
    def close_position(self, ticket: int) -> bool:
        """Close an open position at market."""

    # ------------------------------------------------------------------ #
    # Reconciliation helper (concrete — shared behaviour)
    # ------------------------------------------------------------------ #

    def reconcile(self) -> tuple[list[Position], list[str]]:
        """Compare broker state against expectations and report discrepancies.

        Returns ``(broker_positions, issues)``. The orchestrator must not trade
        until ``issues`` is empty (R-12.3). Subclasses may override to add
        broker-specific checks; the default queries open positions.
        """
        positions = self.get_open_positions()
        issues: list[str] = []
        for position in positions:
            if not position.has_stop_loss:
                issues.append(
                    f"position {position.ticket} ({position.symbol}) has no stop-loss (R-10.1)"
                )
        return positions, issues
