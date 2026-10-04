"""Broker adapter ABC tests.

The point of these tests is regression protection for D-001 lesson 1: a broker
adapter that does NOT inherit the ABC silently breaks the orchestrator factory.
The ABC must make that failure loud.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from broker.base_adapter import BrokerAdapter
from core.contracts import (
    AccountState,
    BrokerHealth,
    BrokerStatus,
    Candle,
    Direction,
    OrderIntent,
    OrderResult,
    Position,
    SymbolInfo,
    Timeframe,
)


class FullAdapter(BrokerAdapter):
    """A complete, minimal implementation — every abstract method provided."""

    name = "full"

    def __init__(self, positions: list[Position] | None = None) -> None:
        self._positions = positions or []
        self._connected = False

    def connect(self) -> bool:
        self._connected = True
        return True

    def disconnect(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def health(self) -> BrokerHealth:
        status = BrokerStatus.HEALTHY if self._connected else BrokerStatus.DISCONNECTED
        return BrokerHealth(status=status)

    def get_account_state(self) -> AccountState:
        return AccountState(balance=3400.0, equity=3400.0, margin=0.0, free_margin=3400.0)

    def get_symbol_info(self, symbol: str) -> SymbolInfo:
        return SymbolInfo(
            symbol=symbol, digits=5, pip_size=0.0001, lot_step=0.01,
            min_lot=0.01, max_lot=100.0, contract_size=100_000.0, quote_currency="USD",
        )

    def get_ohlcv(self, symbol, timeframe, count=500, end=None) -> list[Candle]:
        return []

    def get_open_positions(self) -> list[Position]:
        return list(self._positions)

    def submit_order(self, intent: OrderIntent) -> OrderResult:
        return OrderResult(client_order_id=intent.client_order_id, success=True, ticket=1, fill_price=1.1)

    def modify_position(self, ticket, sl=None, tp=None) -> bool:
        return True

    def close_position(self, ticket) -> bool:
        return True


class IncompleteAdapter(BrokerAdapter):
    """Deliberately missing most abstract methods."""

    name = "incomplete"

    def connect(self) -> bool:
        return True


def clock(hour: int = 10) -> datetime:
    return datetime(2026, 3, 2, hour, tzinfo=timezone.utc)


class TestAbstractEnforcement:
    def test_abc_cannot_be_instantiated(self):
        with pytest.raises(TypeError):
            BrokerAdapter()  # type: ignore[abstract]

    def test_incomplete_subclass_cannot_be_instantiated(self):
        with pytest.raises(TypeError) as excinfo:
            IncompleteAdapter()  # type: ignore[abstract]
        message = str(excinfo.value)
        assert "abstract" in message.lower()

    def test_complete_subclass_instantiates(self):
        adapter = FullAdapter()
        assert isinstance(adapter, BrokerAdapter)
        assert adapter.name == "full"

    def test_adapter_is_a_broker_adapter(self):
        # The exact assertion recorded in DECISIONS.md D-001 lesson 1.
        assert issubclass(FullAdapter, BrokerAdapter)

    def test_abstract_method_set_is_stable(self):
        # Guards against someone quietly dropping a contract method.
        expected = {
            "connect", "disconnect", "is_connected", "health",
            "get_account_state", "get_symbol_info", "get_ohlcv", "get_open_positions",
            "submit_order", "modify_position", "close_position",
        }
        assert expected <= BrokerAdapter.__abstractmethods__


class TestLifecycle:
    def test_connect_and_disconnect(self):
        adapter = FullAdapter()
        assert adapter.is_connected() is False
        assert adapter.health().status is BrokerStatus.DISCONNECTED
        assert adapter.connect() is True
        assert adapter.is_connected() is True
        assert adapter.health().is_usable is True
        adapter.disconnect()
        assert adapter.is_connected() is False


class TestReconciliation:
    def test_reconcile_flags_position_without_stop_loss(self):
        naked = Position(
            ticket=7, symbol="EURUSD", direction=Direction.LONG, size=0.01,
            open_price=1.1000, open_time=clock(),
        )
        positions, issues = FullAdapter([naked]).reconcile()
        assert len(positions) == 1
        assert len(issues) == 1
        assert "no stop-loss" in issues[0]

    def test_reconcile_clean_when_every_position_has_a_stop(self):
        protected = Position(
            ticket=8, symbol="EURUSD", direction=Direction.LONG, size=0.01,
            open_price=1.1000, open_time=clock(), sl=1.0950,
        )
        positions, issues = FullAdapter([protected]).reconcile()
        assert len(positions) == 1
        assert issues == []
