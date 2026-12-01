"""Unit tests for AlpacaClient paper-only safety lock, parsing, and quote math."""
from __future__ import annotations

from datetime import date, datetime, timezone
import gzip
import http.client
import json

import pytest

from broker.alpaca_client import (
    LIVE_TRADING_HOST,
    PAPER_TRADING_HOST,
    AlpacaApiError,
    AlpacaAuthError,
    AlpacaClient,
    AlpacaQuote,
    _parse_ts,
)


class TestPaperSafetyLock:
    def test_default_is_paper_host(self):
        c = AlpacaClient("k", "s")
        assert c.is_paper is True
        assert c.trading_host == PAPER_TRADING_HOST
        c.close()

    def test_live_host_rejected_by_default(self, monkeypatch):
        monkeypatch.delenv("ALPACA_ALLOW_LIVE", raising=False)
        with pytest.raises(AlpacaAuthError, match="paper-only safety lock"):
            AlpacaClient("k", "s", trading_host=LIVE_TRADING_HOST)

    def test_live_host_rejected_without_env_confirmation(self, monkeypatch):
        monkeypatch.delenv("ALPACA_ALLOW_LIVE", raising=False)
        with pytest.raises(AlpacaAuthError, match="paper-only safety lock"):
            AlpacaClient("k", "s", trading_host=LIVE_TRADING_HOST, allow_live=True)

    def test_live_host_allowed_only_with_both_flag_and_env(self, monkeypatch):
        monkeypatch.setenv("ALPACA_ALLOW_LIVE", "YES_I_UNDERSTAND")
        c = AlpacaClient("k", "s", trading_host=LIVE_TRADING_HOST, allow_live=True)
        assert c.is_paper is False
        c.close()

    def test_empty_keys_rejected(self):
        with pytest.raises(AlpacaAuthError):
            AlpacaClient("", "secret")


class TestParsingAndQuotes:
    def test_nanosecond_rfc3339_timestamp_parsed_to_utc(self):
        dt = _parse_ts("2026-11-21T06:21:21.089361253-05:00")
        assert dt == datetime(2026, 11, 21, 11, 21, 21, 89361, tzinfo=timezone.utc)

    def test_quote_mid_and_spread_bps(self):
        q = AlpacaQuote("SPY", bid=499.95, ask=500.05, timestamp=datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc))
        assert q.mid == pytest.approx(500.0)
        assert q.spread_usd == pytest.approx(0.10)
        assert q.spread_bps == pytest.approx(2.0)

    def test_order_validation_rejects_under_one_dollar_notional(self):
        c = AlpacaClient("k", "s")
        with pytest.raises(ValueError, match="notional"):
            c.submit_market_order(symbol="SPY", side="buy", client_order_id="cid-1", notional_usd=0.50)
        with pytest.raises(ValueError, match="exactly one"):
            c.submit_market_order(symbol="SPY", side="buy", client_order_id="cid-1", notional_usd=10.0, qty=1.0)
        c.close()

    def test_list_dividend_activities_parses_and_paginates(self):
        c = AlpacaClient("k", "s")
        calls = []

        def fake_req(host, method, path, *, params=None, json_body=None):
            calls.append((path, dict(params or {})))
            if "page_token" not in (params or {}):
                return [
                    {"id": "act-1", "symbol": "bil", "date": "2026-12-01", "net_amount": "4.20", "qty": "13.13", "per_share_amount": "0.32"},
                    {"id": "act-2", "symbol": "SPY", "date": "2026-12-18", "net_amount": "2.15"},
                ]
            return []

        c._request = fake_req  # type: ignore[method-assign]
        divs = c.list_dividend_activities(after_date=date(2026, 11, 23), page_size=2)
        c.close()

        assert len(divs) == 2
        assert divs[0].activity_id == "act-1"
        assert divs[0].symbol == "BIL"
        assert divs[0].pay_date == date(2026, 12, 1)
        assert divs[0].net_amount == pytest.approx(4.20)
        assert divs[1].symbol == "SPY"
        assert len(calls) == 2
        assert calls[0][0] == "/v2/account/activities/DIV"
        assert calls[1][1]["page_token"] == "act-2"


class _FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}

    def read(self) -> bytes:
        return self._body

    def getheader(self, name: str, default: str = "") -> str:
        return self._headers.get(name.lower(), default)


class _ScriptedConn:
    def __init__(self, outcomes: list[_FakeResponse | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[tuple[str, str]] = []
        self.closed = False

    def request(self, method: str, path: str, body=None, headers=None) -> None:
        self.requests.append((method, path))

    def getresponse(self) -> _FakeResponse:
        item = self._outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


class TestHttpTransportAndRetries:
    def test_gzip_response_is_decompressed(self):
        payload = gzip.compress(json.dumps({"status": "ACTIVE"}).encode("utf-8"))
        conn = _ScriptedConn([_FakeResponse(200, payload, {"Content-Encoding": "gzip"})])
        c = AlpacaClient("k", "s")
        c._conn_for = lambda _host: conn  # type: ignore[method-assign]
        res = c._request(PAPER_TRADING_HOST, "GET", "/v2/account")
        assert res == {"status": "ACTIVE"}
        assert len(conn.requests) == 1

    def test_auth_error_401_fails_immediately_without_retry(self, monkeypatch):
        monkeypatch.setattr("broker.alpaca_client.time.sleep", lambda _s: None)
        conn = _ScriptedConn([_FakeResponse(401, b'{"message":"forbidden"}')])
        c = AlpacaClient("k", "s", max_retries=4)
        c._conn_for = lambda _host: conn  # type: ignore[method-assign]
        with pytest.raises(AlpacaAuthError) as exc_info:
            c._request(PAPER_TRADING_HOST, "GET", "/v2/account")
        assert exc_info.value.status == 401
        assert len(conn.requests) == 1

    def test_rate_limit_429_retries_then_succeeds(self, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr("broker.alpaca_client.time.sleep", lambda s: sleeps.append(s))
        conn = _ScriptedConn([
            _FakeResponse(429, b"rate limited"),
            _FakeResponse(200, b'{"ok": true}'),
        ])
        c = AlpacaClient("k", "s", max_retries=3)
        c._conn_for = lambda _host: conn  # type: ignore[method-assign]
        res = c._request(PAPER_TRADING_HOST, "GET", "/v2/clock")
        assert res == {"ok": True}
        assert len(conn.requests) == 2
        assert len(sleeps) == 1

    def test_500_retries_idempotent_post_but_not_plain_post(self, monkeypatch):
        monkeypatch.setattr("broker.alpaca_client.time.sleep", lambda _s: None)

        # Idempotent POST (carries client_order_id) retries on 503 and succeeds
        conn_ok = _ScriptedConn([
            _FakeResponse(503, b"unavailable"),
            _FakeResponse(200, b'{"id": "ord-1"}'),
        ])
        c1 = AlpacaClient("k", "s", max_retries=3)
        c1._conn_for = lambda _host: conn_ok  # type: ignore[method-assign]
        res = c1._request(PAPER_TRADING_HOST, "POST", "/v2/orders", json_body={"client_order_id": "cid-1"})
        assert res == {"id": "ord-1"}
        assert len(conn_ok.requests) == 2

        # Plain POST without client_order_id must NOT retry on 503
        conn_no_retry = _ScriptedConn([_FakeResponse(503, b"unavailable")])
        c2 = AlpacaClient("k", "s", max_retries=3)
        c2._conn_for = lambda _host: conn_no_retry  # type: ignore[method-assign]
        with pytest.raises(AlpacaApiError) as exc_info:
            c2._request(PAPER_TRADING_HOST, "POST", "/v2/orders", json_body={"symbol": "SPY"})
        assert exc_info.value.status == 503
        assert len(conn_no_retry.requests) == 1

    def test_transport_error_retries_get_and_raises_when_exhausted(self, monkeypatch):
        monkeypatch.setattr("broker.alpaca_client.time.sleep", lambda _s: None)
        conn = _ScriptedConn([
            http.client.RemoteDisconnected("closed"),
            OSError("connection reset"),
        ])
        c = AlpacaClient("k", "s", max_retries=2)
        c._conn_for = lambda _host: conn  # type: ignore[method-assign]
        with pytest.raises(AlpacaApiError, match="transport error"):
            c._request(PAPER_TRADING_HOST, "GET", "/v2/positions")
        assert len(conn.requests) == 2
