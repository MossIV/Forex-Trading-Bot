"""cTrader Open API protocol layer — JSON over TLS (no SDK, no Twisted).

Spec references:
  - R-7.1   strategies never talk to the broker; only the execution engine does
  - R-7.2   every broker adapter inherits one ABC
  - R-7.4   broker-agnostic: no broker types leak upward
  - D-026   FIX is a retail exclusion at BlackBull; Open API is the pivot
  - D-027   transport is hand-rolled JSON, NOT Spotware's OpenApiPy SDK

Why not the official SDK (measured, not assumed): ``ctrader-open-api`` 0.9.2
hard-pins five dependencies with ``==``, including ``protobuf==3.20.1`` and
``pyOpenSSL==24.1.0`` — the latter conflicts with a modern ``cryptography`` and
broke ``service_identity``, degrading TLS hostname verification. JSON on port
5036 needs none of it.

Wire format
-----------
Each message is a JSON object::

    {"clientMsgId": "<uuid>", "payloadType": 2100, "payload": {...}}

and on the socket it is framed. **The framing for JSON-over-TCP is not stated in
the cTrader documentation**, so this module supports both candidates and does not
pretend to know which is right:

* ``length``  — 4-byte big-endian unsigned length prefix. This is what the SDK's
  own ``TcpProtocol`` uses (it subclasses Twisted's ``Int32StringReceiver``), so
  it is the strong default.
* ``newline`` — newline-delimited JSON.

Settle it empirically with ``scripts/openapi_probe.py`` before relying on either.

**Secrets.** ``clientSecret``, ``accessToken``, ``refreshToken`` and ``code`` are
masked by :func:`redact`, which is the only sanctioned way to render a message
for output.
"""

from __future__ import annotations

import json
import struct
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping

__all__ = [
    "PayloadType",
    "payload_name",
    "Framing",
    "OpenApiProtocolError",
    "MessageFramer",
    "encode_message",
    "decode_message",
    "redact",
    "MASKED_KEYS",
]

#: 4-byte big-endian length prefix — the SDK's framing.
LENGTH_PREFIX = struct.Struct(">I")

#: Upper bound on a single message, mirroring the SDK's MAX_LENGTH.
MAX_MESSAGE_SIZE = 15_000_000

#: Keys whose values must never be rendered.
MASKED_KEYS: frozenset[str] = frozenset(
    {"clientSecret", "accessToken", "refreshToken", "password", "code"}
)

MASK = "***"

#: Sentinel meaning "one frame was consumed but it was not a message".
#: Distinguishes "skip and keep parsing" from None, which means "need more bytes" —
#: conflating the two stalls the loop and delays everything behind the bad frame.
_SKIP = object()


class PayloadType:
    """Payload type integers for the messages this bot uses.

    Values were read from the official SDK's generated protobuf classes rather
    than transcribed from documentation, so they are exact.
    """

    HEARTBEAT_EVENT = 51

    APPLICATION_AUTH_REQ = 2100
    APPLICATION_AUTH_RES = 2101
    ACCOUNT_AUTH_REQ = 2102
    ACCOUNT_AUTH_RES = 2103

    ERROR_RES = 2142

    GET_ACCOUNT_LIST_BY_ACCESS_TOKEN_REQ = 2149
    GET_ACCOUNT_LIST_BY_ACCESS_TOKEN_RES = 2150

    #: Human-readable names, for logs. Unknown types fall back to the integer.
    _NAMES: Mapping[int, str] = {
        51: "ProtoHeartbeatEvent",
        2100: "ProtoOAApplicationAuthReq",
        2101: "ProtoOAApplicationAuthRes",
        2102: "ProtoOAAccountAuthReq",
        2103: "ProtoOAAccountAuthRes",
        2142: "ProtoOAErrorRes",
        2149: "ProtoOAGetAccountListByAccessTokenReq",
        2150: "ProtoOAGetAccountListByAccessTokenRes",
    }


def payload_name(payload_type: int) -> str:
    """Readable name for a payload type, or its integer if unknown."""
    return PayloadType._NAMES.get(payload_type, f"payloadType={payload_type}")


class Framing(str):
    """Framing strategy for messages on the socket.

    ``RAW`` is what cTrader's JSON-over-TCP actually uses, established
    empirically on 2026-10-04 rather than taken from documentation: the server
    replies with **concatenated JSON objects and no delimiter at all** — no
    length prefix (the first byte is ``{``, which decodes as an absurd length)
    and no newline (a 73-byte reply contained no LF). Objects are framed by
    parsing them.

    ``LENGTH`` and ``NEWLINE`` are retained: LENGTH is what the official SDK uses
    for *protobuf* on port 5035, and NEWLINE is the other conventional choice, so
    keeping both makes the assumption explicit and testable rather than implicit.
    """

    RAW = "raw"
    LENGTH = "length"
    NEWLINE = "newline"

    #: Settled by observation against demo.ctraderapi.com:5036.
    DEFAULT = RAW

    @classmethod
    def parse(cls, value: str) -> str:
        normalised = (value or "").strip().lower()
        if normalised not in (cls.RAW, cls.LENGTH, cls.NEWLINE):
            raise OpenApiProtocolError(
                f"unknown framing {value!r}; expected one of "
                f"{cls.RAW!r}, {cls.LENGTH!r}, {cls.NEWLINE!r}"
            )
        return normalised


class OpenApiProtocolError(RuntimeError):
    """A message could not be built, framed or parsed."""


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #

def redact(value: Any) -> Any:
    """Recursively mask secret values so a message can be logged safely."""
    if isinstance(value, Mapping):
        return {
            key: (MASK if key in MASKED_KEYS else redact(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


# --------------------------------------------------------------------------- #
# Encoding
# --------------------------------------------------------------------------- #

def encode_message(
    payload_type: int,
    payload: Mapping[str, Any] | None = None,
    *,
    client_msg_id: str | None = None,
) -> bytes:
    """Serialise one message to JSON bytes (unframed)."""
    if not isinstance(payload_type, int) or payload_type <= 0:
        raise OpenApiProtocolError(f"payload_type must be a positive int, got {payload_type!r}")
    envelope = {
        "clientMsgId": client_msg_id or str(uuid.uuid4()),
        "payloadType": payload_type,
        "payload": dict(payload or {}),
    }
    try:
        return json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise OpenApiProtocolError(f"payload is not JSON-serialisable: {exc}") from exc


def decode_message(raw: bytes | str) -> dict[str, Any]:
    """Parse one message. Raises on anything that is not a valid envelope."""
    try:
        decoded = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise OpenApiProtocolError(f"not valid JSON: {exc}") from exc
    if not isinstance(decoded, dict):
        raise OpenApiProtocolError(f"message must be a JSON object, got {type(decoded).__name__}")
    if "payloadType" not in decoded:
        raise OpenApiProtocolError("message is missing 'payloadType'")
    return decoded


def frame(data: bytes, framing: str = Framing.DEFAULT) -> bytes:
    """Apply the socket framing to an already-encoded message.

    ``RAW`` is a no-op: cTrader's JSON-over-TCP expects the bare JSON object.
    """
    framing = Framing.parse(framing)
    if framing == Framing.RAW:
        return data
    if framing == Framing.LENGTH:
        return LENGTH_PREFIX.pack(len(data)) + data
    return data + b"\n"


# --------------------------------------------------------------------------- #
# Decoding a stream
# --------------------------------------------------------------------------- #

@dataclass
class MessageFramer:
    """Accumulates socket bytes and yields complete messages.

    A socket read is not a message boundary: one ``recv`` may carry half a
    message, or three. This buffers, so partial messages are held until complete
    rather than being dropped or mis-parsed — the failure mode that makes a
    client "randomly" miss responses.

    ``bad_messages`` counts frames that arrived complete but were unparseable, so
    a caller can tell "no data" apart from "garbage data".
    """

    framing: str = Framing.DEFAULT
    max_message_size: int = MAX_MESSAGE_SIZE
    _buffer: bytearray = field(default_factory=bytearray, repr=False)
    bad_messages: int = 0

    def __post_init__(self) -> None:
        self.framing = Framing.parse(self.framing)

    @property
    def pending_bytes(self) -> int:
        """Bytes held awaiting the rest of their message."""
        return len(self._buffer)

    def feed(self, chunk: bytes) -> list[dict[str, Any]]:
        """Add socket bytes; return whatever complete messages are now available."""
        if chunk:
            self._buffer.extend(chunk)

        messages: list[dict[str, Any]] = []
        while True:
            raw = self._take_one()
            if raw is None:
                break
            if raw is _SKIP:
                self.bad_messages += 1
                continue
            if isinstance(raw, dict):        # RAW framing decodes in place
                if "payloadType" in raw:
                    messages.append(raw)
                else:
                    self.bad_messages += 1
                continue
            try:
                messages.append(decode_message(raw))
            except OpenApiProtocolError:
                self.bad_messages += 1
        return messages

    def _take_one(self) -> bytes | dict[str, Any] | object | None:
        """Pop one complete frame, None if more bytes are needed, or _SKIP."""
        if self.framing == Framing.RAW:
            return self._take_raw()

        if self.framing == Framing.LENGTH:
            if len(self._buffer) < LENGTH_PREFIX.size:
                return None
            (size,) = LENGTH_PREFIX.unpack_from(self._buffer)
            if size > self.max_message_size:
                raise OpenApiProtocolError(
                    f"declared message size {size} exceeds the {self.max_message_size} limit; "
                    f"the framing assumption is probably wrong for this endpoint"
                )
            end = LENGTH_PREFIX.size + size
            if len(self._buffer) < end:
                return None
            raw = bytes(self._buffer[LENGTH_PREFIX.size:end])
            del self._buffer[:end]
            return raw

        index = self._buffer.find(b"\n")
        if index == -1:
            if len(self._buffer) > self.max_message_size:
                raise OpenApiProtocolError(
                    "no newline within the size limit; the framing assumption is probably wrong"
                )
            return None
        raw = bytes(self._buffer[:index])
        del self._buffer[: index + 1]
        return raw

    def _take_raw(self) -> dict[str, Any] | object | None:
        """Frame by parsing.

        cTrader's JSON-over-TCP sends concatenated JSON objects with no delimiter,
        so the only reliable boundary is the end of a complete JSON value. A
        whitespace-tolerant raw decoder handles that; anything incomplete simply
        waits for more bytes.

        Returns ``_SKIP`` for a complete-but-non-object value, so the caller keeps
        parsing instead of stalling as if it needed more data.

        **Offsets are computed in BYTES, not characters.** ``raw_decode`` returns a
        *character* offset, but the buffer is bytes. Any non-ASCII character in a
        message (multi-byte in UTF-8) makes the two diverge, and deleting the wrong
        number of bytes leaves trailing garbage at the head of the buffer that never
        parses again — silently corrupting every subsequent message. This was real:
        a 2714-symbol response left 3 stray bytes and broke every later request.
        """
        try:
            text = self._buffer.decode("utf-8")
        except UnicodeDecodeError:
            # A multi-byte character is split across reads; wait for the rest.
            return None

        stripped = text.lstrip()
        if not stripped:
            del self._buffer[:]
            return None

        try:
            value, end = json.JSONDecoder().raw_decode(stripped)
        except json.JSONDecodeError:
            if len(self._buffer) > self.max_message_size:
                raise OpenApiProtocolError(
                    "no complete JSON object within the size limit; "
                    "the framing assumption is probably wrong"
                )
            return None

        # Character offset -> byte offset. Never delete by character count.
        leading_whitespace = len(text) - len(stripped)
        consumed = len(text[: leading_whitespace + end].encode("utf-8"))
        del self._buffer[:consumed]
        return value if isinstance(value, dict) else _SKIP

    def messages(self) -> Iterator[dict[str, Any]]:
        """Drain everything currently buffered."""
        yield from self.feed(b"")
