"""Open API client tests — no network, no credentials.

The cases that matter most here are the cTrader-specific traps: trendbars are
**delta-encoded** relative to ``low`` and scaled by ``10 ** digits``. Getting
either wrong yields candles that look plausible and are wrong, which would
poison everything downstream.
"""

from __future__ import annotations

import socket

import pytest

from broker.openapi_client import (
    MorePayload,
    OpenApiClient,
    OpenApiConnectionError,
    OpenApiError,
    trendbars_to_candles,
)
from broker.openapi_protocol import PayloadType, encode_message
from core.contracts import Timeframe


class FakeSock:
    """Scripted stand-in for a TLS socket.

    ``block_after_drain`` models the behaviour a real socket has and a naive fake
    does not: once the script is empty, ``recv`` **blocks** for the timeout it was
    given rather than raising at once. Without this, tests cannot catch a
    "waits out the whole timeout after the data has arrived" bug — which is exactly
    the bug that made every live request take 15 seconds.
    """

    def __init__(self, incoming: bytes = b"", eof_after_drain: bool = False,
                 block_after_drain: bool = False) -> None:
        self.sent: list[bytes] = []
        self.incoming = bytearray(incoming)
        self.closed = False
        self.eof_after_drain = eof_after_drain
        self.block_after_drain = block_after_drain
        self.timeout = 1.0

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, bufsize: int) -> bytes:
        if not self.incoming:
            if self.eof_after_drain:
                return b""          # peer closed
            if self.block_after_drain:
                import time as _time
                _time.sleep(self.timeout)   # a real socket blocks for its timeout
            raise socket.timeout()
        chunk = bytes(self.incoming[:bufsize])
        del self.incoming[:bufsize]
        return chunk

    def close(self) -> None:
        self.closed = True

    def settimeout(self, value: float) -> None:
        self.timeout = value


def client_with(*server_messages: tuple[int, dict]) -> tuple[OpenApiClient, FakeSock]:
    blob = b"".join(encode_message(pt, payload) for pt, payload in server_messages)
    sock = FakeSock(blob)
    client = OpenApiClient(client_id="cid", client_secret="sec", access_token="tok")
    client._sock = sock
    return client, sock


# --------------------------------------------------------------------------- #
# Trendbar decoding — the highest-value tests here
# --------------------------------------------------------------------------- #

class TestTrendbarsToCandles:
    def test_delta_encoding_and_digit_scaling(self):
        # low is absolute; open/close/high are deltas FROM low; all scaled by the FIXED
        # 100000 that cTrader uses for every symbol (NOT 10**digits — see
        # tests/test_trendbar_scaling.py for the JPY pair that exposed that).
        # low=110000 -> 1.10000
        # deltaOpen=100 -> 110100 -> 1.10100 ; deltaHigh=500 -> 110500 -> 1.10500
        # deltaClose=200 -> 110200 -> 1.10200
        bars = [{
            "utcTimestampInMinutes": 29_000_000,
            "low": 110000, "deltaOpen": 100, "deltaClose": 200, "deltaHigh": 500, "volume": 42,
        }]
        candles = trendbars_to_candles("EURUSD", Timeframe.H4, 5, bars)
        assert len(candles) == 1
        c = candles[0]
        assert c.low == pytest.approx(1.10000)
        assert c.open == pytest.approx(1.10100)
        assert c.close == pytest.approx(1.10200)
        assert c.high == pytest.approx(1.10500)
        assert c.volume == 42

    def test_digit_count_does_not_change_the_scaling(self):
        # This test previously asserted the OPPOSITE — that 3 digits divides by 1000 —
        # which encoded the bug rather than catching it. Trendbar prices use a fixed
        # 100000 for every symbol; a test that agrees with the implementation proves
        # nothing unless the expectation comes from outside it.
        bars = [{"utcTimestampInMinutes": 1, "low": 110000, "deltaOpen": 0,
                 "deltaClose": 0, "deltaHigh": 0}]
        for digits in (3, 5):
            candle = trendbars_to_candles("XUSD", Timeframe.H4, digits, bars)[0]
            assert candle.low == pytest.approx(1.1), f"digits={digits} changed the price"

    def test_treating_deltas_as_prices_would_be_wrong(self):
        # Guards the trap directly: a naive reader would report low as the open.
        bars = [{"utcTimestampInMinutes": 1, "low": 110000, "deltaOpen": 999,
                 "deltaClose": 0, "deltaHigh": 1000}]
        c = trendbars_to_candles("EURUSD", Timeframe.H4, 5, bars)[0]
        assert c.open != pytest.approx(110000 / 100000)
        assert c.open == pytest.approx((110000 + 999) / 100000)

    def test_results_are_sorted_oldest_first(self):
        bars = [
            {"utcTimestampInMinutes": 3, "low": 100, "deltaOpen": 0, "deltaClose": 0, "deltaHigh": 0},
            {"utcTimestampInMinutes": 1, "low": 100, "deltaOpen": 0, "deltaClose": 0, "deltaHigh": 0},
            {"utcTimestampInMinutes": 2, "low": 100, "deltaOpen": 0, "deltaClose": 0, "deltaHigh": 0},
        ]
        candles = trendbars_to_candles("EURUSD", Timeframe.H1, 5, bars)
        assert [c.timestamp.minute for c in candles] == [1, 2, 3]

    def test_timestamps_are_utc_aware(self):
        bars = [{"utcTimestampInMinutes": 29_000_000, "low": 1, "deltaOpen": 0,
                 "deltaClose": 0, "deltaHigh": 0}]
        c = trendbars_to_candles("EURUSD", Timeframe.D1, 5, bars)[0]
        assert c.timestamp.tzinfo is not None
        assert c.timestamp.utcoffset().total_seconds() == 0

    def test_bar_without_a_timestamp_is_skipped(self):
        bars = [{"low": 100, "deltaOpen": 0, "deltaClose": 0, "deltaHigh": 0}]
        assert trendbars_to_candles("EURUSD", Timeframe.H1, 5, bars) == []

    def test_incoherent_bar_is_skipped_not_fatal(self):
        bars = [
            {"utcTimestampInMinutes": 1, "low": 200, "deltaOpen": 0, "deltaClose": 0, "deltaHigh": 0},
            # high below low -> Candle validation rejects it
            {"utcTimestampInMinutes": 2, "low": 200, "deltaOpen": 0, "deltaClose": 0, "deltaHigh": -50},
            {"utcTimestampInMinutes": 3, "low": 200, "deltaOpen": 0, "deltaClose": 10, "deltaHigh": 10},
        ]
        candles = trendbars_to_candles("EURUSD", Timeframe.H1, 5, bars)
        assert len(candles) == 2

    def test_empty_input(self):
        assert trendbars_to_candles("EURUSD", Timeframe.H1, 5, []) == []


# --------------------------------------------------------------------------- #
# Transport
# --------------------------------------------------------------------------- #

class TestTransport:
    def test_send_before_connect_raises(self):
        client = OpenApiClient()
        with pytest.raises(OpenApiConnectionError, match="not connected"):
            client._send(PayloadType.HEARTBEAT_EVENT)

    def test_close_is_idempotent_and_marks_unauthenticated(self):
        client, sock = client_with()
        client.authenticated = True
        client.close()
        client.close()
        assert sock.closed is True
        assert client.authenticated is False

    def test_peer_close_raises(self):
        client, sock = client_with()
        sock.eof_after_drain = True
        with pytest.raises(OpenApiConnectionError, match="closed by peer"):
            client.receive(0.2)

    def test_heartbeat_is_answered_and_not_surfaced(self):
        client, sock = client_with(
            (PayloadType.HEARTBEAT_EVENT, {}),
            (MorePayload.TRADER_RES, {"trader": {"balance": 1234}}),
        )
        messages = client.receive(0.2)
        assert [m["payloadType"] for m in messages] == [MorePayload.TRADER_RES]
        assert sock.sent, "a heartbeat should have been sent back"

    def test_a_response_does_not_wait_out_the_full_timeout(self):
        """Regression: a real socket BLOCKS when idle. Passing the whole remaining
        budget as the socket timeout made every request wait out the full timeout
        *after* its data had already arrived — every live call took exactly 15.02s
        and `authenticate` took 45s.

        The fake blocks like a real socket here, which is what makes this test able
        to catch the bug at all.
        """
        import time

        client, sock = client_with((MorePayload.TRADER_RES, {"trader": {"balance": 1}}))
        sock.block_after_drain = True
        client.request_timeout = 5.0
        client.ctid_trader_account_id = 999

        started = time.monotonic()
        trader = client.get_trader()
        elapsed = time.monotonic() - started

        assert trader["balance"] == 1
        assert elapsed < 1.0, f"took {elapsed:.2f}s; must not wait out the 5s timeout"


# --------------------------------------------------------------------------- #
# Error handling
# --------------------------------------------------------------------------- #

class TestErrors:
    def test_server_error_is_raised_with_code(self):
        client, _ = client_with(
            (PayloadType.ERROR_RES, {"errorCode": "ACCOUNT_NOT_AUTHORIZED", "description": "nope"})
        )
        with pytest.raises(OpenApiError) as excinfo:
            client.await_message(PayloadType.APPLICATION_AUTH_RES, timeout=0.3)
        assert excinfo.value.error_code == "ACCOUNT_NOT_AUTHORIZED"

    def test_timeout_names_what_was_expected(self):
        client, _ = client_with()
        with pytest.raises(OpenApiError, match="timed out waiting for ProtoOAApplicationAuthRes"):
            client.await_message(PayloadType.APPLICATION_AUTH_RES, timeout=0.2)

    def test_require_account_before_auth_raises(self):
        client = OpenApiClient()
        with pytest.raises(OpenApiError, match="not account-authenticated"):
            client.get_trader()


# --------------------------------------------------------------------------- #
# Session
# --------------------------------------------------------------------------- #

class TestSession:
    def test_full_handshake_picks_the_demo_account(self):
        client, _ = client_with(
            (PayloadType.APPLICATION_AUTH_RES, {}),
            (PayloadType.GET_ACCOUNT_LIST_BY_ACCESS_TOKEN_RES, {"ctidTraderAccount": [
                {"ctidTraderAccountId": 111, "isLive": True, "traderLogin": 1},
                {"ctidTraderAccountId": 222, "isLive": False, "traderLogin": 2},
            ]}),
            (PayloadType.ACCOUNT_AUTH_RES, {}),
        )
        chosen = client.authenticate()
        assert chosen["ctidTraderAccountId"] == 222, "a demo must win over a live account"
        assert client.ctid_trader_account_id == 222
        assert client.authenticated is True

    def test_no_accounts_is_a_clear_error(self):
        client, _ = client_with(
            (PayloadType.APPLICATION_AUTH_RES, {}),
            (PayloadType.GET_ACCOUNT_LIST_BY_ACCESS_TOKEN_RES, {"ctidTraderAccount": []}),
        )
        with pytest.raises(OpenApiError, match="no accounts returned"):
            client.authenticate()

    def test_event_arriving_mid_request_is_queued_not_lost(self):
        client, _ = client_with(
            (MorePayload.SPOT_EVENT, {"symbolId": 1}),
            (MorePayload.TRADER_RES, {"trader": {"balance": 10}}),
        )
        client.ctid_trader_account_id = 999
        trader = client.get_trader()
        assert trader["balance"] == 10
        queued = client.next_event(0.1)
        assert queued is not None and queued["payloadType"] == MorePayload.SPOT_EVENT


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #

class TestReads:
    def test_get_symbols_returns_the_raw_list(self):
        client, _ = client_with(
            (MorePayload.SYMBOLS_LIST_RES, {"symbol": [
                {"symbolId": 1, "symbolName": "EURUSD"},
                {"symbolId": 2, "symbolName": "GBPUSD"},
            ]})
        )
        client.ctid_trader_account_id = 999
        symbols = client.get_symbols()
        assert [s["symbolName"] for s in symbols] == ["EURUSD", "GBPUSD"]

    def test_get_symbols_by_id_returns_full_records(self):
        client, _ = client_with(
            (MorePayload.SYMBOL_BY_ID_RES, {"symbol": [{"symbolId": 1, "digits": 5}]})
        )
        client.ctid_trader_account_id = 999
        assert client.get_symbols_by_id([1])[0]["digits"] == 5

    def test_get_trendbars_sends_the_right_period_for_the_timeframe(self):
        client, sock = client_with(
            (MorePayload.GET_TRENDBARS_RES, {"trendbar": [
                {"utcTimestampInMinutes": 1, "low": 110000, "deltaOpen": 0,
                 "deltaClose": 0, "deltaHigh": 0}
            ]})
        )
        client.ctid_trader_account_id = 999
        client.get_trendbars(7, period="H4", count=10)
        import json
        sent = json.loads(sock.sent[0])
        assert sent["payloadType"] == MorePayload.GET_TRENDBARS_REQ
        assert sent["payload"]["period"] == 10          # H4
        assert sent["payload"]["symbolId"] == 7

    def test_unknown_period_rejected(self):
        client = OpenApiClient()
        client.ctid_trader_account_id = 999
        with pytest.raises(OpenApiError, match="unknown period"):
            client.get_trendbars(1, period="H7")

    def test_get_candles_end_to_end(self):
        client, _ = client_with(
            (MorePayload.GET_TRENDBARS_RES, {"trendbar": [
                {"utcTimestampInMinutes": 29_000_000, "low": 110000,
                 "deltaOpen": 100, "deltaClose": 200, "deltaHigh": 500, "volume": 5},
            ]})
        )
        client.ctid_trader_account_id = 999
        candles = client.get_candles("EURUSD", symbol_id=1, digits=5, timeframe=Timeframe.H4)
        assert len(candles) == 1
        assert candles[0].close == pytest.approx(1.10200)
        assert candles[0].symbol == "EURUSD"

    def test_subscribe_spots_sends_symbol_ids(self):
        client, sock = client_with((MorePayload.SUBSCRIBE_SPOTS_RES, {}))
        client.ctid_trader_account_id = 999
        client.subscribe_spots([1, 2, 3])
        import json
        sent = json.loads(sock.sent[0])
        assert sent["payload"]["symbolId"] == [1, 2, 3]
