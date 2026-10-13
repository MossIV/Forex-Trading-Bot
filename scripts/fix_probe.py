"""Probe the BlackBull demo FIX endpoints: logon, heartbeat, logout.

A diagnostic, not part of the trading path. It exists to answer, against the
real engine, the questions unit tests cannot:

  * do the issued credentials actually log on?
  * V12 — does the engine accept ``TargetCompID`` as ``cServer`` or ``CSERVER``?
  * V14 — does the SSL port work with default TLS verification?
  * what does the server send back to a bare logon?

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


def probe(role: SessionRole) -> bool:
    print(f"\n=== {role.value} session ===")
    try:
        config = FixSessionConfig.from_env(role)
    except KeyError as exc:
        print(f"  SKIPPED: {exc}")
        return False

    print(f"  endpoint      : {config.label}")
    print(f"  use_ssl       : {config.use_ssl}")
    print(f"  SenderCompID  : {config.sender_comp_id}")
    print(f"  TargetCompID  : {config.target_comp_id}")
    print(f"  password set  : {bool(config.password)} (length {len(config.password)})")

    session = FixSession(config, logon_timeout=12.0)
    started = time.monotonic()
    try:
        session.connect()
    except FixSessionError as exc:
        print(f"  LOGON FAILED after {time.monotonic() - started:.1f}s:")
        print(f"    {exc}")
        return False
    except Exception as exc:  # noqa: BLE001 - a probe should report anything
        print(f"  LOGON ERROR ({type(exc).__name__}) after {time.monotonic() - started:.1f}s: {exc}")
        return False

    print(f"  LOGON OK in {time.monotonic() - started:.1f}s")
    print(f"  server HeartBtInt : {session.stats.server_heartbeat_seconds}")

    session.send_heartbeat()
    print("  sent Heartbeat; listening 6s for anything the server volunteers ...")
    deadline = time.monotonic() + 6.0
    seen = 0
    while time.monotonic() < deadline:
        message = session.next_message(1.0)
        if message is not None:
            seen += 1
            print(f"    <- {describe(message)}")
    print(f"  received {seen} message(s) in the listen window")

    session.logout("probe complete")
    print("  LOGOUT sent, socket closed")
    return True


def main() -> int:
    if not load_env():
        return 2
    results = {role: probe(role) for role in (SessionRole.QUOTE, SessionRole.TRADE)}

    print("\n=== summary ===")
    for role, ok in results.items():
        print(f"  {role.value:<6} {'LOGGED ON' if ok else 'FAILED'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
