"""Core data contracts shared by every module.

These types are the vocabulary the whole system speaks. Nothing here imports a
broker library — broker-specific types must never leak upward (spec R-7.4).

Spec references:
  - §4          data contracts
  - R-8.2       signals carry SL/TP (the risk manager rejects signals without them)
  - R-12.1      order intents carry a client-side unique id (idempotency)
  - R-13.4      timezone-aware UTC timestamps
  - R-10.12     lot sizes round DOWN to the broker's lot step
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Protocol

__all__ = [
    "Direction",
    "OrderType",
    "Timeframe",
    "BrokerStatus",
    "utcnow",
    "Candle",
    "Tick",
    "Signal",
    "OrderIntent",
    "OrderResult",
    "Position",
    "AccountState",
    "SymbolInfo",
    "BrokerHealth",
    "HoldingView",
    "QuoteView",
    "AssetSpecView",
]


# --------------------------------------------------------------------------- #
# Time
# --------------------------------------------------------------------------- #

def utcnow() -> datetime:
    """Timezone-aware UTC 'now'. Never use naive ``datetime.utcnow()`` (R-13.4)."""
    return datetime.now(timezone.utc)


def _require_utc(value: datetime, field_name: str) -> datetime:
    """Validate that ``value`` is timezone-aware, and normalise it to UTC."""
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            f"{field_name} must be timezone-aware (R-13.4); "
            f"got naive datetime {value!r}. Use core.contracts.utcnow()."
        )
    return value.astimezone(timezone.utc)


# --------------------------------------------------------------------------- #
# Enumerations
# --------------------------------------------------------------------------- #

class Direction(str, Enum):
    LONG = "long"
    SHORT = "short"
    FLAT = "flat"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"


class Timeframe(str, Enum):
    """Timeframes in scope. H4 and D1 are the FX trading timeframes (D-005);
    M15 and M5 support intraday analysis and US-equity ORB research."""

    M5 = "M5"
    M15 = "M15"
    H1 = "H1"
    H4 = "H4"
    D1 = "D1"

    @property
    def seconds(self) -> int:
        return {"M5": 300, "M15": 900, "H1": 3600, "H4": 14400, "D1": 86400}[self.value]


class BrokerStatus(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DISCONNECTED = "disconnected"


# --------------------------------------------------------------------------- #
# Market data
# --------------------------------------------------------------------------- #

@dataclass(frozen=True, slots=True)
class Candle:
    """A single OHLCV bar. ``timestamp`` is the bar's opening time, in UTC."""

    symbol: str
    timeframe: Timeframe
    open: float
    high: float
    low: float
    close: float
    volume: float
    timestamp: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", self.symbol.upper())
        object.__setattr__(self, "timestamp", _require_utc(self.timestamp, "Candle.timestamp"))
        if self.high < self.low:
            raise ValueError(f"high ({self.high}) < low ({self.low})")
        for name in ("open", "close"):
            price = getattr(self, name)
            if price > self.high or price < self.low:
                raise ValueError(f"{name} ({price}) outside [low, high] = [{self.low}, {self.high}]")
        if self.volume < 0:
            raise ValueError(f"volume must be >= 0, got {self.volume}")

    @property
    def is_bullish(self) -> bool:
        return self.close >= self.open

    @property
    def range(self) -> float:
        return self.high - self.low


@dataclass(frozen=True, slots=True)
class Tick:
    """A quote. ``mid`` is derived, never stored, so bid/ask cannot drift out of sync."""

    symbol: str
    bid: float
    ask: float
    timestamp: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", self.symbol.upper())
        object.__setattr__(self, "timestamp", _require_utc(self.timestamp, "Tick.timestamp"))
        if self.ask < self.bid:
            raise ValueError(f"ask ({self.ask}) < bid ({self.bid})")

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return self.ask - self.bid


# --------------------------------------------------------------------------- #
# Signal
# --------------------------------------------------------------------------- #

@dataclass(frozen=True, slots=True)
class Signal:
    """Strategy output. Not an order — the risk manager may veto or resize it.

    R-8.2: a directional signal MUST carry both ``suggested_sl`` and
    ``suggested_tp``. A ``FLAT`` signal is an exit instruction and may omit them.
    """

    symbol: str
    direction: Direction
    strength: float
    timeframe: Timeframe
    strategy_id: str
    timestamp: datetime
    suggested_sl: float | None = None
    suggested_tp: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", self.symbol.upper())
        object.__setattr__(self, "timestamp", _require_utc(self.timestamp, "Signal.timestamp"))
        if not 0.0 <= self.strength <= 1.0:
            raise ValueError(f"strength must be within [0, 1], got {self.strength}")
        if not self.strategy_id:
            raise ValueError("strategy_id is required")
        if self.direction in (Direction.LONG, Direction.SHORT):
            if self.suggested_sl is None or self.suggested_tp is None:
                raise ValueError(
                    f"directional signal for {self.symbol} must carry suggested_sl and "
                    f"suggested_tp (R-8.2); the risk manager rejects signals without them."
                )
            if self.suggested_sl <= 0 or self.suggested_tp <= 0:
                raise ValueError("suggested_sl / suggested_tp must be positive prices")


# --------------------------------------------------------------------------- #
# Orders
# --------------------------------------------------------------------------- #

@dataclass(frozen=True, slots=True)
class OrderIntent:
    """A risk-approved request to trade. ``client_order_id`` is the idempotency
    key: a retry after a network blip must reuse it, never mint a new one (R-12.1).
    """

    client_order_id: str
    symbol: str
    direction: Direction
    size: float
    order_type: OrderType
    strategy_id: str
    signal_id: str
    created_at: datetime
    sl: float | None = None
    tp: float | None = None
    limit_price: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", self.symbol.upper())
        object.__setattr__(self, "created_at", _require_utc(self.created_at, "OrderIntent.created_at"))
        if not self.client_order_id:
            raise ValueError("client_order_id is required (R-12.1)")
        if self.direction is Direction.FLAT:
            raise ValueError("OrderIntent cannot be FLAT; closing a position uses close_position()")
        if self.size <= 0:
            raise ValueError(f"size must be > 0, got {self.size}")
        if not self.strategy_id or not self.signal_id:
            raise ValueError("strategy_id and signal_id are required")


class OrderStatus(str, Enum):
    """Where an order actually got to.

    The contract used to carry only ``success``/``failure``, which **cannot express the
    state every market order passes through**: validated and accepted, awaiting the fill.
    cTrader reports that as ``ProtoOAExecutionType.ORDER_ACCEPTED`` (2) — a distinct event
    from ``ORDER_FILLED`` (3) — and the accepted event genuinely carries no fill price,
    because no fill has happened yet.

    That gap is what made the adapter raise ``ValueError`` from inside a path it believed
    was succeeding. Adding the state is the fix; the raise was only the symptom.
    """

    FILLED = "filled"          # fully executed; ticket and fill price known
    PARTIAL = "partial"        # some volume executed, the remainder outstanding
    ACCEPTED = "accepted"      # passed validation and executing; outcome not yet known
    REJECTED = "rejected"      # refused by the server
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    #: No terminal event arrived inside the deadline. This is **not** a failure — the
    #: order may still fill — so it must not be recorded as one.
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"

    @property
    def is_filled(self) -> bool:
        return self is OrderStatus.FILLED

    @property
    def is_terminal(self) -> bool:
        """Whether the outcome is settled. ``ACCEPTED`` and ``PARTIAL`` are not."""
        return self not in (OrderStatus.ACCEPTED, OrderStatus.PARTIAL)

    @property
    def needs_reconciliation(self) -> bool:
        """States where the broker may hold a position we have not confirmed.

        Every one of these MUST be resolved by reading broker state rather than by
        assuming the submission failed (R-12.2).
        """
        return self in (OrderStatus.ACCEPTED, OrderStatus.PARTIAL, OrderStatus.TIMEOUT,
                        OrderStatus.UNKNOWN)


@dataclass(frozen=True, slots=True)
class OrderResult:
    """Outcome of a submission.

    ``success`` is retained as the coarse signal (True only for a full fill), but
    ``status`` is the one to branch on: "not filled yet" and "rejected" are different
    situations that need different handling, and collapsing them is how an engine ends up
    either ignoring a live position or retrying into a double fill.
    """

    client_order_id: str
    success: bool
    status: OrderStatus = OrderStatus.UNKNOWN
    ticket: int | None = None
    fill_price: float | None = None
    filled_size: float | None = None
    requested_size: float | None = None
    error_code: int | None = None
    error_msg: str | None = None
    #: How many execution events were consumed — useful when diagnosing a state machine.
    events_seen: int = 0
    timestamp: datetime = field(default_factory=utcnow)

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", _require_utc(self.timestamp, "OrderResult.timestamp"))

        if self.success != self.status.is_filled:
            raise ValueError(
                f"success={self.success} contradicts status={self.status.value}; "
                f"success is True only for a full fill"
            )

        if self.status is OrderStatus.FILLED:
            if self.ticket is None or self.fill_price is None:
                raise ValueError("a filled OrderResult must carry ticket and fill_price")
        elif self.status in (OrderStatus.ACCEPTED, OrderStatus.PARTIAL):
            # A ticket is required — the order exists and has an identity — but a fill
            # price is NOT, because no fill has occurred.
            if self.ticket is None:
                raise ValueError(f"an {self.status.value} OrderResult must carry a ticket")
        elif not self.error_msg:
            raise ValueError(f"a {self.status.value} OrderResult must carry error_msg")


@dataclass(frozen=True, slots=True)
class Position:
    ticket: int
    symbol: str
    direction: Direction
    size: float
    open_price: float
    open_time: datetime
    sl: float | None = None
    tp: float | None = None
    unrealized_pl: float = 0.0
    strategy_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", self.symbol.upper())
        object.__setattr__(self, "open_time", _require_utc(self.open_time, "Position.open_time"))
        if self.size <= 0:
            raise ValueError(f"size must be > 0, got {self.size}")
        if self.direction is Direction.FLAT:
            raise ValueError("a position cannot be FLAT")

    @property
    def has_stop_loss(self) -> bool:
        """R-10.1: no naked positions, ever."""
        return self.sl is not None


# --------------------------------------------------------------------------- #
# Account & instrument
# --------------------------------------------------------------------------- #

@dataclass(frozen=True, slots=True)
class AccountState:
    """Point-in-time account snapshot. ``margin_level`` is derived, not stored."""

    balance: float
    equity: float
    margin: float
    free_margin: float
    currency: str = "NZD"
    timestamp: datetime = field(default_factory=utcnow)

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", _require_utc(self.timestamp, "AccountState.timestamp"))
        object.__setattr__(self, "currency", self.currency.upper())
        if self.margin < 0:
            raise ValueError("margin cannot be negative")

    @property
    def margin_level(self) -> float | None:
        """Equity/margin as a percentage, or None when no margin is in use."""
        if self.margin <= 0:
            return None
        return self.equity / self.margin * 100.0

    @property
    def margin_usage_pct(self) -> float:
        """Margin as a percentage of equity — capped at 25% by R-10.10."""
        if self.equity <= 0:
            return float("inf")
        return self.margin / self.equity * 100.0


@dataclass(frozen=True, slots=True)
class SymbolInfo:
    """Broker-supplied instrument specification.

    ``lot_step``/``min_lot`` are what make R-10.15 (refuse rather than oversize)
    mechanically checkable — they define the coarsest position the broker accepts.
    """

    symbol: str
    digits: int
    pip_size: float
    lot_step: float
    min_lot: float
    max_lot: float
    contract_size: float
    quote_currency: str
    spread_pips: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", self.symbol.upper())
        object.__setattr__(self, "quote_currency", self.quote_currency.upper())
        if self.min_lot <= 0:
            raise ValueError("min_lot must be > 0")
        if self.lot_step <= 0:
            raise ValueError("lot_step must be > 0")
        if self.max_lot < self.min_lot:
            raise ValueError(f"max_lot ({self.max_lot}) < min_lot ({self.min_lot})")

    def round_lots_down(self, lots: float) -> float:
        """Round ``lots`` down to the broker's step. Never round up (R-10.12)."""
        if lots <= 0:
            return 0.0
        steps = math.floor(lots / self.lot_step)
        return round(steps * self.lot_step, 8)

    def is_tradeable_size(self, lots: float) -> bool:
        """True when ``lots`` is a legal, in-range size for this instrument."""
        return self.min_lot <= lots <= self.max_lot

    def pip_value_per_lot(self, account_currency: str = "USD") -> float:
        """Value of one pip for one standard lot, in ``account_currency``.

        Exact only when the quote currency matches the account currency; the
        cross-rate conversion is applied by the risk manager (Phase 5).
        """
        per_lot = self.pip_size * self.contract_size
        if self.quote_currency == account_currency.upper():
            return per_lot
        return per_lot  # conversion deferred; documented, not silently wrong


@dataclass(frozen=True, slots=True)
class BrokerHealth:
    """Broker-neutral health contract (R-7.4). Every adapter returns this."""

    status: BrokerStatus
    message: str = ""
    latency_ms: float | None = None
    timestamp: datetime = field(default_factory=utcnow)

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", _require_utc(self.timestamp, "BrokerHealth.timestamp"))

    @property
    def is_usable(self) -> bool:
        return self.status is BrokerStatus.HEALTHY


# --------------------------------------------------------------------------- #
# Broker-neutral portfolio/market views (R-7.4)
# --------------------------------------------------------------------------- #

class HoldingView(Protocol):
    """Read-only position view used by broker-agnostic portfolio strategies."""

    @property
    def qty(self) -> float: ...

    @property
    def market_value(self) -> float: ...

    @property
    def current_price(self) -> float: ...


class QuoteView(Protocol):
    """Read-only top-of-book quote view used by spread guards."""

    @property
    def spread_bps(self) -> float: ...


class AssetSpecView(Protocol):
    """Read-only asset capability view (tradable / fractional support)."""

    @property
    def tradable(self) -> bool: ...

    @property
    def fractionable(self) -> bool: ...
