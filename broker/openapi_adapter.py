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
from datetime import datetime, timezone
from typing import Any, Protocol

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
    "price_to_int",
    "int_to_price",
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


def price_to_int(price: float, digits: int) -> int:
    """Price -> scaled integer. ``digits`` is per-symbol and must not be assumed."""
    return int(round(price * (10 ** digits)))


def int_to_price(value: int, digits: int) -> float:
    return value / (10 ** digits)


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
                    open_price=int_to_price(int(raw.get("price", 0)), digits),
                    open_time=open_time,
                    sl=int_to_price(int(stop_loss), digits) if stop_loss else None,
                    tp=int_to_price(int(take_profit), digits) if take_profit else None,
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

    def submit_order(self, intent: OrderIntent) -> OrderResult:
        """Submit an order and wait for its execution event.

        ``clientOrderId`` carries ``intent.client_order_id`` straight through, so
        cTrader itself enforces the idempotency the execution engine relies on
        (R-12.1) — a retry cannot double-fill.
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
            payload["stopLoss"] = price_to_int(intent.sl, digits)
        if intent.tp is not None:
            payload["takeProfit"] = price_to_int(intent.tp, digits)
        if intent.limit_price is not None:
            payload["limitPrice"] = price_to_int(intent.limit_price, digits)

        self._client._send(APIPayload.NEW_ORDER_REQ, payload)

        try:
            reply = self._client.await_message(APIPayload.EXECUTION_EVENT)
        except OpenApiError as exc:
            return OrderResult(
                client_order_id=intent.client_order_id, success=False, error_msg=str(exc)
            )

        body = reply.get("payload") or {}
        execution_type = int(body.get("executionType", 0))
        error_code = body.get("errorCode")
        if execution_type == ExecutionType.ORDER_REJECTED or error_code:
            return OrderResult(
                client_order_id=intent.client_order_id,
                success=False,
                error_code=None if error_code in (None, "") else hash(str(error_code)),
                error_msg=str(error_code or f"executionType={execution_type}"),
            )

        position = body.get("position") or {}
        order = body.get("order") or {}
        ticket = position.get("positionId") or order.get("orderId")
        fill_price = position.get("price") or order.get("executionPrice") or order.get("price")
        return OrderResult(
            client_order_id=intent.client_order_id,
            success=True,
            ticket=int(ticket) if ticket is not None else None,
            fill_price=int_to_price(int(fill_price), digits) if fill_price is not None else None,
            filled_size=volume_to_lots(volume, lot_size),
        )

    def modify_position(self, ticket: int, sl: float | None = None, tp: float | None = None) -> bool:
        position = next((p for p in self.get_open_positions() if p.ticket == ticket), None)
        if position is None:
            return False
        digits = int(self._symbol_record(position.symbol).get("digits", 5))
        payload: dict[str, Any] = {"positionId": ticket}
        if sl is not None:
            payload["stopLoss"] = price_to_int(sl, digits)
        if tp is not None:
            payload["takeProfit"] = price_to_int(tp, digits)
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
