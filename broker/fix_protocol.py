"""cTrader FIX 4.4 protocol layer (BlackBull Markets).

Spec references:
  - R-7.1   strategies never talk to the broker; only the execution engine does
  - R-7.2   every broker adapter inherits one ABC
  - R-7.4   broker-agnostic: no broker types leak upward
  - D-019   FIX 4.4 is the broker interface (replacing the cTrader Open API plan)
  - D-018   facts need a primary source — see the V-items below

Why FIX rather than the cTrader Open API: BlackBull provisioned FIX credentials,
cTrader's FIX engine is free to account holders, and `quickfix` (the C++ engine)
**fails to build** on this machine and would need a full C++ toolchain on the
ARM64 VPS. `simplefix` is pure Python, so the whole stack stays portable and the
$0-hosting decision (D-007) holds.

Connection facts verified 2026-10-04 — all four ports reachable from the dev host:

| Session | Host | SSL | Plain | SenderSubID |
|---|---|---|---|---|
| Price | demo.cfixapi.com | 5211 | 5201 | QUOTE |
| Trade | demo.cfixapi.com | 5212 | 5202 | TRADE |

⚠️ **Secrets.** The login password lives in the environment, never in this file or
in git. ``FixSessionConfig.password`` is excluded from ``repr()`` so it cannot leak
through a log line or an f-string. Never log an encoded Logon message — it carries
the password in tag 554.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

import simplefix

__all__ = [
    "MsgType",
    "FixSessionConfig",
    "SessionRole",
    "build_message",
    "build_logon",
    "build_logout",
    "build_heartbeat",
    "build_test_request",
    "parse_message",
    "as_str",
    "compute_checksum",
    "verify_checksum",
    "SOH",
]

#: FIX field delimiter.
SOH = b"\x01"

#: cTrader requires TargetCompID to be this literal value.
TARGET_COMP_ID = "CSERVER"

#: Environment variable prefix for the FIX connection settings.
ENV_PREFIX = "BLACKBULL_FIX"


class SessionRole(str, Enum):
    """A FIX connection is one of two independent sessions, each with its own
    sequence numbers: market data (QUOTE) and order flow (TRADE)."""

    QUOTE = "QUOTE"
    TRADE = "TRADE"

    @classmethod
    def _missing_(cls, value: object) -> "SessionRole | None":
        """Accept any casing — ``SessionRole("quote")`` must not blow up.

        Config files are written by humans and YAML is case-sensitive, so a
        lowercase ``role: quote`` would otherwise fail at session setup.
        """
        if isinstance(value, str):
            wanted = value.strip().upper()
            for member in cls:
                if member.value == wanted:
                    return member
        return None


class MsgType(str, Enum):
    """MsgType (tag 35) values used by the cTrader FIX engine."""

    # Session / admin
    HEARTBEAT = "0"
    TEST_REQUEST = "1"
    RESEND_REQUEST = "2"
    REJECT = "3"
    SEQUENCE_RESET = "4"
    LOGOUT = "5"
    LOGON = "A"

    # Market data
    MARKET_DATA_REQUEST = "V"
    MARKET_DATA_SNAPSHOT = "W"
    MARKET_DATA_INCREMENTAL = "X"
    SECURITY_LIST_REQUEST = "x"
    SECURITY_LIST = "y"

    # Order flow
    NEW_ORDER_SINGLE = "D"
    ORDER_CANCEL_REQUEST = "F"
    ORDER_CANCEL_REPLACE_REQUEST = "G"
    EXECUTION_REPORT = "8"
    ORDER_STATUS_REQUEST = "H"
    ORDER_MASS_STATUS_REQUEST = "AF"
    REQUEST_FOR_POSITIONS = "AN"
    POSITION_REPORT = "AP"

    # Application-level rejection
    BUSINESS_MESSAGE_REJECT = "j"


@dataclass(frozen=True, slots=True)
class FixSessionConfig:
    """Connection settings for one FIX session.

    ``password`` is excluded from ``repr`` deliberately — a config object gets
    logged far more often than anyone expects.
    """

    host: str
    port: int
    sender_comp_id: str
    role: SessionRole
    target_comp_id: str = TARGET_COMP_ID
    heartbeat_interval: int = 30
    username: str = ""
    password: str = field(default="", repr=False)
    use_ssl: bool = True
    reset_seq_num: bool = True

    def __post_init__(self) -> None:
        if self.port <= 0 or self.port > 65535:
            raise ValueError(f"invalid port {self.port}")
        if not self.sender_comp_id:
            raise ValueError("sender_comp_id is required (format <env>.<brokerUID>.<login>)")
        if self.heartbeat_interval <= 0:
            raise ValueError("heartbeat_interval must be positive")
        if not self.username:
            # BlackBull requires tag 553 even though the cTrader spec lists it as
            # optional. The trader login is the trailing component of
            # SenderCompID, so derive it rather than making it a second secret
            # to configure and get wrong.
            object.__setattr__(self, "username", self.trader_login)

    @property
    def trader_login(self) -> str:
        """The ``<Trader Login>`` component of ``<env>.<brokerUID>.<login>``."""
        return self.sender_comp_id.rsplit(".", 1)[-1]

    @property
    def sender_sub_id(self) -> str:
        """cTrader requires this to match the session qualifier."""
        return self.role.value

    @property
    def target_sub_id(self) -> str:
        return self.role.value

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port} [{self.role.value}]"

    @classmethod
    def from_env(
        cls,
        role: SessionRole | str = SessionRole.TRADE,
        *,
        prefix: str = ENV_PREFIX,
    ) -> "FixSessionConfig":
        """Build a config from environment variables.

        Expected (see ``.env.example``)::

            BLACKBULL_FIX_HOST=demo.cfixapi.com
            BLACKBULL_FIX_QUOTE_PORT=5211
            BLACKBULL_FIX_TRADE_PORT=5212
            BLACKBULL_FIX_SENDER_COMP_ID=demo.<broker>.<login>
            BLACKBULL_FIX_PASSWORD=...            # secret, never committed
            BLACKBULL_FIX_USE_SSL=true
        """
        role = SessionRole(role)

        def setting(name: str, default: str | None = None) -> str | None:
            """Per-session setting, falling back to the shared one.

            cTrader issues a SEPARATE credential set for the price (QUOTE) and
            trade (TRADE) connections, so each may have its own password or
            SenderCompID. Resolve ``<PREFIX>_<ROLE>_<NAME>`` first, then
            ``<PREFIX>_<NAME>``.
            """
            per_session = os.environ.get(f"{prefix}_{role.value}_{name}")
            if per_session:
                return per_session
            if default is not None:
                return os.environ.get(f"{prefix}_{name}", default)
            return os.environ.get(f"{prefix}_{name}")

        try:
            host = os.environ[f"{prefix}_HOST"]
            port = int(os.environ[f"{prefix}_{role.value}_PORT"])
            sender = setting("SENDER_COMP_ID")
        except KeyError as exc:
            raise KeyError(
                f"missing FIX setting {exc.args[0]!r}; copy .env.example to .env and fill it in"
            ) from exc
        if not sender:
            raise KeyError(
                f"missing FIX setting {prefix}_SENDER_COMP_ID (or {prefix}_{role.value}_SENDER_COMP_ID)"
            )

        use_ssl = os.environ.get(f"{prefix}_USE_SSL", "true").strip().lower() in {
            "1", "true", "yes", "y", "on",
        }
        return cls(
            host=host,
            port=port,
            sender_comp_id=sender,
            role=role,
            target_comp_id=setting("TARGET_COMP_ID", TARGET_COMP_ID) or TARGET_COMP_ID,
            heartbeat_interval=int(os.environ.get(f"{prefix}_HEARTBEAT_INTERVAL", "30")),
            username=setting("USERNAME", "") or "",
            password=setting("PASSWORD", "") or "",
            use_ssl=use_ssl,
            reset_seq_num=os.environ.get(f"{prefix}_RESET_SEQ_NUM", "true").strip().lower()
            in {"1", "true", "yes", "y", "on"},
        )


def _utc_timestamp(moment: datetime | None = None) -> str:
    """FIX UTCTimestamp: ``YYYYMMDD-HH:MM:SS.mmm``."""
    moment = moment or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("SendingTime must be timezone-aware (R-13.4)")
    return moment.astimezone(timezone.utc).strftime("%Y%m%d-%H:%M:%S.") + f"{moment.microsecond // 1000:03d}"


def build_message(
    config: FixSessionConfig,
    msg_type: MsgType | str,
    seq_num: int,
    body_fields: list[tuple[int, str]] | None = None,
    *,
    sending_time: datetime | None = None,
) -> bytes:
    """Assemble a FIX message with cTrader's required standard header.

    ``simplefix`` computes BodyLength (9) and CheckSum (10) on ``encode()``, so
    the field ordering below only needs to put the header in the spec's order.
    """
    if seq_num < 1:
        raise ValueError(f"MsgSeqNum must be >= 1, got {seq_num}")
    value = msg_type.value if isinstance(msg_type, MsgType) else msg_type

    message = simplefix.FixMessage()
    message.append_pair(8, "FIX.4.4")                       # BeginString
    message.append_pair(35, value)                          # MsgType
    message.append_pair(49, config.sender_comp_id)          # SenderCompID
    message.append_pair(56, config.target_comp_id)          # TargetCompID
    message.append_pair(57, config.target_sub_id)           # TargetSubID
    message.append_pair(50, config.sender_sub_id)           # SenderSubID
    message.append_pair(34, str(seq_num))                   # MsgSeqNum
    message.append_pair(52, _utc_timestamp(sending_time))   # SendingTime
    for tag, field_value in body_fields or []:
        message.append_pair(tag, str(field_value))
    return message.encode()


def build_logon(
    config: FixSessionConfig,
    seq_num: int = 1,
    *,
    sending_time: datetime | None = None,
) -> bytes:
    """Logon (35=A).

    ⚠️ The returned bytes contain the password in tag 554 (if configured).
    **Never log or persist this message.**
    """
    body: list[tuple[int, str]] = [
        (98, "0"),                                    # EncryptMethod: none
        (108, str(config.heartbeat_interval)),        # HeartBtInt
    ]
    if config.reset_seq_num:
        body.append((141, "Y"))                       # ResetSeqNumFlag
    if config.username:
        # BlackBull returns "Username is required" without this, despite the
        # cTrader spec listing Username as optional.
        body.append((553, config.username))           # Username
    if config.password:
        body.append((554, config.password))           # Password
    return build_message(config, MsgType.LOGON, seq_num, body, sending_time=sending_time)


def build_logout(
    config: FixSessionConfig,
    seq_num: int,
    *,
    text: str | None = None,
    sending_time: datetime | None = None,
) -> bytes:
    body = [(58, text)] if text else None
    return build_message(config, MsgType.LOGOUT, seq_num, body, sending_time=sending_time)


def build_heartbeat(
    config: FixSessionConfig,
    seq_num: int,
    *,
    test_req_id: str | None = None,
    sending_time: datetime | None = None,
) -> bytes:
    """Heartbeat (35=0). Echo ``test_req_id`` when answering a Test Request."""
    body = [(112, test_req_id)] if test_req_id else None
    return build_message(config, MsgType.HEARTBEAT, seq_num, body, sending_time=sending_time)


def build_test_request(
    config: FixSessionConfig,
    seq_num: int,
    test_req_id: str,
    *,
    sending_time: datetime | None = None,
) -> bytes:
    return build_message(
        config, MsgType.TEST_REQUEST, seq_num, [(112, test_req_id)], sending_time=sending_time
    )


def parse_message(raw: bytes) -> simplefix.FixMessage | None:
    """Parse a raw FIX message. Returns None if the buffer holds no complete message."""
    parser = simplefix.FixParser()
    parser.append_buffer(raw)
    return parser.get_message()


def as_str(message: simplefix.FixMessage, tag: int, default: str | None = None) -> str | None:
    """Read a tag as ``str``. simplefix hands back ``bytes``, which silently
    fails every ``== "A"`` comparison if you forget to decode it."""
    value = message.get(tag)
    if value is None:
        return default
    return value.decode("ascii") if isinstance(value, bytes) else str(value)


def compute_checksum(raw: bytes) -> int:
    """FIX CheckSum: sum of every byte preceding tag 10, modulo 256.

    Implemented independently of simplefix so tests can cross-check the encoder.
    """
    index = raw.rfind(b"10=")
    if index == -1:
        raise ValueError("no checksum field (tag 10) in message")
    return sum(raw[:index]) % 256


def verify_checksum(raw: bytes) -> bool:
    """True when the message's CheckSum field matches a recomputed checksum."""
    index = raw.rfind(b"10=")
    if index == -1:
        return False
    tail = raw[index + 3:].split(SOH)[0]
    try:
        declared = int(tail)
    except ValueError:
        return False
    return declared == compute_checksum(raw)
