"""Close every open position on the demo account.

Two 0.01-lot EURUSD positions exist as a side effect of probing whether order execution
works at all. Leaving them would corrupt Phase 6's trade count and misstate the book, so
they are closed explicitly rather than tidied later.

Demo account only. No live money anywhere in this project.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import utcnow  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]


def main() -> int:
    from scripts.fix_probe import load_env
    if not load_env():
        return 2

    from broker.openapi_adapter import OpenApiAdapter

    adapter = OpenApiAdapter(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
        preload_symbols=UNIVERSE,
    )
    if not adapter.connect():
        print("could not connect")
        return 1

    try:
        positions = adapter.get_open_positions()
        print(f"open positions: {len(positions)}")
        for position in positions:
            print(f"  {position}")

        if not positions:
            print("nothing to close")
            return 0

        print("\nclosing ...")
        failures = 0
        for position in positions:
            ticket = getattr(position, "ticket", None)
            try:
                adapter.close_position(ticket)
                print(f"  closed {ticket}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"  FAILED to close {ticket}: {type(exc).__name__}: {exc}")

        # Re-read rather than trust the close calls (R-12.2).
        remaining = adapter.get_open_positions()
        print(f"\nafter: {len(remaining)} open position(s)")
        for position in remaining:
            print(f"  still open: {position}")
        print(f"\nclosed {len(positions) - len(remaining)} of {len(positions)}")
        print(f"{utcnow():%Y-%m-%d %H:%M:%S} UTC")
        return 1 if (failures or remaining) else 0
    finally:
        adapter.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
