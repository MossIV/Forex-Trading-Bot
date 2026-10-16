"""cTrader Open API implementation of the ``BrokerAdapter`` contract.

Spec references:
  - R-7.1   only the execution engine talks to the broker
  - R-7.2   every adapter inherits the ABC
  - R-7.4   broker-agnostic: nothing cTrader-specific leaks upward
  - R-10.12 lot sizes round DOWN to the broker's step
  - R-12.1  order intents carry a client-side id (idempotency) — cTrader has
            ``clientOrderId``, so this maps directly
  - R-12.2  reconcile after submission rather than assuming success
  - D-031   the client layer, verified live

**Scaling is the thing to get right here.** cTrader transmits prices, volumes and
money as integers with implicit scales, and each has a *different* divisor:

===================================  =============================  ==================
Quantity                             Scale                          Source
===================================  =============================  ==================
trendbar prices (``low`` + deltas)   **fixed ``100000``**           constant
order prices (``stopLoss``, …)       ``10 ** digits``               symbol record
volume                               ``lotSize`` (1 lot)            symbol record
money (``balance``, ``usedMargin``)  ``10 ** moneyDigits``          trader record
===================================  =============================  ==================

They are **not** interchangeable. ``digits`` differs per symbol (EURUSD 5, USDJPY 3),
and **trendbar prices do not use it at all** — they are scaled by a fixed 100000.
Assuming ``10 ** digits`` there was right for every 5-digit pair and produced a silent
**100x error on every JPY pair**, while still looking plausible. See
``TRENDBAR_PRICE_SCALE`` and ``tests/test_trendbar_scaling.py``.

This warning existed here before the bug did, and the bug still happened — a docstring
is not a check. The parity check in ``scripts/check_bar_alignment.py`` is what caught
it, by comparing against a second source.

Order placement requires the **``trading``** scope (V23); the current token is
view-only, so ``submit_order`` cannot be exercised live yet.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol

from broker.base_adapter import BrokerAdapter
from broker.openapi_client import OpenApiClient, OpenApiError, TRENDBAR_PERIOD, TIMEFRAME_PERIOD
from broker.openapi_protocol import PayloadType
from core.pairs import split_pair
from core.contracts import (
    AccountState,
    BrokerHealth,
    BrokerStatus,
    Candle,
    Direction,
    OrderIntent,
    OrderResult,
    OrderStatus,
    OrderType as DomainOrderType,
    Position,
    SymbolInfo,
    Timeframe,
)

__all__ = [
    "OpenApiAdapter",
    "APIPayload",
    "OrderTypeCode",
    "TradeSide",
    "ExecutionType",
    "PositionStatusCode",
    "lots_to_volume",
    "volume_to_lots",
    "price_to_wire",
    "wire_to_price",
    "money_to_float",
]


# --------------------------------------------------------------------------- #
# cTrader enum values (read from the SDK's generated classes)
# --------------------------------------------------------------------------- #

class OrderTypeCode:
    MARKET = 1
    LIMIT = 2
    STOP = 3
    STOP_LIMIT = 6


class TradeSide:
    BUY = 1
    SELL = 2


class ExecutionType:
    ORDER_ACCEPTED = 2
    ORDER_FILLED = 3
    ORDER_REPLACED = 4
    ORDER_CANCELLED = 5
    ORDER_EXPIRED = 6
    ORDER_REJECTED = 7
    ORDER_CANCEL_REJECTED = 8
    ORDER_PARTIAL_FILL = 11


class PositionStatusCode:
    OPEN = 1
    CLOSED = 2
    CREATED = 3
    ERROR = 4


class OrderStatusCode:
    ACCEPTED = 1
    FILLED = 2
    REJECTED = 3
    EXPIRED = 4
    CANCELLED = 5


#: Execution events that settle an order. ORDER_ACCEPTED (2) is deliberately absent: it
#: means "passed validation", not "done", and the fill arrives in a later event.
TERMINAL_EXECUTION = frozenset({
    ExecutionType.ORDER_FILLED,
    ExecutionType.ORDER_REJECTED,
    ExecutionType.ORDER_CANCELLED,
    ExecutionType.ORDER_EXPIRED,
})

#: Execution events that are not about an order at all — account cashflows.
UNRELATED_EXECUTION = frozenset({9, 10, 12})        # SWAP, DEPOSIT_WITHDRAW, BONUS_*


class APIPayload:
    """Payload types this adapter uses beyond the protocol/client sets."""

    RECONCILE_REQ = 2124
    RECONCILE_RES = 2125
    ASSET_LIST_REQ = 2112
    ASSET_LIST_RES = 2113
    UNREALIZED_PNL_REQ = 2187
    UNREALIZED_PNL_RES = 2188
    NEW_ORDER_REQ = 2106
    AMEND_POSITION_REQ = 2110
    CLOSE_POSITION_REQ = 2111
    EXECUTION_EVENT = 2126
    ORDER_ERROR_EVENT = 2132


DOMAIN_TO_API_ORDER_TYPE = {
    DomainOrderType.MARKET: OrderTypeCode.MARKET,
    DomainOrderType.LIMIT: OrderTypeCode.LIMIT,
    DomainOrderType.STOP: OrderTypeCode.STOP,
}

#: Time in force for market orders.
GOOD_TILL_CANCEL = 2


# --------------------------------------------------------------------------- #
# Order state machine
# --------------------------------------------------------------------------- #

class _OrderTracker:
    """Follows one order's execution events to a real conclusion.

    Kept separate from the adapter so the whole state machine is testable against
    synthetic event sequences, with no socket involved. Every branch below is one of the
    ``ProtoOAExecutionType`` values, so a sequence the server can actually produce can be
    replayed in a unit test.
    """

    def __init__(
        self, *, client_order_id: str, requested_volume: int, lot_size: int,
        digits: int, requested_size: float,
    ) -> None:
        self.client_order_id = client_order_id
        self.requested_volume = requested_volume
        self.lot_size = lot_size
        self.digits = digits
        self.requested_size = requested_size

        self.order_id: int | None = None
        self.ticket: int | None = None
        self.accepted = False
        self.filled_volume = 0
        self.fill_price: float | None = None
        self.execution_type = 0
        self.error_code: str | None = None
        self.error_description: str | None = None
        self.events_seen = 0
        self.terminal = False
        #: True when an event was adopted without an identity to match it against.
        self.attribution_assumed = False

    # ------------------------------------------------------------------ #
    # Routing
    # ------------------------------------------------------------------ #

    def belongs_to_us(self, body: Mapping[str, Any]) -> bool:
        """Whether this event is about OUR order.

        Matching matters: taking whichever event arrives first means a concurrent
        submission's fill could be recorded against this order. ``clientOrderId`` is
        preferred because it is the identifier we chose; ``orderId`` is the fallback once
        the server has assigned one.

        Before either is known, an event is adopted if it carries **any** trade identity —
        an ``orderId``, a ``positionId`` or a ``dealId``. Requiring the ``order`` object
        specifically would reject a fill that arrives with only its position, which is a
        shape the server can produce.

        A **terminal failure carrying no identity at all** is also adopted. That is an
        assumption, and it is the deliberate one: swallowing a rejection and reporting a
        timeout instead would hide a real failure behind a benign-sounding word. Whether
        attribution was assumed is recorded on the tracker and surfaced in the result.
        """
        order = body.get("order") or {}
        position = body.get("position") or {}
        deal = body.get("deal") or {}

        event_client_id = order.get("clientOrderId")
        if event_client_id is not None:
            return str(event_client_id) == self.client_order_id

        event_order_id = order.get("orderId")
        if self.order_id is not None:
            return event_order_id == self.order_id

        if event_order_id is not None:
            return True
        if position.get("positionId") is not None or deal.get("dealId") is not None:
            return True

        return int(body.get("executionType", 0)) in (
            ExecutionType.ORDER_REJECTED,
            ExecutionType.ORDER_CANCELLED,
            ExecutionType.ORDER_EXPIRED,
        )

    # ------------------------------------------------------------------ #
    # The machine
    # ------------------------------------------------------------------ #

    def observe(self, body: Mapping[str, Any]) -> bool:
        """Feed one execution event in. Returns whether it belonged to this order."""
        execution_type = int(body.get("executionType", 0))
        if execution_type in UNRELATED_EXECUTION:            # SWAP / deposit / bonus
            return False
        if not self.belongs_to_us(body):
            return False

        self.events_seen += 1
        self.execution_type = execution_type
        order = body.get("order") or {}
        position = body.get("position") or {}
        deal = body.get("deal") or {}

        if self.order_id is None and not order.get("orderId") \
                and not order.get("clientOrderId"):
            # Adopted without an identity to match on. Recorded, because a later event
            # that *does* carry a different orderId could then contradict this one.
            self.attribution_assumed = True

        if self.order_id is None:
            self.order_id = order.get("orderId")
        ticket = position.get("positionId") or order.get("orderId")
        if ticket is not None:
            self.ticket = int(ticket)

        self.error_code = body.get("errorCode") or order.get("errorCode") or self.error_code

        if execution_type == ExecutionType.ORDER_ACCEPTED:
            # Not terminal. The order exists and is executing; the fill is a later event.
            self.accepted = True
            return True

        if execution_type == ExecutionType.ORDER_PARTIAL_FILL:
            self.filled_volume += int(order.get("executedVolume") or 0)
            self._capture_price(deal, position, order)
            return True

        if execution_type == ExecutionType.ORDER_FILLED:
            executed = int(order.get("executedVolume") or 0)
            self.filled_volume = executed or self.requested_volume
            self._capture_price(deal, position, order)
            self.terminal = True
            return True

        if execution_type in (ExecutionType.ORDER_REJECTED,
                              ExecutionType.ORDER_CANCELLED,
                              ExecutionType.ORDER_EXPIRED):
            self.terminal = True
            return True

        if execution_type == ExecutionType.ORDER_REPLACED:
            return True              # pending order amended; keep waiting

        return True                  # ORDER_CANCEL_REJECTED and anything new

    def observe_error(self, body: Mapping[str, Any]) -> None:
        """A validation error arrived on ``ORDER_ERROR_EVENT`` (2132).

        These carry no order identity, so attribution is assumed — but the alternative is
        worse: an unread error channel makes a rejected request indistinguishable from a
        broker that simply never answered. Measured example:

            stopLoss = 109000 -> errorCode TRADING_BAD_STOPS
                                 "should be < entry price. entry: 1.12262, SL: 109000.0"
        """
        self.error_code = str(body.get("errorCode") or self.error_code or "")
        self.error_description = str(body.get("description") or self.error_description or "")
        self.execution_type = ExecutionType.ORDER_REJECTED
        self.attribution_assumed = True
        self.events_seen += 1
        self.terminal = True

    def _capture_price(self, deal: Mapping[str, Any], position: Mapping[str, Any],
                       order: Mapping[str, Any]) -> None:
        """Take the fill price from the most trustworthy source available.

        A ``deal`` is the actual execution, so it wins. Prices are read only when
        non-zero: the acceptance event carries ``price = 0.0``, and a zero divided by the
        scale would look like a plausible tiny price rather than the absence of one.
        """
        for candidate in (deal.get("executionPrice"), position.get("price"),
                          order.get("executionPrice"), order.get("price")):
            if candidate:
                self.fill_price = wire_to_price(candidate)
                return

    # ------------------------------------------------------------------ #
    # Result
    # ------------------------------------------------------------------ #

    @property
    def status(self) -> OrderStatus:
        et = self.execution_type
        if et == ExecutionType.ORDER_FILLED:
            return OrderStatus.FILLED
        if et == ExecutionType.ORDER_REJECTED:
            return OrderStatus.REJECTED
        if et == ExecutionType.ORDER_CANCELLED:
            return OrderStatus.CANCELLED
        if et == ExecutionType.ORDER_EXPIRED:
            return OrderStatus.EXPIRED
        if et == ExecutionType.ORDER_PARTIAL_FILL:
            return OrderStatus.PARTIAL
        if self.accepted:
            # Accepted but no terminal event arrived in time. NOT a failure: the order may
            # still fill, so this demands reconciliation rather than a retry.
            return OrderStatus.ACCEPTED
        return OrderStatus.TIMEOUT

    def to_result(self) -> OrderResult:
        status = self.status
        if status is OrderStatus.FILLED:
            # A fill with no readable price is not something to report as success.
            if self.fill_price is None:
                return OrderResult(
                    client_order_id=self.client_order_id,
                    success=False,
                    status=OrderStatus.TIMEOUT,
                    ticket=self.ticket,
                    requested_size=self.requested_size,
                    events_seen=self.events_seen,
                    error_msg=(
                        "the order reported as filled but carried no readable fill price; "
                        "reconcile against broker state before acting"
                    ),
                )
            return OrderResult(
                client_order_id=self.client_order_id,
                success=True,
                status=OrderStatus.FILLED,
                ticket=self.ticket,
                fill_price=self.fill_price,
                filled_size=volume_to_lots(self.filled_volume or self.requested_volume,
                                           self.lot_size),
                requested_size=self.requested_size,
                events_seen=self.events_seen,
            )

        if status in (OrderStatus.ACCEPTED, OrderStatus.PARTIAL):
            return OrderResult(
                client_order_id=self.client_order_id,
                success=False,                     # not filled, so not "success"
                status=status,
                ticket=self.ticket,
                fill_price=self.fill_price,
                filled_size=volume_to_lots(self.filled_volume, self.lot_size),
                requested_size=self.requested_size,
                events_seen=self.events_seen,
                error_msg=(
                    f"order is {status.value} — accepted but not confirmed filled. "
                    f"Reconcile against broker state; do NOT resubmit"
                ),
            )

        detail = self.error_code or f"executionType={self.execution_type}"
        if self.error_description:
            detail = f"{detail}: {self.error_description}"
        assumed = (" [attribution assumed: the event carried no order identity]"
                   if self.attribution_assumed else "")
        return OrderResult(
            client_order_id=self.client_order_id,
            success=False,
            status=status,
            ticket=self.ticket,
            requested_size=self.requested_size,
            events_seen=self.events_seen,
            error_msg=f"order {status.value} ({detail}){assumed}",
        )


# --------------------------------------------------------------------------- #
# Scaling helpers — deliberately module-level and independently testable
# --------------------------------------------------------------------------- #

def lots_to_volume(lots: float, lot_size: int, step_volume: int) -> int:
    """Convert lots to cTrader volume, **rounding DOWN** to the volume step (R-10.12).

    Rounding up here would oversize a position past the risk budget the risk
    manager just approved.
    """
    if lots <= 0:
        return 0
    if step_volume <= 0:
        raise ValueError(f"step_volume must be positive, got {step_volume}")
    return int(math.floor((lots * lot_size) / step_volume) * step_volume)


def volume_to_lots(volume: int, lot_size: int) -> float:
    if lot_size <= 0:
        raise ValueError(f"lot_size must be positive, got {lot_size}")
    return volume / lot_size


def price_to_wire(price: float) -> float:
    """A price as it goes on the wire: **decimal, unscaled**.

    cTrader's price fields are ``double`` on both directions — ``ProtoOAPosition.price``,
    ``ProtoOAOrder.executionPrice``, ``ProtoOADeal.executionPrice`` are all declared
    ``double``, and the request fields behave the same way. Measured on the demo:

        stopLoss = 1.09     -> accepted; reads back as 1.09
        stopLoss = 109000   -> TRADING_BAD_STOPS: "should be < entry price.
                               entry: 1.12262, SL: 109000.0"

    The scaling assumption this replaces (``price x 10 ** digits``) produced a stop at
    109,000 on a pair trading at 1.12 — accepted by nothing, and silent because the
    rejection arrives on a payload type that nothing was reading.

    Only ``relativeStopLoss``/``relativeTakeProfit`` use a fixed 1/100000 scale, and they
    are not used here.
    """
    return float(price)


def wire_to_price(value: float) -> float:
    """A price as it arrives from the wire: **decimal, unscaled**.

    Applying ``10 ** digits`` to a response field is the mirror of the same mistake, and it
    is why positions read back as ``1e-05``: ``int(1.12254)`` is 1, and ``1 / 100000`` is a
    plausible-looking tiny price rather than an obvious absence of one.
    """
    return float(value)


def money_to_float(value: int, money_digits: int) -> float:
    """Money -> float. Scaled by ``moneyDigits``, which is NOT the price digits."""
    return value / (10 ** money_digits)


# --------------------------------------------------------------------------- #
# Adapter
# --------------------------------------------------------------------------- #

class ClientLike(Protocol):
    """The slice of OpenApiClient this adapter needs, so tests can inject a stub."""

    ctid_trader_account_id: int | None
    authenticated: bool

    def connect(self) -> None: ...
    def close(self) -> None: ...
    def authenticate(self, *, prefer_demo: bool = True) -> dict: ...
    def get_trader(self) -> dict: ...
    def get_symbols(self, **kwargs: Any) -> list[dict]: ...
    def get_symbols_by_id(self, symbol_ids: list[int]) -> list[dict]: ...
    def get_trendbars(self, symbol_id: int, **kwargs: Any) -> list[dict]: ...
    def get_candles(self, symbol: str, **kwargs: Any) -> list[Candle]: ...
    def subscribe_spots(self, symbol_ids: list[int]) -> None: ...
    def _send(self, payload_type: int, payload: dict | None = None) -> None: ...
    def await_message(self, payload_type: int, timeout: float | None = None) -> dict: ...


class OpenApiAdapter(BrokerAdapter):
    """BlackBull / cTrader Open API adapter."""

    name = "blackbull-openapi"

    def __init__(
        self,
        client: ClientLike | None = None,
        preload_symbols: list[str] | None = None,
        **client_kwargs: Any,
    ) -> None:
        self._client: ClientLike = client or OpenApiClient(**client_kwargs)
        self._preload_symbols = list(preload_symbols or [])
        self._symbol_index: dict[str, dict[str, Any]] = {}     # name -> {symbolId, symbolName}
        self._symbol_name_by_id: dict[int, str] = {}           # id   -> name
        self._symbol_details: dict[int, dict[str, Any]] = {}   # id   -> full record
        self._assets_by_id: dict[int, dict[str, Any]] = {}
        self._account: dict[str, Any] = {}
        #: Execution events that arrived while another order was being tracked. Parked
        #: rather than discarded, so a concurrent caller still finds them.
        self._parked_execution: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ #
    # Connection
    # ------------------------------------------------------------------ #

    def connect(self) -> bool:
        """Connect, authenticate, and index the symbol catalogue.

        Two requests, not twenty-eight. The symbol *list* is one call; full records
        (which carry ``digits``, ``lotSize``, ``minVolume``) are fetched **lazily**,
        only for symbols actually used, and cached. An earlier version pulled full
        records for all 2714 symbols in batches of 100 on connect — 28 round trips
        for data needed by six pairs, which hung the smoke test.
        """
        try:
            self._client.connect()
            self._account = self._client.authenticate() or {}
            self._load_symbol_index()
            self._load_assets()
            if self._preload_symbols:
                self._load_symbol_details(
                    [self._symbol_index[s.upper()]["symbolId"]
                     for s in self._preload_symbols if s.upper() in self._symbol_index]
                )
        except OpenApiError:
            return False
        return True

    def disconnect(self) -> None:
        self._client.close()

    def is_connected(self) -> bool:
        return bool(getattr(self._client, "authenticated", False))

    def health(self) -> BrokerHealth:
        if not self.is_connected():
            return BrokerHealth(status=BrokerStatus.DISCONNECTED, message="not authenticated")
        return BrokerHealth(status=BrokerStatus.HEALTHY, message=self.name)

    # ------------------------------------------------------------------ #
    # Catalogue
    # ------------------------------------------------------------------ #

    def _load_symbol_index(self) -> None:
        """One request: symbolId + symbolName for every symbol on the account."""
        index: dict[str, dict[str, Any]] = {}
        by_id: dict[int, str] = {}
        for record in self._client.get_symbols():
            name = record.get("symbolName")
            if not name:
                continue
            symbol_id = int(record["symbolId"])
            index[str(name).upper()] = {"symbolId": symbol_id, "symbolName": str(name)}
            by_id[symbol_id] = str(name)
        self._symbol_index = index
        self._symbol_name_by_id = by_id

    def _load_symbol_details(self, symbol_ids: list[int]) -> None:
        """Fetch and cache full records (``digits``, ``lotSize``, ``minVolume``, …).

        Batched at 50 because the symbol list carries no ``digits`` and the
        detail call is the only source; a smaller batch keeps each response modest.
        """
        wanted = [i for i in symbol_ids if i not in self._symbol_details]
        if not wanted:
            return
        for start in range(0, len(wanted), 50):
            chunk = wanted[start: start + 50]
            try:
                for record in self._client.get_symbols_by_id(chunk):
                    self._symbol_details[int(record["symbolId"])] = record
            except OpenApiError:
                continue      # a partial cache is better than none

    def _load_assets(self) -> None:
        try:
            self._client._send(APIPayload.ASSET_LIST_REQ,
                               {"ctidTraderAccountId": self._require_account()})
            reply = self._client.await_message(APIPayload.ASSET_LIST_RES)
            self._assets_by_id = {
                int(a["assetId"]): a for a in (reply.get("payload") or {}).get("asset", []) or []
            }
        except OpenApiError:
            self._assets_by_id = {}

    def _require_account(self) -> int:
        account_id = getattr(self._client, "ctid_trader_account_id", None)
        if account_id is None:
            raise OpenApiError("adapter is not connected")
        return int(account_id)

    def _symbol_record(self, symbol: str) -> dict[str, Any]:
        """Full record for a symbol, fetching details lazily on first use."""
        entry = self._symbol_index.get(symbol.upper())
        if entry is None:
            raise OpenApiError(
                f"symbol {symbol!r} is not in the catalogue — ids are broker-specific "
                f"(V17); refresh the catalogue rather than assuming"
            )
        symbol_id = entry["symbolId"]
        if symbol_id not in self._symbol_details:
            self._load_symbol_details([symbol_id])
        details = self._symbol_details.get(symbol_id)
        if details is None:
            raise OpenApiError(f"could not load symbol details for {symbol!r} (id {symbol_id})")
        merged = dict(entry)
        merged.update(details)
        return merged

    def _name_for_id(self, symbol_id: int) -> str:
        return self._symbol_name_by_id.get(symbol_id, str(symbol_id))

    @property
    def currency(self) -> str:
        asset = self._assets_by_id.get(int(self._account.get("depositAssetId", 0)))
        return (asset or {}).get("name", "") or "NZD"

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #

    def get_account_state(self) -> AccountState:
        """balance + unrealised P&L = equity; ``usedMargin`` summed = margin.

        cTrader does not send a ready-made equity/margin snapshot, so both are
        composed here. ``moneyDigits`` scales every money field and is not the
        same as the price digits.
        """
        trader = self._client.get_trader()
        money_digits = int(trader.get("moneyDigits", 2))
        balance = money_to_float(int(trader.get("balance", 0)), money_digits)

        margin = 0.0
        unrealized = 0.0
        try:
            reply = self._send_and_await(APIPayload.RECONCILE_REQ, APIPayload.RECONCILE_RES)
            for position in (reply.get("payload") or {}).get("position", []) or []:
                margin += money_to_float(int(position.get("usedMargin", 0)), money_digits)
        except OpenApiError:
            pass
        try:
            reply = self._send_and_await(APIPayload.UNREALIZED_PNL_REQ, APIPayload.UNREALIZED_PNL_RES)
            for entry in (reply.get("payload") or {}).get("positionUnrealizedPnL", []) or []:
                unrealized += money_to_float(int(entry.get("netUnrealizedPnL", 0)), money_digits)
        except OpenApiError:
            pass

        equity = balance + unrealized
        return AccountState(
            balance=balance,
            equity=equity,
            margin=margin,
            free_margin=equity - margin,
            currency=self.currency,
        )

    def get_symbol_info(self, symbol: str) -> SymbolInfo:
        record = self._symbol_record(symbol)
        lot_size = int(record.get("lotSize", 10_000_000))
        step_volume = int(record.get("stepVolume") or lot_size // 100)
        digits = int(record.get("digits", 5))
        pip_position = int(record.get("pipPosition", digits - 1))

        # cTrader does not expose base/quote asset ids on the symbol, so the quote
        # currency is taken from the name. True for every 6-character pair in our
        # universe (all majors), and documented rather than silently assumed.
        name = str(record.get("symbolName") or symbol).upper()
        _base, quote_currency = split_pair(name)

        return SymbolInfo(
            symbol=name,
            digits=digits,
            pip_size=10.0 ** (-pip_position),
            lot_step=volume_to_lots(step_volume, lot_size),
            min_lot=volume_to_lots(int(record.get("minVolume", step_volume)), lot_size),
            max_lot=volume_to_lots(int(record.get("maxVolume", lot_size)), lot_size),
            contract_size=lot_size / 100.0,     # cTrader volume is 1/100 base units
            quote_currency=quote_currency,
        )

    def get_ohlcv(
        self,
        symbol: str,
        timeframe: Timeframe,
        count: int = 500,
        end: Any = None,
    ) -> list[Candle]:
        if timeframe not in TIMEFRAME_PERIOD:
            raise OpenApiError(f"timeframe {timeframe} is not mapped to a cTrader period")
        record = self._symbol_record(symbol)
        return self._client.get_candles(
            str(record.get("symbolName", symbol)).upper(),
            symbol_id=int(record["symbolId"]),
            digits=int(record.get("digits", 5)),
            timeframe=timeframe,
            count=count,
        )

    def get_open_positions(self) -> list[Position]:
        reply = self._send_and_await(APIPayload.RECONCILE_REQ, APIPayload.RECONCILE_RES)
        payload = reply.get("payload") or {}
        out: list[Position] = []
        for raw in payload.get("position", []) or []:
            if int(raw.get("positionStatus", PositionStatusCode.OPEN)) != PositionStatusCode.OPEN:
                continue
            trade = raw.get("tradeData") or {}
            symbol_id = int(trade.get("symbolId", 0))
            symbol_name = self._name_for_id(symbol_id)
            digits = 5
            lot_size = 10_000_000
            try:
                record = self._symbol_record(symbol_name)
                digits = int(record.get("digits", 5))
                lot_size = int(record.get("lotSize", 10_000_000))
            except OpenApiError:
                pass      # fall back to defaults rather than dropping the position
            side = int(trade.get("tradeSide", TradeSide.BUY))
            stop_loss = raw.get("stopLoss")
            take_profit = raw.get("takeProfit")
            open_ts = int(trade.get("openTimestamp", 0))
            open_time = (
                datetime.fromtimestamp(open_ts / 1000, tz=timezone.utc)
                if open_ts else datetime.now(timezone.utc)
            )
            try:
                out.append(Position(
                    ticket=int(raw["positionId"]),
                    symbol=str(symbol_name),
                    direction=Direction.LONG if side == TradeSide.BUY else Direction.SHORT,
                    size=volume_to_lots(int(trade.get("volume", 0)), lot_size),
                    open_price=wire_to_price(raw.get("price") or 0.0),
                    open_time=open_time,
                    sl=wire_to_price(stop_loss) if stop_loss else None,
                    tp=wire_to_price(take_profit) if take_profit else None,
                ))
            except (KeyError, ValueError, TypeError):
                continue
        return out

    # ------------------------------------------------------------------ #
    # Writes
    # ------------------------------------------------------------------ #

    def _send_and_await(self, request_type: int, response_type: int,
                        payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = {"ctidTraderAccountId": self._require_account()}
        body.update(payload or {})
        self._client._send(request_type, body)
        return self._client.await_message(response_type)

    def submit_order(
        self, intent: OrderIntent, *, deadline_seconds: float = 10.0
    ) -> OrderResult:
        """Submit an order and follow its execution events to a real conclusion.

        ``clientOrderId`` carries ``intent.client_order_id`` straight through, so cTrader
        itself enforces the idempotency the execution engine relies on (R-12.1) — a retry
        cannot double-fill.

        **This is a state machine, not a single await.** A market order produces more than
        one execution event: ``ORDER_ACCEPTED`` (2) means "passed validation", and the fill
        arrives later as ``ORDER_FILLED`` (3). Treating the acceptance as the outcome is
        what previously produced a ``ValueError`` from a path that believed it had
        succeeded — an accepted order has no fill price because nothing has filled.

        Events are matched to this order rather than to whichever arrives first, so a
        concurrent submission cannot be mistaken for this one's fill. Events belonging to
        other orders are **parked**, not dropped, so the other caller still finds them.
        """
        record = self._symbol_record(intent.symbol)
        digits = int(record.get("digits", 5))
        lot_size = int(record.get("lotSize", 10_000_000))
        step_volume = int(record.get("stepVolume") or lot_size // 100)
        volume = lots_to_volume(intent.size, lot_size, step_volume)
        if volume <= 0:
            return OrderResult(
                client_order_id=intent.client_order_id,
                success=False,
                status=OrderStatus.REJECTED,
                requested_size=intent.size,
                error_msg=f"size {intent.size} lots rounds to zero volume at step {step_volume}",
            )

        payload: dict[str, Any] = {
            "ctidTraderAccountId": self._require_account(),
            "symbolId": int(record["symbolId"]),
            "orderType": DOMAIN_TO_API_ORDER_TYPE[intent.order_type],
            "tradeSide": TradeSide.BUY if intent.direction is Direction.LONG else TradeSide.SELL,
            "volume": volume,
            "timeInForce": GOOD_TILL_CANCEL,
            "clientOrderId": intent.client_order_id,
            "label": intent.strategy_id,
        }
        if intent.sl is not None:
            payload["stopLoss"] = price_to_wire(intent.sl)
        if intent.tp is not None:
            payload["takeProfit"] = price_to_wire(intent.tp)
        if intent.limit_price is not None:
            payload["limitPrice"] = price_to_wire(intent.limit_price)

        tracker = _OrderTracker(
            client_order_id=intent.client_order_id,
            requested_volume=volume,
            lot_size=lot_size,
            digits=digits,
            requested_size=intent.size,
        )
        self._client._send(APIPayload.NEW_ORDER_REQ, payload)

        deadline = time.monotonic() + deadline_seconds
        while not tracker.terminal:
            if not self._await_our_event(tracker, deadline):
                break                      # window closed with no further events for us

        return tracker.to_result()

    def _await_our_event(self, tracker: "_OrderTracker", deadline: float) -> bool:
        """Consume events until one belongs to ``tracker``, or the deadline passes.

        **Reads both channels.** Execution events (2126) carry fills; validation errors
        arrive on ``ORDER_ERROR_EVENT`` (2132). Reading only the execution channel is what
        made a rejected request look like silence — the request was refused and nothing
        was listening on the channel that said so.

        The park is **scanned, not popped**: popping an event, deciding it is not ours and
        parking it again would spin forever. Events that are not ours are parked once, on
        the way in, and left for whichever caller is actually waiting for them.

        ``tracker.observe`` is safe to probe with — it returns ``False`` before mutating
        anything when the event belongs to someone else.
        """
        for index, parked in enumerate(self._parked_execution):
            if tracker.observe(parked):
                self._parked_execution.pop(index)
                return True

        channels = (APIPayload.EXECUTION_EVENT, APIPayload.ORDER_ERROR_EVENT)
        turn = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            payload_type = channels[turn % len(channels)]
            turn += 1
            try:
                reply = self._client.await_message(
                    payload_type, timeout=min(remaining, 1.0)
                )
            except OpenApiError:
                continue                     # nothing on this channel yet; try the other
            body = reply.get("payload") or {}
            if payload_type == APIPayload.ORDER_ERROR_EVENT:
                tracker.observe_error(body)
                return True
            if tracker.observe(body):
                return True
            self._park_execution(body)          # not ours — leave it for its own caller

    def _park_execution(self, body: Mapping[str, Any]) -> None:
        self._parked_execution.append(dict(body))

    def modify_position(self, ticket: int, sl: float | None = None, tp: float | None = None) -> bool:
        position = next((p for p in self.get_open_positions() if p.ticket == ticket), None)
        if position is None:
            return False
        digits = int(self._symbol_record(position.symbol).get("digits", 5))
        payload: dict[str, Any] = {"positionId": ticket}
        if sl is not None:
            payload["stopLoss"] = price_to_wire(sl)
        if tp is not None:
            payload["takeProfit"] = price_to_wire(tp)
        try:
            self._send_and_await(APIPayload.AMEND_POSITION_REQ, APIPayload.EXECUTION_EVENT, payload)
        except OpenApiError:
            return False
        return True

    def close_position(self, ticket: int) -> bool:
        position = next((p for p in self.get_open_positions() if p.ticket == ticket), None)
        if position is None:
            return False
        record = self._symbol_record(position.symbol)
        lot_size = int(record.get("lotSize", 10_000_000))
        step_volume = int(record.get("stepVolume") or lot_size // 100)
        volume = lots_to_volume(position.size, lot_size, step_volume)
        try:
            self._send_and_await(
                APIPayload.CLOSE_POSITION_REQ, APIPayload.EXECUTION_EVENT,
                {"positionId": ticket, "volume": volume},
            )
        except OpenApiError:
            return False
        return True
