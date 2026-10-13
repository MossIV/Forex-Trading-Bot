"""Probe the BlackBull demo FIX endpoints: logon, heartbeat, logout.

A diagnostic, not part of the trading path. It exists to answer, against the
real engine, the questions unit tests cannot:

  * do the issued credentials actually log on?
  * V12 — does the engine accept ``TargetCompID`` as ``cServer`` or ``CSERVER``?
  * V14 — does the SSL port work with default TLS verification?
  * what does the server send back to a bare logon?

**Connection order is prescribed by the broker:** establish the **TRADE** session
(port 5212) FIRST, and only once it is active open the **QUOTE** session (port
5211). Both are then held open together. This script follows that order and
tears the sessions down in reverse. (It previously did the opposite — QUOTE
first, one session at a time — which was a deviation from the requirement.)

**It never prints the password.** ``FixSession.describe`` redacts tag 554, and
the raw Logon bytes are never written anywhere. Run from the repo root:

    .venv/Scripts/python.exe scripts/fix_probe.py
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.fix_protocol import FixSessionConfig, SessionRole  # noqa: E402
from broker.fix_session import FixSession, FixSessionError, describe  # noqa: E402


def load_env(path: Path = Path(".env")) -> bool:
    """Populate os.environ from .env. Values are never echoed.

    ``.env`` is **authoritative**: it overwrites an ambient variable of the same
    name. The earlier version used ``setdefault``, which meant a stale exported
    variable silently won — masking a corrected password and producing a
    confusing failure. Overridden keys are named (never their values).
    """
    if not path.exists():
        print(f"ERROR: {path} not found. Copy .env.example to .env and fill it in.")
        return False

    loaded = 0
    overridden: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key or not value:
            continue
        if key in os.environ and os.environ[key] != value:
            overridden.append(key)
        os.environ[key] = value
        loaded += 1

    print(f"Loaded {loaded} setting(s) from {path} (values not shown).")
    if overridden:
        print(f"  NOTE: .env overrode ambient environment for: {', '.join(overridden)}")
    return True


#: Broker-prescribed order. TRADE must come up first; QUOTE follows.
CONNECT_ORDER: tuple[SessionRole, ...] = (SessionRole.TRADE, SessionRole.QUOTE)

#: Reverse of CONNECT_ORDER, for a clean shutdown.
CONNECT_ORDER_REVERSED: tuple[SessionRole, ...] = tuple(reversed(CONNECT_ORDER))

LISTEN_SECONDS = 6.0
LOGON_TIMEOUT = 12.0


def open_session(role: SessionRole) -> FixSession | None:
    """Connect one session and leave it OPEN. Returns the session, or None on failure."""
    print(f"\n=== {role.value} session -- connecting ===")
    try:
        config = FixSessionConfig.from_env(role)
    except KeyError as exc:
        print(f"  SKIPPED: {exc}")
        return None

    print(f"  endpoint      : {config.label}")
    print(f"  use_ssl       : {config.use_ssl}")
    print(f"  SenderCompID  : {config.sender_comp_id}")
    print(f"  TargetCompID  : {config.target_comp_id}")
    print(f"  username      : {config.username}   (tag 553)")
    print(f"  password set  : {bool(config.password)} (length {len(config.password)})")

    session = FixSession(config, logon_timeout=LOGON_TIMEOUT)
    started = time.monotonic()
    try:
        session.connect()
    except FixSessionError as exc:
        print(f"  LOGON FAILED after {time.monotonic() - started:.1f}s:")
        print(f"    {exc}")
        return None
    except Exception as exc:  # noqa: BLE001 - a probe should report anything
        print(f"  LOGON ERROR ({type(exc).__name__}) after {time.monotonic() - started:.1f}s: {exc}")
        return None

    print(f"  LOGON OK in {time.monotonic() - started:.1f}s  <-- session ACTIVE")
    print(f"  server HeartBtInt : {session.stats.server_heartbeat_seconds}")
    return session


def listen(session: FixSession, seconds: float = LISTEN_SECONDS) -> int:
    """Read for a while, reporting whatever the server volunteers."""
    session.send_heartbeat()
    print(f"  sent Heartbeat; listening {seconds:.0f}s ...")
    deadline = time.monotonic() + seconds
    seen = 0
    while time.monotonic() < deadline:
        message = session.next_message(1.0)
        if message is not None:
            seen += 1
            print(f"    <- {describe(message)}")
    print(f"  received {seen} message(s)")
    return seen


def main() -> int:
    if not load_env():
        return 2

    print(
        "Connection order: "
        + " -> ".join(role.value for role in CONNECT_ORDER)
        + " (broker-prescribed; TRADE must be active before QUOTE)"
    )

    sessions: dict[SessionRole, FixSession | None] = {}

    # Step 1: TRADE first, and it STAYS OPEN.
    sessions[SessionRole.TRADE] = open_session(SessionRole.TRADE)

    # Step 2: only if TRADE is active, bring up QUOTE -- while TRADE is still up.
    if sessions[SessionRole.TRADE] is not None:
        print("\n  TRADE is active; proceeding to QUOTE while holding TRADE open.")
        sessions[SessionRole.QUOTE] = open_session(SessionRole.QUOTE)
        if sessions[SessionRole.QUOTE] is not None:
            print("\n=== listening on the QUOTE session ===")
            listen(sessions[SessionRole.QUOTE])
    else:
        print("\n  TRADE did not come up. Attempting QUOTE anyway, to compare the error:")
        sessions[SessionRole.QUOTE] = open_session(SessionRole.QUOTE)

    # Step 3: tear down in reverse order.
    print("\n=== teardown (reverse order) ===")
    for role in CONNECT_ORDER_REVERSED:
        session = sessions.get(role)
        if session is not None:
            session.logout("probe complete")
            print(f"  {role.value}: LOGOUT sent, socket closed")

    print("\n=== summary ===")
    ok = True
    for role in CONNECT_ORDER:
        session = sessions.get(role)
        active = session is not None and session.is_logged_on
        print(f"  {role.value:<6} {'LOGGED ON' if active else 'FAILED'}")
        ok = ok and active
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
