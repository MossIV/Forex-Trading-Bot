"""FIX 4.4 session layer (cTrader / BlackBull).

``simplefix`` handles encoding and decoding only. Everything that makes a FIX
session a *session* — sequence numbers, logon handshake, heartbeats, test
requests, clean logout — is implemented here. That is the accepted cost of D-019.

Spec references:
  - R-7.5   secrets stay in the environment; never log an encoded Logon
  - D-019   FIX 4.4 interface, `simplefix`, session layer is ours to write
  - R-12.3  startup reconciliation (the adapter built on this refuses to trade
            until local state and broker state agree)

**Logging rule, enforced not documented:** the password travels in tag 554 of
the Logon message. :func:`describe` renders messages with any sensitive tag
redacted, and it is the ONLY sanctioned way to render a message for output.
Never write ``raw`` bytes to a log — the Logon contains the password.
"""

from __future__ import annotations

import socket
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

import simplefix

from broker.fix_protocol import (
    FixSessionConfig,
    MsgType,
    as_str,
    build_heartbeat,
    build_logon,
    build_logout,
    build_message,
    build_test_request,
)

__all__ = [
    "FixSession",
    "FixSessionError",
    "FixConnectionError",
    "SensitiveLogonError",
    "describe",
    "REDACTED",
]

#: Tags whose values must never be rendered.
REDACT_TAGS: frozenset[int] = frozenset({554})  # 554 = Password

REDACTED = "***"

#: Tags worth showing when summarising a message.
SUMMARY_TAGS = (35, 34, 49, 56, 57, 58, 112, 141, 373, 372, 102)


class SensitiveLogonError(RuntimeError):
    """Raised when a Logon message would be written to output unredacted."""


class FixSessionError(RuntimeError):
    """The session could not be established, or was rejected by the server."""


class FixConnectionError(FixSessionError):
    """The transport failed."""


class Transport(Protocol):
    """Minimal socket surface, so tests can inject a fake."""

    def sendall(self, data: bytes) -> None: ...
    def recv(self, bufsize: int) -> bytes: ...
    def close(self) -> None: ...
    def settimeout(self, value: float) -> None: ...


def _decode(value: bytes | str) -> str:
    return value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)


def _int_tag(raw_tag: bytes | int) -> int:
    """simplefix yields tags as ``bytes`` in ``message.pairs`` but as ``int``
    from ``get()``. Comparing the two forms silently never matches."""
    if isinstance(raw_tag, int):
        return raw_tag
    return int(_decode(raw_tag))


def describe(message: simplefix.FixMessage | None, *, max_fields: int = 8) -> str:
    """Render a FIX message for logs with sensitive tags redacted.

    Returns e.g. ``35=A 34=1 49=demo... 56=CSERVER``. Any tag in
    :data:`REDACT_TAGS` is shown as ``***``, never by value — and a sensitive
    tag is never omitted merely because it is absent from the summary list.
    """
    if message is None:
        return "<no message>"

    pairs = [(_int_tag(tag), value) for tag, value in message.pairs]

    parts: list[str] = []
    for tag in SUMMARY_TAGS:
        value = next((v for t, v in pairs if t == tag), None)
        if value is None:
            continue
        parts.append(f"{tag}={REDACTED if tag in REDACT_TAGS else _decode(value)}")
        if len(parts) >= max_fields:
            break

    # Flag anything sensitive the summary list did not already cover.
    for tag, _ in pairs:
        if tag in REDACT_TAGS and not any(p.startswith(f"{tag}=") for p in parts):
            parts.append(f"{tag}={REDACTED}")
    return " ".join(parts)


@dataclass
class SessionStats:
    """Counters surfaced in the health check and the state store."""

    messages_sent: int = 0
    messages_received: int = 0
    heartbeats_sent: int = 0
    test_requests_received: int = 0
    last_received_at: datetime | None = None
    logon_at: datetime | None = None
    server_heartbeat_seconds: int | None = None


@dataclass
class FixSession:
    """One FIX session (QUOTE or TRADE). Not thread-safe; drive it from one loop."""

    config: FixSessionConfig
    logon_timeout: float = 10.0
    recv_buffer_size: int = 4096
    stats: SessionStats = field(default_factory=SessionStats)

    _sock: Transport | None = field(default=None, init=False, repr=False)
    _parser: simplefix.FixParser | None = field(default=None, init=False, repr=False)
    _outgoing_seq: int = field(default=1, init=False)
    _logged_on: bool = field(default=False, init=False)

    # ------------------------------------------------------------------ #
    # State
    # ------------------------------------------------------------------ #

    @property
    def is_logged_on(self) -> bool:
        return self._logged_on

    @property
    def outgoing_seq(self) -> int:
        return self._outgoing_seq

    # ------------------------------------------------------------------ #
    # Transport
    # ------------------------------------------------------------------ #

    def _open_transport(self) -> Transport:
        config = self.config
        raw = socket.create_connection((config.host, config.port), timeout=self.logon_timeout)
        if config.use_ssl:
            context = ssl.create_default_context()
            wrapped = context.wrap_socket(raw, server_hostname=config.host)
            wrapped.settimeout(self.logon_timeout)
            return wrapped
        raw.settimeout(self.logon_timeout)
        return raw

    # ------------------------------------------------------------------ #
    # Sending
    # ------------------------------------------------------------------ #

    def _send_raw(self, raw: bytes) -> None:
        """Send pre-encoded bytes. Never log ``raw`` — it may carry the password."""
        if self._sock is None:
            raise FixConnectionError("not connected")
        self._sock.sendall(raw)
        self.stats.messages_sent += 1

    def _next_seq(self) -> int:
        seq = self._outgoing_seq
        self._outgoing_seq += 1
        return seq

    def send(self, msg_type: MsgType | str, body: list[tuple[int, str]] | None = None) -> bytes:
        """Send an application/admin message, advancing the sequence number."""
        raw = build_message(self.config, msg_type, self._next_seq(), body)
        self._send_raw(raw)
        return raw

    # ------------------------------------------------------------------ #
    # Receiving
    # ------------------------------------------------------------------ #

    def next_message(
        self, timeout: float | None = None, *, auto_heartbeat: bool = True
    ) -> simplefix.FixMessage | None:
        """Return the next message, or None on timeout.

        Handles the administrative traffic a FIX session is required to answer:
        a Test Request is answered with a Heartbeat echoing tag 112, and a
        Heartbeat is absorbed.
        """
        if self._parser is None or self._sock is None:
            raise FixConnectionError("not connected")

        deadline = time.monotonic() + (timeout if timeout is not None else self.logon_timeout)
        while True:
            message = self._parser.get_message()
            if message is not None:
                self.stats.messages_received += 1
                self.stats.last_received_at = datetime.now().astimezone()

                msg_type = as_str(message, 35)
                # Admin filtering is steady-state behaviour only. During the
                # logon handshake the caller wants the first message verbatim —
                # swallowing a heartbeat there turned a real rejection into a
                # misleading "no Logon response" timeout.
                if auto_heartbeat:
                    if msg_type == MsgType.TEST_REQUEST.value:
                        self.stats.test_requests_received += 1
                        self.send_heartbeat(test_req_id=as_str(message, 112))
                        continue
                    if msg_type == MsgType.HEARTBEAT.value:
                        continue
                return message

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(self.recv_buffer_size)
            except (socket.timeout, TimeoutError):
                return None
            except OSError as exc:
                raise FixConnectionError(f"receive failed: {exc}") from exc
            if not chunk:
                self._logged_on = False
                raise FixConnectionError("connection closed by peer")
            self._parser.append_buffer(chunk)

    # ------------------------------------------------------------------ #
    # Session lifecycle
    # ------------------------------------------------------------------ #

    def connect(self) -> bool:
        """Open the transport, send Logon, and wait for the server's Logon.

        Returns True on success. Raises :class:`FixSessionError` with the
        server's own reason text on rejection, so a failed logon is diagnosable
        rather than a silent timeout.
        """
        self._parser = simplefix.FixParser()
        self._outgoing_seq = 1
        try:
            self._sock = self._open_transport()
        except (OSError, ssl.SSLError) as exc:
            raise FixConnectionError(f"cannot reach {self.config.label}: {exc}") from exc

        # build_logon returns bytes containing the password; deliberately not logged.
        self._send_raw(build_logon(self.config, self._next_seq()))
        self.stats.logon_at = datetime.now().astimezone()

        message = self.next_message(self.logon_timeout, auto_heartbeat=False)
        if message is None:
            self.disconnect()
            raise FixSessionError(
                f"no Logon response from {self.config.label} within {self.logon_timeout}s"
            )

        msg_type = as_str(message, 35)
        if msg_type == MsgType.LOGON.value:
            self._logged_on = True
            interval = as_str(message, 108)
            self.stats.server_heartbeat_seconds = int(interval) if interval else None
            return True

        reason = as_str(message, 58) or ""
        detail = describe(message)
        self.disconnect()
        if msg_type == MsgType.LOGOUT.value:
            raise FixSessionError(f"server rejected Logon (Logout): {reason!r} | {detail}")
        if msg_type == MsgType.REJECT.value:
            raise FixSessionError(f"server rejected Logon (Reject): {reason!r} | {detail}")
        raise FixSessionError(f"unexpected response to Logon: {detail}")

    def send_heartbeat(self, test_req_id: str | None = None) -> None:
        self._send_raw(build_heartbeat(self.config, self._next_seq(), test_req_id=test_req_id))
        self.stats.heartbeats_sent += 1

    def send_test_request(self, test_req_id: str) -> None:
        self._send_raw(build_test_request(self.config, self._next_seq(), test_req_id))

    def logout(self, text: str | None = None) -> None:
        """Send a Logout and close. Safe to call when already disconnected."""
        if self._sock is None:
            return
        try:
            self._send_raw(build_logout(self.config, self._next_seq(), text=text))
        except (OSError, FixConnectionError):
            pass  # the socket may already be gone; closing is what matters
        finally:
            self.disconnect()

    def disconnect(self) -> None:
        self._logged_on = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    # ------------------------------------------------------------------ #

    def __enter__(self) -> "FixSession":
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.logout("client disconnected")
