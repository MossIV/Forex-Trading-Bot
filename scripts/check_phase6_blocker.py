"""Establish the Phase 6 blocker by measurement, not from memory.

Phase 6 needs order execution. Two candidate blockers, and BOTH must be tested rather than
assumed:

  1. **V23 — the token's scope.** If the access token lacks the trade permission, no order
     can be placed at all.
  2. **G-6's own terms** — >= 100 executed paper trades AND >= 3 months, which is wall-clock
     time and cannot be compressed.

This handles (1). It builds a proper ``OrderIntent`` and attempts the smallest possible demo
order, so the answer is a **server response** rather than an inference.

**A first version of this script reported "order refused — this is the blocker" while the
refusal was actually a ``TypeError`` from calling ``submit_order`` with the wrong keyword.
That is a false conclusion of exactly the kind these gates exist to prevent, so the script
now distinguishes a server rejection from a client-side error and refuses to draw any
conclusion from the latter.**
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import Direction, OrderIntent, OrderType, utcnow  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: cTrader ProtoOAAccountPermissionScope.
SCOPES = {1: "VIEW_ONLY", 2: "TRADE", 3: "VIEW_ONLY | TRADE"}

#: Raised by our own client before anything reached the wire. A refusal of this kind proves
#: nothing about permissions.
CLIENT_SIDE = (TypeError, AttributeError, ValueError, KeyError, NotImplementedError)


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
        print("could not connect to the broker")
        return 1

    try:
        print("=" * 84)
        print("PHASE 6 BLOCKER CHECK — can an order actually be placed?")
        print("=" * 84)

        state = adapter.get_account_state()
        print(f"\n  balance {state.balance}  equity {state.equity}")

        # ---- the declared scope, straight off the wire ------------------ #
        print("\n--- declared permission scope ---")
        scope_found = None
        for attribute in ("_account", "_trader"):
            blob = getattr(adapter, attribute, None)
            if isinstance(blob, dict):
                for key in ("permissionScope", "permissionScopes"):
                    if key in blob:
                        scope_found = blob[key]
                        print(f"  {attribute}.{key} = {scope_found}")
        if scope_found is None:
            try:
                accounts = adapter._client.get_accounts_by_token() \
                    if hasattr(adapter._client, "get_accounts_by_token") else []
                for account in accounts:
                    value = account.get("permissionScope")
                    print(f"  account {account.get('ctidTraderAccountId')}: "
                          f"permissionScope={value} -> "
                          f"{SCOPES.get(int(value or 0), 'unknown')}")
                    scope_found = value
            except Exception as exc:  # noqa: BLE001
                print(f"  could not query directly: {type(exc).__name__}: {exc}")
        if scope_found is None:
            print("  scope not surfaced on this path")

        # ---- attempt the smallest possible order ------------------------ #
        print("\n--- attempting a 0.01-lot demo BUY on EURUSD ---")
        intent = OrderIntent(
            client_order_id=f"blocker-check-{int(datetime.now(timezone.utc).timestamp())}",
            symbol="EURUSD",
            direction=Direction.LONG,
            size=0.01,
            order_type=OrderType.MARKET,
            strategy_id="phase6_blocker_check",
            signal_id="blocker-check",
            created_at=datetime.now(timezone.utc),
        )
        print(f"  intent: {intent.client_order_id} 0.01 EURUSD MARKET")

        outcome = "unknown"
        try:
            result = adapter.submit_order(intent)
            print(f"  ACCEPTED: {result}")
            outcome = "accepted"
        except CLIENT_SIDE as exc:
            print(f"  CLIENT-SIDE ERROR ({type(exc).__name__}): {exc}")
            print("  -> says NOTHING about the trading scope. Inconclusive.")
            outcome = "client_error"
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "error_code", None)
            print(f"  SERVER REJECTION: {type(exc).__name__}: {exc}")
            if code:
                print(f"  server error code: {code}")
            print("  -> a broker-side refusal, which DOES bear on the scope.")
            outcome = "server_rejected"

        print(f"\n{'=' * 84}")
        if outcome == "accepted":
            print("RESULT: an order went through. Phase 6 is NOT scope-blocked.")
        elif outcome == "server_rejected":
            print("RESULT: the broker refused the order. A genuine Phase 6 blocker.")
        else:
            print("RESULT: INCONCLUSIVE — our own code failed before the wire.")
            print("        Fix the call and re-run; do NOT record a blocker from this.")
        print(f"\nchecked {utcnow():%Y-%m-%d %H:%M:%S} UTC")
        return 0
    finally:
        adapter.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
