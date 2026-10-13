"""FIX session layer tests — no network, no credentials.

A fake transport stands in for the socket so the handshake, the admin-message
handling and the failure paths are all exercised deterministically.
"""

from __future__ import annotations

import socket

import pytest
import simplefix

from broker.fix_protocol import (
    FixSessionConfig,
    MsgType,
    SessionRole,
    build_logon,
    build_message,
)
from broker.fix_session import (
    REDACTED,
    FixConnectionError,
    FixSession,
    FixSessionError,
    describe,
)


class FakeTransport:
    """Scripted stand-in for a socket."""

    def __init__(self, incoming: bytes = b"", eof_after_drain: bool = False) -> None:
        self.sent: list[bytes] = []
        self.incoming = bytearray(incoming)
        self.closed = False
        self.timeout: float | None = None
        self.eof_after_drain = eof_after_drain

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, bufsize: int) -> bytes:
        if not self.incoming:
            if self.eof_after_drain:
                return b""          # signals "peer closed the connection"
            raise socket.timeout()
        chunk = bytes(self.incoming[:bufsize])
        del self.incoming[:bufsize]
        return chunk

    def close(self) -> None:
        self.closed = True

    def settimeout(self, value: float) -> None:
        self.timeout = value

    @property
    def sent_text(self) -> list[str]:
        return [chunk.replace(b"\x01", b"|").decode() for chunk in self.sent]


CLIENT = FixSessionConfig(
    host="demo.invalid",
    port=5212,
    sender_comp_id="demo.blackbull.TESTACCOUNT",
    role=SessionRole.TRADE,
    password="pw-should-never-appear",
)

SERVER = FixSessionConfig(
    host="demo.invalid", port=5212, sender_comp_id="CSERVER", role=SessionRole.TRADE
)


def server_logon(seq: int = 1, heartbeat: int = 30) -> bytes:
    return build_message(
        SERVER, MsgType.LOGON, seq, [(98, "0"), (108, str(heartbeat))], sending_time=None
    )


def server_logout(seq: int, text: str) -> bytes:
    return build_message(SERVER, MsgType.LOGOUT, seq, [(58, text)])


def server_reject(seq: int, reason: int, text: str) -> bytes:
    return build_message(SERVER, MsgType.REJECT, seq, [(373, str(reason)), (58, text)])


def server_test_request(seq: int, req_id: str) -> bytes:
    return build_message(SERVER, MsgType.TEST_REQUEST, seq, [(112, req_id)])


def server_heartbeat(seq: int, req_id: str | None = None) -> bytes:
    body = [(112, req_id)] if req_id else None
    return build_message(SERVER, MsgType.HEARTBEAT, seq, body)


def make_session(fake: FakeTransport, timeout: float = 0.2) -> FixSession:
    session = FixSession(CLIENT, logon_timeout=timeout)
    session._open_transport = lambda: fake  # type: ignore[method-assign]
    return session


# --------------------------------------------------------------------------- #
# Redaction — the rule that must never regress
# --------------------------------------------------------------------------- #

class TestRedaction:
    def test_password_tag_is_redacted(self):
        message = simplefix.FixMessage()
        message.append_pair(35, "A")
        message.append_pair(554, "super-secret")
        rendered = describe(message)
        assert "super-secret" not in rendered
        assert f"554={REDACTED}" in rendered

    def test_describe_never_leaks_the_configured_password(self):
        raw = build_logon(CLIENT, 1)
        parser = simplefix.FixParser()
        parser.append_buffer(raw)
        rendered = describe(parser.get_message())
        assert "pw-should-never-appear" not in rendered

    def test_describe_handles_none(self):
        assert describe(None) == "<no message>"

    def test_describe_shows_type_and_sequence(self):
        parser = simplefix.FixParser()
        parser.append_buffer(server_logon(seq=7))
        rendered = describe(parser.get_message())
        assert "35=A" in rendered
        assert "34=7" in rendered


# --------------------------------------------------------------------------- #
# Logon handshake
# --------------------------------------------------------------------------- #

class TestConnect:
    def test_successful_logon(self):
        fake = FakeTransport(server_logon(heartbeat=25))
        session = make_session(fake)
        assert session.connect() is True
        assert session.is_logged_on is True
        assert session.stats.server_heartbeat_seconds == 25
        assert session.stats.logon_at is not None

    def test_logon_is_sent_and_advances_the_sequence(self):
        fake = FakeTransport(server_logon())
        session = make_session(fake)
        session.connect()
        assert len(fake.sent) == 1
        assert session.outgoing_seq == 2
        assert "35=A" in fake.sent_text[0]
        assert "49=demo.blackbull.TESTACCOUNT" in fake.sent_text[0]
        assert "57=TRADE" in fake.sent_text[0]

    def test_no_response_times_out_and_closes(self):
        fake = FakeTransport(b"")
        session = make_session(fake, timeout=0.05)
        with pytest.raises(FixSessionError, match="no Logon response"):
            session.connect()
        assert session.is_logged_on is False
        assert fake.closed is True

    def test_server_logout_gives_the_reason(self):
        fake = FakeTransport(server_logout(1, "Invalid credentials"))
        session = make_session(fake)
        with pytest.raises(FixSessionError) as excinfo:
            session.connect()
        assert "Invalid credentials" in str(excinfo.value)
        assert fake.closed is True

    def test_server_reject_gives_the_reason(self):
        fake = FakeTransport(server_reject(1, 5, "bad SenderCompID"))
        session = make_session(fake)
        with pytest.raises(FixSessionError, match="bad SenderCompID"):
            session.connect()

    def test_unexpected_response_is_reported(self):
        fake = FakeTransport(server_heartbeat(1))
        session = make_session(fake)
        with pytest.raises(FixSessionError, match="unexpected response"):
            session.connect()

    def test_unreachable_host_raises_connection_error(self):
        session = FixSession(
            FixSessionConfig(
                host="127.0.0.1", port=1, sender_comp_id="x", role=SessionRole.TRADE
            ),
            logon_timeout=0.2,
        )
        with pytest.raises(FixConnectionError, match="cannot reach"):
            session.connect()

    def test_connect_does_not_leak_password_into_stats(self):
        fake = FakeTransport(server_logon())
        session = make_session(fake)
        session.connect()
        assert "pw-should-never-appear" not in repr(session.stats)
        assert "pw-should-never-appear" not in repr(session)


# --------------------------------------------------------------------------- #
# Admin traffic
# --------------------------------------------------------------------------- #

class TestAdminMessages:
    def test_test_request_is_answered_with_echoed_id(self):
        fake = FakeTransport(server_logon() + server_test_request(2, "REQ-9"))
        session = make_session(fake)
        session.connect()
        assert session.next_message(0.2) is None
        assert session.stats.test_requests_received == 1
        assert session.stats.heartbeats_sent == 1
        last = fake.sent_text[-1]
        assert "35=0" in last and "112=REQ-9" in last

    def test_unsolicited_heartbeat_is_absorbed(self):
        fake = FakeTransport(server_logon() + server_heartbeat(2))
        session = make_session(fake)
        session.connect()
        assert session.next_message(0.2) is None

    def test_peer_close_raises(self):
        fake = FakeTransport(server_logon(), eof_after_drain=True)
        session = make_session(fake)
        session.connect()
        with pytest.raises(FixConnectionError, match="closed by peer"):
            session.next_message(0.2)
        assert session.is_logged_on is False

    def test_heartbeat_arriving_as_the_logon_reply_is_not_swallowed(self):
        # Regression: unconditional heartbeat absorption turned a real reply
        # into a misleading "no Logon response" timeout.
        fake = FakeTransport(server_heartbeat(1))
        session = make_session(fake, timeout=0.05)
        with pytest.raises(FixSessionError, match="unexpected response"):
            session.connect()

    def test_send_advances_sequence(self):
        fake = FakeTransport(server_logon())
        session = make_session(fake)
        session.connect()
        before = session.outgoing_seq
        session.send(MsgType.MARKET_DATA_REQUEST, [(262, "EURUSD")])
        assert session.outgoing_seq == before + 1

    def test_send_before_connect_raises(self):
        session = FixSession(CLIENT)
        with pytest.raises(FixConnectionError, match="not connected"):
            session.send(MsgType.HEARTBEAT)


# --------------------------------------------------------------------------- #
# Teardown
# --------------------------------------------------------------------------- #

class TestLogout:
    def test_logout_sends_and_closes(self):
        fake = FakeTransport(server_logon())
        session = make_session(fake)
        session.connect()
        session.logout("done")
        assert "35=5" in fake.sent_text[-1]
        assert "58=done" in fake.sent_text[-1]
        assert fake.closed is True
        assert session.is_logged_on is False

    def test_logout_is_safe_when_never_connected(self):
        session = FixSession(CLIENT)
        session.logout()  # must not raise

    def test_disconnect_is_idempotent(self):
        fake = FakeTransport(server_logon())
        session = make_session(fake)
        session.connect()
        session.disconnect()
        session.disconnect()

    def test_context_manager_connects_and_logs_out(self):
        fake = FakeTransport(server_logon())
        session = make_session(fake)
        with session as active:
            assert active.is_logged_on is True
        assert fake.closed is True
        assert "35=5" in fake.sent_text[-1]
