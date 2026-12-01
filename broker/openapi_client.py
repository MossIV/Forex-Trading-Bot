"""cTrader Open API client — session and read path.

Spec references:
  - R-7.4   broker-agnostic: nothing broker-specific leaks upward
  - R-9.1   the data layer consumes what this returns
  - D-027   hand-rolled JSON transport; no SDK, no Twisted
  - D-028   framing is RAW (concatenated JSON, no delimiter)
  - D-030   Phase 6 trades the demo account, so this must become order-capable later

This layer owns the *session*: TLS connect, application auth, account discovery, account auth,
and the read requests the data layer needs (trader info, symbol list, trendbars, spot
subscription). Order placement is deliberately NOT here yet — it arrives with the execution
engine, once a `trading`-scope token exists (V23).

Two cTrader specifics that are easy to get wrong, both handled here:

1. **Trendbars are delta-encoded.** ``low`` is absolute; ``open``/``close``/``high`` are *deltas
   from low*, not prices. Treating them as absolute produces plausible-looking but wrong candles.
2. **Trendbar values are integers scaled by the symbol's digit count.** Divide by
   ``10 ** digits`` to get a price. Two different symbols with two different digit counts will
   otherwise be silently off by orders of magnitude.

**Secrets.** ``clientSecret`` and ``accessToken`` are only ever placed in message payloads, never
logged; :func:`~broker.openapi_protocol.redact` is used for anything echoed.
"""

from __future__ import annotations

import socket
import ssl
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

from broker.openapi_protocol import (
    Framing,
    MessageFramer,
    OpenApiProtocolError as OpenApiProtocolError,
    PayloadType,
    encode_message,
    frame,
    payload_name,
)
from core.contracts import Candle, Timeframe

__all__ = [
    "OpenApiClient",
    "OpenApiError",
    "OpenApiConnectionError",
    "TRENDBAR_PERIOD",
    "trendbars_to_candles",
]

#: cTrader TrendbarPeriod enum values (read from the SDK's generated classes).
TRENDBAR_PERIOD: dict[str, int] = {
    "M1": 1, "M2": 2, "M3": 3, "M4": 4, "M5": 5, "M10": 6,
    "M15": 7, "M30": 8, "H1": 9, "H4": 10, "H12": 11,
    "D1": 12, "W1": 13, "MN1": 14,
}

#: Which trendbar period to request for each of our timeframes.
TIMEFRAME_PERIOD: dict[Timeframe, str] = {
    Timeframe.M5: "M5",
    Timeframe.M15: "M15",
    Timeframe.H1: "H1",
    Timeframe.H4: "H4",
    Timeframe.D1: "D1",
}

#: Extra payload types beyond the protocol module's core set.
class MorePayload:
    TRADER_REQ = 2121
    TRADER_RES = 2122
    TRADER_UPDATED_EVENT = 2123
    SYMBOLS_LIST_REQ = 2114
    SYMBOLS_LIST_RES = 2115
    SYMBOL_BY_ID_REQ = 2116
    SYMBOL_BY_ID_RES = 2117
    SUBSCRIBE_SPOTS_REQ = 2127
    SUBSCRIBE_SPOTS_RES = 2128
    UNSUBSCRIBE_SPOTS_REQ = 2129
    UNSUBSCRIBE_SPOTS_RES = 2130
    SPOT_EVENT = 2131
    GET_TRENDBARS_REQ = 2137
    GET_TRENDBARS_RES = 2138


#: Trendbar period length in minutes, for computing a sane lookback window.
PERIOD_MINUTES: dict[str, int] = {
    "M1": 1, "M2": 2, "M3": 3, "M4": 4, "M5": 5, "M10": 10,
    "M15": 15, "M30": 30, "H1": 60, "H4": 240, "H12": 720,
    "D1": 1440, "W1": 10080, "MN1": 43200,
}

#: cTrader trendbar prices are integers scaled by a FIXED 100000 — for every symbol.
#:
#: **This is not ``10 ** digits``**, and assuming it was cost us a silent 100x error on
#: every JPY pair. Measured against the live demo:
#:
#:   EURUSD  digits=5  raw low 111880    /100000 = 1.1188    correct
#:   USDJPY  digits=3  raw low 15791900  /1000   = 15791.9   WRONG by 100x
#:                                       /100000 = 157.919   correct
#:
#: It went unnoticed because every 5-digit pair has ``digits == 5``, so ``10 ** digits``
#: and 100000 agree there. Only the 3-digit JPY pairs exposed it.
#:
#: **Order and position prices are different**: ``ProtoOAOrder.price``, ``stopLoss`` and
#: friends really are scaled by ``10 ** digits`` (see ``int_to_price``). Two message
#: types, two scalings. Do not unify them.
TRENDBAR_PRICE_SCALE = 100_000


class OpenApiError(RuntimeError):
    """The server returned an error, or replied with something unexpected."""

    def __init__(self, message: str, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class OpenApiConnectionError(OpenApiError):
    """The transport failed."""


def trendbars_to_candles(
    symbol: str,
    timeframe: Timeframe,
    digits: int,
    trendbars: list[dict[str, Any]],
) -> list[Candle]:
    """Convert cTrader trendbars into domain ``Candle`` objects.

    Two traps, and getting either wrong is silent:

    1. ``open``/``close``/``high`` are deltas **from low**, not prices.
    2. Prices are scaled by a **fixed** :data:`TRENDBAR_PRICE_SCALE` (100000), *not* by
       ``10 ** digits``. ``digits`` is accepted for call-site compatibility and is
       deliberately **not** used for trendbar scaling — using it here is what produced
       a 100x error on every JPY pair while looking correct on every other pair.
    """
    del digits          # trendbar scaling does not depend on the symbol's digits
    scale = TRENDBAR_PRICE_SCALE
    candles: list[Candle] = []
    for bar in trendbars:
        minutes = bar.get("utcTimestampInMinutes")
        if minutes is None:
            continue
        low = bar.get("low", 0) / scale
        try:
            candles.append(
                Candle(
                    symbol=symbol,
                    timeframe=timeframe,
                    open=(bar.get("low", 0) + bar.get("deltaOpen", 0)) / scale,
                    high=(bar.get("low", 0) + bar.get("deltaHigh", 0)) / scale,
                    low=low,
                    close=(bar.get("low", 0) + bar.get("deltaClose", 0)) / scale,
                    volume=float(bar.get("volume", 0) or 0),
                    timestamp=datetime.fromtimestamp(minutes * 60, tz=timezone.utc),
                )
            )
        except ValueError:
            # A single malformed bar must not sink the series.
            continue
    candles.sort(key=lambda c: c.timestamp)
    return candles


class OpenApiClient:
    """One Open API session. Not thread-safe; drive it from one loop."""

    def __init__(
        self,
        *,
        host: str = "demo.ctraderapi.com",
        port: int = 5036,
        client_id: str = "",
        client_secret: str = "",
        access_token: str = "",
        connect_timeout: float = 15.0,
        request_timeout: float = 15.0,
        framing: str = Framing.DEFAULT,
    ) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.connect_timeout = connect_timeout
        self.request_timeout = request_timeout
        self.framing = Framing.parse(framing)

        self._sock: Any = None
        self._framer = MessageFramer(self.framing)
        self._events: deque[dict[str, Any]] = deque()
        self.ctid_trader_account_id: int | None = None
        self.authenticated = False

    # ------------------------------------------------------------------ #
    # Transport
    # ------------------------------------------------------------------ #

    def _open_transport(self) -> Any:  # pragma: no cover - exercised live
        context = ssl.create_default_context()
        raw = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        wrapped = context.wrap_socket(raw, server_hostname=self.host)
        wrapped.settimeout(self.connect_timeout)
        return wrapped

    @property
    def is_connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        if self._sock is not None:
            return
        try:
            self._sock = self._open_transport()
        except (OSError, ssl.SSLError) as exc:
            raise OpenApiConnectionError(f"cannot reach {self.host}:{self.port}: {exc}") from exc

    def close(self) -> None:
        self.authenticated = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> "OpenApiClient":
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Message plumbing
    # ------------------------------------------------------------------ #

    def _send(self, payload_type: int, payload: dict[str, Any] | None = None) -> None:
        if self._sock is None:
            raise OpenApiConnectionError("not connected")
        self._sock.sendall(frame(encode_message(payload_type, payload), self.framing))

    def receive(self, timeout: float | None = None, idle_timeout: float = 0.25) -> list[dict[str, Any]]:
        """Read messages, returning shortly after the stream goes quiet.

        A real socket does **not** return immediately when there is nothing to read —
        it blocks until its timeout expires. Passing the whole remaining budget as
        the socket timeout therefore made every request wait out the full timeout
        *after* its data had already arrived (observed: every call took exactly
        15.02s, and ``authenticate`` took 45s = 3 × 15s).

        So: wait up to the full ``timeout`` for the *first* byte, then only
        ``idle_timeout`` more once data has started, which still reassembles a
        message split across packets.
        """
        if self._sock is None:
            raise OpenApiConnectionError("not connected")
        deadline = time.monotonic() + (timeout if timeout is not None else self.request_timeout)
        out: list[dict[str, Any]] = []
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            remaining = deadline - now
            wait = min(remaining, idle_timeout) if out else remaining
            self._sock.settimeout(max(0.05, wait))
            try:
                chunk = self._sock.recv(65536)
            except (socket.timeout, TimeoutError):
                break
            except OSError as exc:
                raise OpenApiConnectionError(f"receive failed: {exc}") from exc
            if not chunk:
                raise OpenApiConnectionError("connection closed by peer")
            for message in self._framer.feed(chunk):
                if message.get("payloadType") == PayloadType.HEARTBEAT_EVENT:
                    self._send(PayloadType.HEARTBEAT_EVENT)   # answer, then keep it out of the stream
                    continue
                out.append(message)
        return out

    def await_message(self, payload_type: int, timeout: float | None = None) -> dict[str, Any]:
        """Wait for a specific response, raising on a server error.

        Anything else that arrives is queued as an event rather than discarded,
        so unsolicited pushes (spot events, trader updates) are not lost while a
        request is in flight.
        """
        # Already queued from an earlier read?
        for index, message in enumerate(self._events):
            if message.get("payloadType") == payload_type:
                del self._events[index]
                return message

        deadline = time.monotonic() + (timeout if timeout is not None else self.request_timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OpenApiError(
                    f"timed out waiting for {payload_name(payload_type)}"
                )
            # Process the WHOLE batch before returning. A single socket read can
            # carry the wanted reply plus later messages (the server often answers
            # back-to-back requests in one chunk); returning on the first match
            # would silently discard everything behind it.
            found: dict[str, Any] | None = None
            for message in self.receive(remaining):
                if message.get("payloadType") == payload_type:
                    if found is None:
                        found = message
                    else:
                        self._events.append(message)
                    continue
                self._classify(message, payload_type)
            if found is not None:
                return found

    def _classify(self, message: dict[str, Any], wanted: int) -> None:
        """Raise on a server error; queue anything that is not the wanted reply."""
        if message.get("payloadType") == PayloadType.ERROR_RES:
            payload = message.get("payload") or {}
            raise OpenApiError(
                f"server error: {payload.get('description') or payload.get('errorCode') or payload}",
                error_code=payload.get("errorCode"),
            )
        if message.get("payloadType") != wanted:
            self._events.append(message)

    def next_event(self, timeout: float = 1.0) -> dict[str, Any] | None:
        """Return the next unsolicited message, or None on timeout."""
        if self._events:
            return self._events.popleft()
        for message in self.receive(timeout):
            return message
        return None

    # ------------------------------------------------------------------ #
    # Session
    # ------------------------------------------------------------------ #

    def authenticate_application(self) -> None:
        self._send(PayloadType.APPLICATION_AUTH_REQ,
                   {"clientId": self.client_id, "clientSecret": self.client_secret})
        self.await_message(PayloadType.APPLICATION_AUTH_RES)

    def list_accounts(self) -> list[dict[str, Any]]:
        self._send(PayloadType.GET_ACCOUNT_LIST_BY_ACCESS_TOKEN_REQ,
                   {"accessToken": self.access_token})
        reply = self.await_message(PayloadType.GET_ACCOUNT_LIST_BY_ACCESS_TOKEN_RES)
        return (reply.get("payload") or {}).get("ctidTraderAccount", []) or []

    def authenticate_account(self, ctid_trader_account_id: int) -> None:
        self._send(PayloadType.ACCOUNT_AUTH_REQ, {
            "ctidTraderAccountId": ctid_trader_account_id,
            "accessToken": self.access_token,
        })
        self.await_message(PayloadType.ACCOUNT_AUTH_RES)
        self.ctid_trader_account_id = ctid_trader_account_id
        self.authenticated = True

    def authenticate(self, *, prefer_demo: bool = True) -> dict[str, Any]:
        """Full handshake: connect → app auth → pick an account → account auth.

        Returns the chosen account record. Selecting deliberately rather than
        taking ``accounts[0]``: once both a demo and a live account exist, picking
        the wrong one is the most expensive possible mistake.
        """
        self.connect()
        self.authenticate_application()
        accounts = self.list_accounts()
        if not accounts:
            raise OpenApiError(
                "no accounts returned for this token — it may not cover any, or the "
                "account was created after the token was issued"
            )
        demo = [a for a in accounts if not a.get("isLive")]
        live = [a for a in accounts if a.get("isLive")]
        chosen = (demo or accounts) if prefer_demo else (live or accounts)
        self.authenticate_account(int(chosen[0]["ctidTraderAccountId"]))
        return chosen[0]

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #

    def _require_account(self) -> int:
        if self.ctid_trader_account_id is None:
            raise OpenApiError("not account-authenticated; call authenticate() first")
        return self.ctid_trader_account_id

    def get_trader(self) -> dict[str, Any]:
        """Account/trader info — the source of balance and equity (V25)."""
        self._send(MorePayload.TRADER_REQ, {"ctidTraderAccountId": self._require_account()})
        reply = self.await_message(MorePayload.TRADER_RES)
        return (reply.get("payload") or {}).get("trader", {}) or {}

    def get_symbols(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        """The tradable symbol list.

        This is how **symbol ids** are obtained. They are broker-specific — never
        assume ``EURUSD`` is valid (V17).
        """
        self._send(MorePayload.SYMBOLS_LIST_REQ, {
            "ctidTraderAccountId": self._require_account(),
            "includeArchivedSymbols": include_archived,
        })
        reply = self.await_message(MorePayload.SYMBOLS_LIST_RES)
        return (reply.get("payload") or {}).get("symbol", []) or []

    def get_symbols_by_id(self, symbol_ids: list[int]) -> list[dict[str, Any]]:
        """Full symbol records, including ``digits`` — required to scale trendbars."""
        self._send(MorePayload.SYMBOL_BY_ID_REQ, {
            "ctidTraderAccountId": self._require_account(),
            "symbolId": symbol_ids,
        })
        reply = self.await_message(MorePayload.SYMBOL_BY_ID_RES)
        return (reply.get("payload") or {}).get("symbol", []) or []

    def get_trendbars(
        self,
        symbol_id: int,
        *,
        period: str = "H4",
        count: int = 500,
        from_timestamp: int | None = None,
        to_timestamp: int | None = None,
    ) -> list[dict[str, Any]]:
        """Raw trendbars (still delta-encoded — use :func:`trendbars_to_candles`).

        Two things learned against the live demo:

        * **``fromTimestamp: 0`` is not served.** The server does not honour an
          epoch-0 window, and the request simply never returns. A lookback window
          is derived from ``period`` and ``count`` when one is not supplied.
        * **Large requests are PAGED.** A reply can carry ``hasMore: true`` with
          only part of the range; the remainder must be fetched by moving
          ``toTimestamp`` back to the oldest bar received. Requesting 500 bars and
          ignoring ``hasMore`` silently returns a partial series — which would then
          look like a data gap rather than a paging omission.
        """
        if period not in TRENDBAR_PERIOD:
            raise OpenApiError(f"unknown period {period!r}; known: {sorted(TRENDBAR_PERIOD)}")

        page_minutes = PERIOD_MINUTES[period]
        now_ms = int(time.time() * 1000)

        cursor = to_timestamp if to_timestamp is not None else now_ms
        start = (
            from_timestamp
            if from_timestamp is not None
            else cursor - count * page_minutes * 60 * 1000
        )

        collected: list[dict[str, Any]] = []
        seen_timestamps: set[int] = set()
        for _ in range(50):        # hard bound; a loop here should never run long
            self._send(MorePayload.GET_TRENDBARS_REQ, {
                "ctidTraderAccountId": self._require_account(),
                "symbolId": symbol_id,
                "period": TRENDBAR_PERIOD[period],
                "count": max(1, count - len(collected)),
                "fromTimestamp": start,
                "toTimestamp": cursor,
            })
            reply = self.await_message(MorePayload.GET_TRENDBARS_RES)
            payload = reply.get("payload") or {}
            page = payload.get("trendbar", []) or []

            for bar in page:
                stamp = bar.get("utcTimestampInMinutes")
                if stamp is None or stamp in seen_timestamps:
                    continue
                seen_timestamps.add(stamp)
                collected.append(bar)

            if not payload.get("hasMore") or not page or len(collected) >= count:
                break
            oldest = min(b.get("utcTimestampInMinutes", cursor // 60000) for b in page)
            new_cursor = oldest * 60 * 1000
            if new_cursor >= cursor:
                break          # no progress; stop rather than spin
            cursor = new_cursor

        collected.sort(key=lambda b: b.get("utcTimestampInMinutes", 0))
        return collected[-count:] if count else collected

    def get_candles(
        self,
        symbol: str,
        *,
        symbol_id: int,
        digits: int,
        timeframe: Timeframe,
        count: int = 500,
    ) -> list[Candle]:
        """Convenience: trendbars → domain ``Candle`` objects."""
        raw = self.get_trendbars(symbol_id, period=TIMEFRAME_PERIOD[timeframe], count=count)
        return trendbars_to_candles(symbol, timeframe, digits, raw)

    def subscribe_spots(self, symbol_ids: list[int]) -> None:
        self._send(MorePayload.SUBSCRIBE_SPOTS_REQ, {
            "ctidTraderAccountId": self._require_account(),
            "symbolId": symbol_ids,
        })
        self.await_message(MorePayload.SUBSCRIBE_SPOTS_RES)

    def unsubscribe_spots(self, symbol_ids: list[int]) -> None:
        self._send(MorePayload.UNSUBSCRIBE_SPOTS_REQ, {
            "ctidTraderAccountId": self._require_account(),
            "symbolId": symbol_ids,
        })
        self.await_message(MorePayload.UNSUBSCRIBE_SPOTS_RES)

    def _authenticated_call(self, payload_type: int, payload: dict[str, Any]) -> dict[str, Any]:
        self._send(payload_type, payload)
        return self.await_message(payload_type + 1)
