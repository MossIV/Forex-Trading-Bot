"""Verify the fixed order state machine against the live demo.

Unit tests prove the machine handles the event sequences we know about. Only the broker can
show us sequences we did not anticipate — which is exactly how the original bug was found.

Places one 0.01-lot market order, reports the full result, then closes the position and
verifies the book is empty. Demo account; no live money anywhere in this project.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import Direction, OrderIntent, OrderType, OrderStatus, utcnow  # noqa: E402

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
        before = adapter.get_open_positions()
        print("=" * 84)
        print("LIVE VERIFICATION — fixed submit_order state machine")
        print("=" * 84)
        print(f"  positions before: {len(before)}")

        intent = OrderIntent(
            client_order_id=f"verify-{int(datetime.now(timezone.utc).timestamp())}",
            symbol="EURUSD",
            direction=Direction.LONG,
            size=0.01,
            order_type=OrderType.MARKET,
            strategy_id="state_machine_verify",
            signal_id="verify",
            created_at=datetime.now(timezone.utc),
        )
        print(f"\n  submitting {intent.client_order_id} — 0.01 EURUSD MARKET")
        result = adapter.submit_order(intent)

        print(f"\n--- OrderResult ---")
        print(f"  client_order_id : {result.client_order_id}")
        print(f"  status          : {result.status.value}")
        print(f"  is_terminal     : {result.status.is_terminal}")
        print(f"  success         : {result.success}")
        print(f"  ticket          : {result.ticket}")
        print(f"  fill_price      : {result.fill_price}")
        print(f"  filled_size     : {result.filled_size}")
        print(f"  requested_size  : {result.requested_size}")
        print(f"  events_seen     : {result.events_seen}")
        print(f"  needs_reconcile : {result.status.needs_reconciliation}")
        print(f"  error_msg       : {result.error_msg}")

        # The decisive check: does broker state agree with what we concluded?
        after = adapter.get_open_positions()
        print(f"\n  positions after: {len(after)}")
        for position in after:
            print(f"    ticket={position.ticket} {position.symbol} {position.direction.value} "
                  f"size={position.size} open_price={position.open_price}")

        print(f"\n{'=' * 84}")
        verdict = "INCONCLUSIVE"
        if result.status is OrderStatus.FILLED:
            matching = [p for p in after if p.ticket == result.ticket]
            if matching:
                verdict = "PASS — reported FILLED and the position exists with that ticket"
            else:
                verdict = ("MISMATCH — reported FILLED but no position carries ticket "
                           f"{result.ticket}")
        elif result.status.needs_reconciliation:
            verdict = (f"RECONCILE — status {result.status.value}; broker state must decide")
        else:
            verdict = f"REJECTED/OTHER — {result.status.value}"
        print(f"  {verdict}")

        # ---- cleanup: leave the book as we found it --------------------- #
        if len(after) > len(before):
            print(f"\n  closing {len(after)} position(s) to restore the book ...")
            for position in after:
                try:
                    adapter.close_position(position.ticket)
                except Exception as exc:  # noqa: BLE001
                    print(f"    failed to close {position.ticket}: {exc}")
            remaining = adapter.get_open_positions()
            print(f"  positions after cleanup: {len(remaining)} "
                  f"({'clean' if not remaining else 'NOT CLEAN'})")

        print(f"\nverified {utcnow():%Y-%m-%d %H:%M:%S} UTC")
        return 0
    finally:
        adapter.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
