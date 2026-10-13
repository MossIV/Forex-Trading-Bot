"""Probe the demo FIX endpoint using Spotware's OWN library (ctrader-fix).

This exists to answer one question: **is our client at fault, or the account?**

If Spotware's own package produces the same rejection, the client side is
cleared and the fault is the account — which is what the broker needs to hear.
If it *succeeds* where ours fails, our implementation has a defect and this
script shows exactly which field differs.

Deliberately NOT a replacement for `broker/fix_session.py`. It is a reference
oracle: it takes no dependency in the trading path, and the Twisted reactor
cannot be run twice in one process, so each role is a separate invocation.

Never prints the password (tag 554 is masked in any message that is rendered).

    .venv/Scripts/python.exe scripts/fix_reference_probe.py TRADE
    .venv/Scripts/python.exe scripts/fix_reference_probe.py TRADE --target-comp-id cServer
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.fix_protocol import FixSessionConfig, SessionRole  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402

MASKED_TAGS = frozenset({"554"})


def redact(text: str) -> str:
    """Mask tag 554 wherever it appears."""
    parts = []
    for field in text.replace("\x01", "|").split("|"):
        if not field:
            continue
        tag, _, _value = field.partition("=")
        parts.append(f"{tag}=***" if tag in MASKED_TAGS else field)
    return "|".join(parts)


def as_text(value) -> str:
    if value is None:
        return ""
    return value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe FIX using ctrader-fix (Spotware).")
    parser.add_argument("role", nargs="?", default="TRADE", choices=["QUOTE", "TRADE", "quote", "trade"])
    parser.add_argument("--target-comp-id", default=None, help="Override TargetCompID (casing test).")
    parser.add_argument("--username", default=None, help="Override the tag 553 Username.")
    parser.add_argument("--timeout", type=float, default=15.0, help="Seconds before giving up.")
    args = parser.parse_args()

    if not load_env():
        return 2

    from twisted.internet import reactor

    from ctrader_fix import Client, LogonRequest

    role = SessionRole(args.role)
    config = FixSessionConfig.from_env(role)
    session_config = {
        "Host": config.host,
        "Port": config.port,
        "SSL": config.use_ssl,
        "Username": args.username if args.username is not None else config.username,
        # Password is read from the environment; it is never printed.
        "Password": config.password,
        "BeginString": "FIX.4.4",
        "SenderCompID": config.sender_comp_id,
        "SenderSubID": role.value,
        "TargetCompID": args.target_comp_id or config.target_comp_id,
        "TargetSubID": role.value,
        "HeartBeat": str(config.heartbeat_interval),
    }

    print("=== ctrader-fix (Spotware's own library) ===")
    print(f"  role          : {role.value}")
    print(f"  endpoint      : {config.host}:{config.port}  ssl={config.use_ssl}")
    print(f"  SenderCompID  : {session_config['SenderCompID']}")
    print(f"  SenderSubID   : {session_config['SenderSubID']}   (tag 50)")
    print(f"  TargetCompID  : {session_config['TargetCompID']}   (tag 56)")
    print(f"  TargetSubID   : {session_config['TargetSubID']}   (tag 57)")
    print(f"  Username      : {session_config['Username']}   (tag 553)")
    print(f"  Password      : {'set' if config.password else 'MISSING'} "
          f"({len(config.password)} chars) -- never printed")
    print()

    outcome: dict[str, str] = {}

    def on_message_received(client, response) -> None:  # noqa: ANN001
        msg_type = as_text(response.getFieldValue(35))
        reason = as_text(response.getFieldValue(58))
        print(f"  <- MsgType={msg_type} " + (f"reason={reason!r}" if reason else ""))
        if msg_type:
            print(f"     raw: {redact(response.getMessage())}")
        outcome["type"] = msg_type
        outcome["reason"] = reason
        reactor.callLater(0.5, reactor.stop)

    def connected(client) -> None:  # noqa: ANN001
        print("  TCP/TLS connected; sending Logon ...")
        client.send(LogonRequest(session_config))

    def disconnected(client, reason) -> None:  # noqa: ANN001
        print(f"  disconnected: {reason}")
        reactor.callLater(0.2, reactor.stop)

    client = Client(session_config["Host"], session_config["Port"], ssl=session_config["SSL"])
    client.setConnectedCallback(connected)
    client.setDisconnectedCallback(disconnected)
    client.setMessageReceivedCallback(on_message_received)
    client.startService()

    reactor.callLater(args.timeout, reactor.stop)
    reactor.run()

    print()
    if outcome.get("type") == "A":
        print("  RESULT: LOGON ACCEPTED by ctrader-fix")
        return 0
    if outcome.get("reason"):
        print(f"  RESULT: REJECTED -- {outcome['reason']}")
        print("  (Compare with our own client's result. Same reason => the account,")
        print("   not the client, is at fault.)")
        return 1
    print("  RESULT: no Logon response within the window")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
