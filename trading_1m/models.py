"""Shared typed data models and timezone helpers for the SPY 1m trading bot."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
import math
from typing import Any
from zoneinfo import ZoneInfo

ET_TZ = ZoneInfo("America/New_York")


def to_et(dt: datetime) -> datetime:
    """Normalize an aware datetime to America/New_York, rejecting naive datetimes."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"Datetime must be timezone-aware, got naive datetime: {dt!r}")
    return dt.astimezone(ET_TZ)


class SignalType(str, Enum):
    """Trading action signal produced by a strategy."""

    BUY_CALL = "BUY_CALL"
    BUY_PUT = "BUY_PUT"
    EXIT = "EXIT"
    HOLD = "HOLD"


class OptionSideType(str, Enum):
    """Option contract right (call or put)."""

    CALL = "CALL"
    PUT = "PUT"


@dataclass(frozen=True)
class BarData:
    """Normalized 1-minute OHLCV bar anchored in America/New_York."""

    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: float | None = None
    trade_count: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", to_et(self.timestamp))

    @property
    def minute_key(self) -> datetime:
        """Return minute-truncated ET timestamp used for bar deduplication."""
        return self.timestamp.replace(second=0, microsecond=0)

    @property
    def session_date(self) -> date:
        """Return calendar date in America/New_York."""
        return self.timestamp.date()

    @property
    def typical_price(self) -> float:
        """Return HLC/3 fallback price when exchange bar VWAP is absent."""
        return (self.high + self.low + self.close) / 3.0


@dataclass(frozen=True)
class IndicatorSnapshot:
    """Session-anchored VWAP, standard deviation bands, and RVOL snapshot."""

    bar: BarData
    session_date: date
    bar_index: int
    vwap: float
    vwap_std: float
    upper_1sigma: float
    lower_1sigma: float
    upper_2sigma: float
    lower_2sigma: float
    rvol: float | None
    avg_volume: float | None
    cum_volume: float
    tod_rvol: float | None = None
    atr_1m: float | None = None
    vwap_slope: float | None = None
    ema_5m_trend: int = 0
    vwap_cross_count_30m: int = 0


@dataclass(frozen=True)
class Signal:
    """Signal emitted by a strategy with diagnostic metadata."""

    signal_type: SignalType
    timestamp: datetime
    symbol: str
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", to_et(self.timestamp))


@dataclass(frozen=True)
class OptionContractCandidate:
    """Candidate SPY option contract filtered for DTE, strike, and liquidity."""

    symbol: str
    underlying_symbol: str
    contract_type: OptionSideType
    strike_price: float
    expiration_date: date
    open_interest: int
    dte: int


@dataclass(frozen=True)
class OptionQuote:
    """Top-of-book quote for an option contract."""

    symbol: str
    bid_price: float
    ask_price: float
    bid_size: int
    ask_size: int
    timestamp: datetime | None = None
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    implied_volatility: float | None = None

    def __post_init__(self) -> None:
        if self.timestamp is not None:
            object.__setattr__(self, "timestamp", to_et(self.timestamp))

    @property
    def is_valid(self) -> bool:
        """Return True when quote has finite positive two-sided markets."""
        return (
            math.isfinite(self.bid_price)
            and math.isfinite(self.ask_price)
            and self.bid_price > 0.0
            and self.ask_price >= self.bid_price
            and self.bid_size > 0
            and self.ask_size > 0
        )

    @property
    def mid_price(self) -> float:
        """Return quote midpoint."""
        return self.bid_price + (self.ask_price - self.bid_price) / 2.0

    @property
    def spread(self) -> float:
        """Return absolute bid-ask spread."""
        return max(0.0, self.ask_price - self.bid_price)

    @property
    def spread_pct(self) -> float:
        """Return bid-ask spread divided by midpoint (inf if midpoint <= 0)."""
        mid = self.mid_price
        if mid <= 0.0:
            return float("inf")
        return self.spread / mid


@dataclass
class ManagedPosition:
    """Open option position tracked by the bot and risk manager."""

    symbol: str
    underlying_symbol: str
    contract_type: OptionSideType
    qty: int
    entry_price: float
    entry_time: datetime
    current_price: float | None = None
    entry_order_id: str | None = None
    direction: int = 1
    signal_timestamp: datetime | None = None
    basis_known: bool = True
    high_water_mark_price: float | None = None
    trailing_stop_active: bool = False
    last_mark_timestamp: datetime | None = None

    def __post_init__(self) -> None:
        self.entry_time = to_et(self.entry_time)
        if self.direction not in (1, -1):
            raise ValueError(f"ManagedPosition direction must be 1 or -1, got {self.direction}")
        if self.signal_timestamp is not None:
            self.signal_timestamp = to_et(self.signal_timestamp)
        if self.last_mark_timestamp is not None:
            self.last_mark_timestamp = to_et(self.last_mark_timestamp)
        if self.high_water_mark_price is None:
            candidates = [
                p
                for p in (self.current_price, self.entry_price if self.basis_known else None)
                if p is not None and math.isfinite(p) and p > 0.0
            ]
            if candidates:
                self.high_water_mark_price = max(candidates) if self.direction > 0 else min(candidates)

    def update_mark(
        self,
        price: float,
        *,
        quote_timestamp: datetime | None = None,
    ) -> bool:
        """Update current mark price and ratchet high-water mark price if not out-of-order."""
        if not math.isfinite(price) or price < 0.0:
            raise ValueError(f"Mark price must be finite and non-negative, got {price!r}")
        if quote_timestamp is not None:
            ts = to_et(quote_timestamp)
            if self.last_mark_timestamp is not None and ts < self.last_mark_timestamp:
                return False
            self.last_mark_timestamp = ts
        self.current_price = price
        if price <= 0.0:
            return True
        if self.high_water_mark_price is None:
            base = self.entry_price if (self.basis_known and self.entry_price > 0.0) else price
            self.high_water_mark_price = max(base, price) if self.direction > 0 else min(base, price)
        elif self.direction > 0:
            self.high_water_mark_price = max(self.high_water_mark_price, price)
        else:
            self.high_water_mark_price = min(self.high_water_mark_price, price)
        return True

    def merge_fill(self, added_qty: int, fill_price: float, fill_time: datetime) -> None:
        """Merge an additional fill into the same contract using weighted-average cost basis."""
        if added_qty <= 0:
            return
        total_qty = self.qty + added_qty
        if self.basis_known:
            self.entry_price = ((self.entry_price * self.qty) + (fill_price * added_qty)) / total_qty
        else:
            self.entry_price = 0.0
        self.qty = total_qty
        norm_time = to_et(fill_time)
        if norm_time < self.entry_time:
            self.entry_time = norm_time
        self.update_mark(fill_price)

    @property
    def cost_basis_usd(self) -> float:
        """Total dollar cost basis (100 multiplier per option contract)."""
        if not self.basis_known:
            return 0.0
        return self.entry_price * self.qty * 100.0

    @property
    def mark_price(self) -> float:
        """Current mark price, falling back to entry price before first quote."""
        if self.current_price is not None:
            return self.current_price
        return self.entry_price if self.basis_known else 0.0

    @property
    def unrealized_pnl_usd(self) -> float:
        """Unrealized PnL in USD assuming 100 shares per contract."""
        if not self.basis_known:
            return 0.0
        return (self.mark_price - self.entry_price) * self.qty * 100.0 * self.direction

    @property
    def unrealized_pnl_pct(self) -> float:
        """Unrealized PnL fraction relative to entry price."""
        if not self.basis_known or self.entry_price <= 0.0:
            return 0.0
        return ((self.mark_price - self.entry_price) / self.entry_price) * self.direction


@dataclass(frozen=True)
class ExecutionResult:
    """Outcome of a limit order lifecycle (submission, replaces, fills)."""

    success: bool
    symbol: str
    side: str
    requested_qty: int
    filled_qty: int
    avg_fill_price: float | None
    order_id: str | None
    status: str
    attempts: int
    reason: str = ""
    unresolved: bool = False
    filled_at: datetime | None = None
    order_chain: tuple[str, ...] = ()
    position_entry_price: float | None = None
    position_direction: int = 1
    client_order_id: str | None = None

    def __post_init__(self) -> None:
        if self.filled_at is not None:
            object.__setattr__(self, "filled_at", to_et(self.filled_at))
