"""Dump the outbound FIX Logon (MsgType=A) for inspection or a support ticket.

By default this prints a **redacted** copy: every field, byte-for-byte, with
only tag 554 (Password) masked. That is enough for a broker to verify the
header, body order, BodyLength and CheckSum — and safe to paste into a ticket.

The unredacted message is never printed. It can only be written to a local
file with ``--raw-out PATH``, which exists for the case where a broker
explicitly demands the literal wire bytes. Treat that file as a credential:
it is gitignored, and it should be deleted once it has served its purpose.

    .venv/Scripts/python.exe scripts/dump_logon.py QUOTE
    .venv/Scripts/python.exe scripts/dump_logon.py TRADE --raw-out .logon-raw.txt
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.fix_protocol import MsgType, SessionRole, build_logon  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402

SOH = "\x01"
VISIBLE_SOH = "|"

#: Tags whose values are masked in the displayed copy.
MASKED_TAGS = frozenset({"554"})


def redact(raw: bytes) -> str:
    """Render ``raw`` for inspection with sensitive tag values masked.

    Works on the wire bytes, so what you see has the true field order,
    BodyLength and CheckSum of the message actually being sent.
    """
    text = raw.decode("ascii", "replace")
    fields = text.split(SOH)
    out: list[str] = []
    for field in fields:
        if not field:
            continue
        tag, _, value = field.partition("=")
        out.append(f"{tag}=***" if tag in MASKED_TAGS else field)
    return VISIBLE_SOH.join(out) + VISIBLE_SOH


def main() -> int:
    parser = argparse.ArgumentParser(description="Dump the outbound FIX Logon.")
    parser.add_argument("role", nargs="?", default="TRADE", choices=["QUOTE", "TRADE", "quote", "trade"])
    parser.add_argument(
        "--raw-out",
        metavar="PATH",
        default=None,
        help="ALSO write the unredacted message to this local file (treat as a credential).",
    )
    parser.add_argument("--seq", type=int, default=1, help="MsgSeqNum to use (default 1).")
    args = parser.parse_args()

    if not load_env():
        return 2

    from broker.fix_protocol import FixSessionConfig

    config = FixSessionConfig.from_env(SessionRole(args.role))
    raw = build_logon(config, args.seq)

    print(f"\n=== Logon (35=A) for the {config.role.value} session ===")
    print(f"endpoint     : {config.label}")
    print(f"SenderCompID : {config.sender_comp_id}")
    print(f"SenderSubID  : {config.sender_sub_id}   (tag 50)")
    print(f"TargetCompID : {config.target_comp_id}   (tag 56)")
    print(f"TargetSubID  : {config.target_sub_id}   (tag 57)")
    print(f"Username     : {config.username}   (tag 553)")
    print(f"Password     : {'set' if config.password else 'MISSING'} "
          f"(tag 554, {len(config.password)} chars) -- masked below")
    print(f"bytes        : {len(raw)}")

    print("\n--- REDACTED wire message (SOH shown as '|') ---")
    print(redact(raw))

    print("\n--- field-by-field ---")
    for field in raw.decode("ascii", "replace").split(SOH):
        if not field:
            continue
        tag, _, value = field.partition("=")
        shown = "***" if tag in MASKED_TAGS else value
        print(f"  {tag:>3} = {shown}")

    if args.raw_out:
        target = Path(args.raw_out)
        if target.exists():
            print(f"\nREFUSING to overwrite existing {target}; delete it first.")
            return 1
        target.write_bytes(raw)
        print(f"\n*** UNREDACTED message written to {target} ***")
        print("    That file contains the password in tag 554.")
        print("    It is gitignored. Delete it once the broker has it.")
    else:
        print("\n(Unredacted copy not written. Use --raw-out PATH if a broker "
              "explicitly requires the literal bytes.)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
