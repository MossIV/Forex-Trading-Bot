"""Zero-dependency Alpaca REST v2 Trading & Market Data client (Paper-safe by default).

Implements the exact surface required by D-075's 5-Macro Risk-Parity Trend runner:
  - Trading API (`paper-api.alpaca.markets` by default): account, clock, assets, positions,
    open orders, idempotent notional/qty order submission, order status polling, cancellation.
  - Market Data API (`data.alpaca.markets`): total-return daily bars (`adjustment=all`) and
    latest NBBO quotes for pre-trade spread gating & slippage telemetry.

Safety & hygiene invariants:
  - Hard paper-only lock: refuses `api.alpaca.markets` unless BOTH ``allow_live=True`` and
    environment variable ``ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND`` are explicitly set.
  - Never logs or includes API keys/secrets or account numbers in exception messages.
  - Never uses ``except ...: return default`` — every HTTP or network failure raises
    :class:`AlpacaApiError` loudly with status code and redacted context.
"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import time
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Mapping

from core.contracts import Candle, Timeframe

PAPER_TRADING_HOST = "paper-api.alpaca.markets"
LIVE_TRADING_HOST = "api.alpaca.markets"
DATA_HOST = "data.alpaca.markets"

__all__ = [
    "PAPER_TRADING_HOST",
    "LIVE_TRADING_HOST",
    "DATA_HOST",
    "AlpacaApiError",
    "AlpacaAuthError",
    "AlpacaAccount",
    "AlpacaClock",
    "AlpacaAsset",
    "AlpacaPosition",
    "AlpacaQuote",
    "AlpacaOrder",
    "AlpacaDividend",
    "AlpacaClient",
]


class AlpacaApiError(RuntimeError):
    """Raised on any non-2xx Alpaca HTTP error or transport failure."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AlpacaAuthError(AlpacaApiError):
    """Raised on HTTP 401/403 authentication or permission rejection."""


@dataclass(frozen=True)
class AlpacaAccount:
    status: str
    currency: str
    equity: float
    cash: float
    buying_power: float
    trading_blocked: bool
    account_blocked: bool
    multiplier: float


@dataclass(frozen=True)
class AlpacaClock:
    timestamp: datetime
    is_open: bool
    next_open: datetime
    next_close: datetime


@dataclass(frozen=True)
class AlpacaAsset:
    symbol: str
    status: str
    tradable: bool
    fractionable: bool
    marginable: bool


@dataclass(frozen=True)
class AlpacaPosition:
    symbol: str
    qty: float
    market_value: float
    avg_entry_price: float
    current_price: float
    unrealized_pl: float


@dataclass(frozen=True)
class AlpacaQuote:
    symbol: str
    bid: float
    ask: float
    timestamp: datetime

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_usd(self) -> float:
        return max(0.0, self.ask - self.bid)

    @property
    def spread_bps(self) -> float:
        m = self.mid
        return (self.spread_usd / m) * 10_000.0 if m > 0 else float("inf")


@dataclass(frozen=True)
class AlpacaOrder:
    order_id: str
    client_order_id: str
    symbol: str
    side: str                  # 'buy' | 'sell'
    status: str                # 'new' | 'accepted' | 'filled' | 'partially_filled' | 'canceled' | ...
    notional: float | None
    qty: float | None
    filled_qty: float
    filled_avg_price: float | None
    submitted_at: datetime | None
    filled_at: datetime | None


@dataclass(frozen=True)
class AlpacaDividend:
    activity_id: str
    symbol: str
    pay_date: date
    net_amount: float
    qty: float | None = None
    per_share_amount: float | None = None


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python 3.11 fromisoformat handles up to 6 fractional digits; Alpaca sends up to 9 (ns).
    if "." in text:
        head, tail = text.split(".", 1)
        # Split timezone suffix (+00:00 / -05:00)
        tz_pos = max(tail.find("+"), tail.find("-"))
        if tz_pos != -1:
            frac = tail[:tz_pos][:6]
            tz = tail[tz_pos:]
            text = f"{head}.{frac}{tz}"
        else:
            text = f"{head}.{tail[:6]}"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _float_or_none(val: Any) -> float | None:
    if val is None or val == "":
        return None
    return float(val)


class AlpacaClient:
    """Synchronous HTTPS REST v2 client for Alpaca Trading + Market Data APIs."""

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        *,
        trading_host: str = PAPER_TRADING_HOST,
        data_host: str = DATA_HOST,
        allow_live: bool = False,
        timeout: float = 20.0,
        max_retries: int = 4,
    ) -> None:
        if not api_key or not secret_key:
            raise AlpacaAuthError("ALPACA_API_KEY and ALPACA_SECRET_KEY must be non-empty")

        host_clean = trading_host.strip().lower()
        if host_clean != PAPER_TRADING_HOST:
            env_gate = os.environ.get("ALPACA_ALLOW_LIVE", "")
            if not (allow_live and env_gate == "YES_I_UNDERSTAND"):
                raise AlpacaAuthError(
                    f"Refusing non-paper Alpaca host {trading_host!r}: paper-only safety lock is active. "
                    "Pass allow_live=True AND set ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND to override."
                )

        self._api_key = api_key.strip()
        self._secret_key = secret_key.strip()
        self.trading_host = host_clean
        self.data_host = data_host.strip().lower()
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self._conns: dict[str, http.client.HTTPSConnection] = {}

    @property
    def is_paper(self) -> bool:
        return self.trading_host == PAPER_TRADING_HOST

    def close(self) -> None:
        for conn in list(self._conns.values()):
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        self._conns.clear()

    def __enter__(self) -> "AlpacaClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _headers(self, has_body: bool = False) -> dict[str, str]:
        h = {
            "APCA-API-KEY-ID": self._api_key,
            "APCA-API-SECRET-KEY": self._secret_key,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
        }
        if has_body:
            h["Content-Type"] = "application/json"
        return h

    def _conn_for(self, host: str) -> http.client.HTTPSConnection:
        conn = self._conns.get(host)
        if conn is None:
            conn = http.client.HTTPSConnection(host, timeout=self.timeout)
            self._conns[host] = conn
        return conn

    def _reset_conn(self, host: str) -> None:
        old = self._conns.pop(host, None)
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass

    def _request(
        self,
        host: str,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> Any:
        full_path = f"{path}?{urllib.parse.urlencode(params)}" if params else path
        body_bytes = json.dumps(json_body).encode("utf-8") if json_body is not None else None
        headers = self._headers(has_body=body_bytes is not None)

        # Only retry idempotent reads or POST orders carrying an explicit client_order_id
        can_retry_transport = method in ("GET", "DELETE") or (
            method == "POST" and json_body is not None and bool(json_body.get("client_order_id"))
        )

        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                conn = self._conn_for(host)
                conn.request(method, full_path, body=body_bytes, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.getheader("Content-Encoding", "").lower() == "gzip" and raw:
                    raw = gzip.decompress(raw)
                text = raw.decode("utf-8", errors="replace").strip()

                if 200 <= resp.status < 300:
                    return json.loads(text) if text else {}
                if resp.status in (401, 403):
                    raise AlpacaAuthError(
                        f"Alpaca auth/permission rejected ({method} {path} -> HTTP {resp.status})",
                        status=resp.status,
                    )
                if resp.status == 429 and attempt + 1 < self.max_retries:
                    time.sleep(min(30.0, 1.5 * (2.0 ** attempt)))
                    continue
                if resp.status >= 500 and can_retry_transport and attempt + 1 < self.max_retries:
                    self._reset_conn(host)
                    time.sleep(1.5 * (2.0 ** attempt))
                    continue

                # Safe error snippet (never includes request headers/keys)
                detail = text[:240]
                raise AlpacaApiError(
                    f"Alpaca API error ({method} {path} -> HTTP {resp.status}): {detail}",
                    status=resp.status,
                )
            except (http.client.HTTPException, OSError) as exc:
                self._reset_conn(host)
                last_err = exc
                if can_retry_transport and attempt + 1 < self.max_retries:
                    time.sleep(1.0 + attempt)
                    continue
                raise AlpacaApiError(f"Alpaca transport error ({method} {path}): {exc}") from exc

        raise AlpacaApiError(f"Alpaca request exhausted retries ({method} {path}): {last_err}")

    # ------------------------------------------------------------------ #
    # Trading API surface
    # ------------------------------------------------------------------ #

    def get_account(self) -> AlpacaAccount:
        d = self._request(self.trading_host, "GET", "/v2/account")
        return AlpacaAccount(
            status=str(d["status"]),
            currency=str(d.get("currency", "USD")).upper(),
            equity=float(d["equity"]),
            cash=float(d["cash"]),
            buying_power=float(d["buying_power"]),
            trading_blocked=bool(d.get("trading_blocked", False)),
            account_blocked=bool(d.get("account_blocked", False)),
            multiplier=float(d.get("multiplier") or 1.0),
        )

    def get_clock(self) -> AlpacaClock:
        d = self._request(self.trading_host, "GET", "/v2/clock")
        ts = _parse_ts(d["timestamp"])
        nxt_o = _parse_ts(d["next_open"])
        nxt_c = _parse_ts(d["next_close"])
        if ts is None or nxt_o is None or nxt_c is None:
            raise AlpacaApiError(f"Malformed clock payload: {d}")
        return AlpacaClock(timestamp=ts, is_open=bool(d["is_open"]), next_open=nxt_o, next_close=nxt_c)

    def get_asset(self, symbol: str) -> AlpacaAsset:
        sym = symbol.upper()
        d = self._request(self.trading_host, "GET", f"/v2/assets/{sym}")
        return AlpacaAsset(
            symbol=str(d["symbol"]).upper(),
            status=str(d.get("status", "")),
            tradable=bool(d.get("tradable", False)),
            fractionable=bool(d.get("fractionable", False)),
            marginable=bool(d.get("marginable", False)),
        )

    def list_positions(self) -> dict[str, AlpacaPosition]:
        rows = self._request(self.trading_host, "GET", "/v2/positions")
        out: dict[str, AlpacaPosition] = {}
        for d in rows:
            sym = str(d["symbol"]).upper()
            out[sym] = AlpacaPosition(
                symbol=sym,
                qty=float(d["qty"]),
                market_value=float(d["market_value"]),
                avg_entry_price=float(d["avg_entry_price"]),
                current_price=float(d["current_price"]),
                unrealized_pl=float(d.get("unrealized_pl") or 0.0),
            )
        return out

    def list_open_orders(self) -> list[AlpacaOrder]:
        rows = self._request(self.trading_host, "GET", "/v2/orders", params={"status": "open", "limit": "500"})
        return [self._parse_order(d) for d in rows]

    def get_order(self, order_id: str) -> AlpacaOrder:
        d = self._request(self.trading_host, "GET", f"/v2/orders/{order_id}")
        return self._parse_order(d)

    def get_order_by_client_id(self, client_order_id: str) -> AlpacaOrder | None:
        try:
            d = self._request(
                self.trading_host,
                "GET",
                "/v2/orders:by_client_order_id",
                params={"client_order_id": client_order_id},
            )
            return self._parse_order(d)
        except AlpacaApiError as exc:
            if exc.status == 404:
                return None
            raise

    def submit_market_order(
        self,
        *,
        symbol: str,
        side: str,
        client_order_id: str,
        notional_usd: float | None = None,
        qty: float | None = None,
        time_in_force: str = "day",
    ) -> AlpacaOrder:
        side_l = side.lower()
        if side_l not in ("buy", "sell"):
            raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
        if (notional_usd is None) == (qty is None):
            raise ValueError("Provide exactly one of notional_usd or qty")
        if not client_order_id:
            raise ValueError("client_order_id is required for idempotent order submission")

        payload: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side_l,
            "type": "market",
            "time_in_force": time_in_force,
            "client_order_id": client_order_id,
        }
        if notional_usd is not None:
            if notional_usd < 1.0:
                raise ValueError(f"Alpaca fractional notional must be >= $1.00, got {notional_usd:.4f}")
            payload["notional"] = f"{notional_usd:.2f}"
        else:
            assert qty is not None
            if qty <= 0:
                raise ValueError(f"qty must be > 0, got {qty}")
            payload["qty"] = f"{qty:.6f}".rstrip("0").rstrip(".")

        d = self._request(self.trading_host, "POST", "/v2/orders", json_body=payload)
        return self._parse_order(d)

    def cancel_order(self, order_id: str) -> None:
        self._request(self.trading_host, "DELETE", f"/v2/orders/{order_id}")

    def list_dividend_activities(
        self,
        *,
        after_date: date | None = None,
        page_size: int = 100,
    ) -> list[AlpacaDividend]:
        """Fetch cash dividend account activities (``GET /v2/account/activities/DIV``)."""
        params: dict[str, str] = {
            "direction": "asc",
            "page_size": str(max(1, min(100, int(page_size)))),
        }
        if after_date is not None:
            params["after"] = after_date.isoformat()

        out: list[AlpacaDividend] = []
        seen_tokens: set[str] = set()
        while True:
            rows = self._request(
                self.trading_host,
                "GET",
                "/v2/account/activities/DIV",
                params=params,
            )
            if not rows:
                break
            for d in rows:
                sym = str(d.get("symbol") or "").upper()
                act_id = str(d.get("id") or "").strip()
                raw_date = str(d.get("date") or "").strip()[:10]
                net_amt = _float_or_none(d.get("net_amount"))
                if not sym or not act_id or not raw_date or net_amt is None:
                    continue
                out.append(
                    AlpacaDividend(
                        activity_id=act_id,
                        symbol=sym,
                        pay_date=date.fromisoformat(raw_date),
                        net_amount=float(net_amt),
                        qty=_float_or_none(d.get("qty")),
                        per_share_amount=_float_or_none(d.get("per_share_amount")),
                    )
                )
            if len(rows) < int(params["page_size"]):
                break
            last_id = str(rows[-1].get("id") or "").strip()
            if not last_id or last_id in seen_tokens:
                break
            seen_tokens.add(last_id)
            params["page_token"] = last_id
        return out

    @staticmethod
    def _parse_order(d: Mapping[str, Any]) -> AlpacaOrder:
        return AlpacaOrder(
            order_id=str(d["id"]),
            client_order_id=str(d.get("client_order_id") or ""),
            symbol=str(d["symbol"]).upper(),
            side=str(d["side"]).lower(),
            status=str(d["status"]).lower(),
            notional=_float_or_none(d.get("notional")),
            qty=_float_or_none(d.get("qty")),
            filled_qty=float(d.get("filled_qty") or 0.0),
            filled_avg_price=_float_or_none(d.get("filled_avg_price")),
            submitted_at=_parse_ts(d.get("submitted_at")),
            filled_at=_parse_ts(d.get("filled_at")),
        )

    # ------------------------------------------------------------------ #
    # Market Data API surface
    # ------------------------------------------------------------------ #

    def get_latest_quotes(self, symbols: list[str], *, feed: str = "iex") -> dict[str, AlpacaQuote]:
        syms = sorted({s.upper() for s in symbols})
        d = self._request(
            self.data_host,
            "GET",
            "/v2/stocks/quotes/latest",
            params={"symbols": ",".join(syms), "feed": feed},
        )
        raw_quotes = d.get("quotes") or {}
        out: dict[str, AlpacaQuote] = {}
        for sym, q in raw_quotes.items():
            bid = float(q.get("bp") or 0.0)
            ask = float(q.get("ap") or 0.0)
            ts = _parse_ts(q.get("t")) or datetime.now(timezone.utc)
            if bid > 0 and ask > 0 and ask >= bid:
                out[sym.upper()] = AlpacaQuote(symbol=sym.upper(), bid=bid, ask=ask, timestamp=ts)
        return out

    def get_latest_trades(self, symbols: list[str], *, feed: str = "iex") -> dict[str, float]:
        """Return latest trade prices as a fallback reference when NBBO quotes are empty after-hours."""
        syms = sorted({s.upper() for s in symbols})
        d = self._request(
            self.data_host,
            "GET",
            "/v2/stocks/trades/latest",
            params={"symbols": ",".join(syms), "feed": feed},
        )
        raw_trades = d.get("trades") or {}
        out: dict[str, float] = {}
        for sym, t in raw_trades.items():
            px = float(t.get("p") or 0.0)
            if px > 0:
                out[sym.upper()] = px
        return out

    def get_daily_bars(
        self,
        symbols: list[str],
        *,
        start_iso: str,
        end_iso: str,
        feed: str = "iex",
        adjustment: str = "all",
    ) -> dict[str, list[Candle]]:
        syms = sorted({s.upper() for s in symbols})
        collected: dict[str, list[dict[str, Any]]] = {s: [] for s in syms}
        page_token: str | None = None
        while True:
            params: dict[str, str] = {
                "symbols": ",".join(syms),
                "timeframe": "1Day",
                "start": start_iso,
                "end": end_iso,
                "limit": "10000",
                "feed": feed,
                "adjustment": adjustment,
                "sort": "asc",
            }
            if page_token:
                params["page_token"] = page_token
            d = self._request(self.data_host, "GET", "/v2/stocks/bars", params=params)
            for sym, rows in (d.get("bars") or {}).items():
                collected.setdefault(sym.upper(), []).extend(rows)
            page_token = d.get("next_page_token")
            if not page_token:
                break

        out: dict[str, list[Candle]] = {}
        for sym, rows in collected.items():
            candles: list[Candle] = []
            for r in rows:
                o, h, lo, c = float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"])
                v = float(r.get("v") or 0.0)
                ts = _parse_ts(r["t"])
                if ts is None or o <= 0 or h <= 0 or lo <= 0 or c <= 0 or v < 0:
                    continue
                candles.append(Candle(
                    symbol=sym,
                    timeframe=Timeframe.D1,
                    open=o,
                    high=max(h, o, c),
                    low=min(lo, o, c),
                    close=c,
                    volume=v,
                    timestamp=ts,
                ))
            candles.sort(key=lambda b: b.timestamp)
            out[sym] = candles
        return out
