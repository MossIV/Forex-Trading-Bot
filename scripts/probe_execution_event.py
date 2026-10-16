"""Capture the RAW execution event for a minimal demo order.

The adapter's ``submit_order`` reported a ValueError rather than a rejection, which means
the response did not match either branch it knows about. Guessing at the cause from the
adapter's own error message would be exactly the kind of inference this project keeps
getting burned by, so this prints what the broker actually sent.

Demo account, 0.01 lots, no live money anywhere in this project.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_adapter import (  # noqa: E402
    APIPayload,
    DOMAIN_TO_API_ORDER_TYPE,
    TradeSide,
    lots_to_volume,
)
from core.contracts import OrderType, utcnow  # noqa: E402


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
        preload_symbols=["EURUSD"],
    )
    if not adapter.connect():
        print("could not connect")
        return 1

    try:
        record = adapter._symbol_record("EURUSD")
        lot_size = int(record["lotSize"])
        step = int(record.get("stepVolume") or lot_size // 100)
        volume = lots_to_volume(0.01, lot_size, step)
        print("=" * 84)
        print("RAW EXECUTION EVENT — 0.01 lots EURUSD, demo")
        print("=" * 84)
        print(f"  symbolId={record['symbolId']}  lotSize={lot_size}  stepVolume={step}  "
              f"volume={volume}")

        payload = {
            "ctidTraderAccountId": adapter._client._require_account(),
            "symbolId": int(record["symbolId"]),
            "orderType": DOMAIN_TO_API_ORDER_TYPE[OrderType.MARKET],
            "tradeSide": TradeSide.BUY,
            "volume": volume,
            "timeInForce": 1,
            "clientOrderId": f"raw-probe-{int(utcnow().timestamp())}",
            "label": "phase6_probe",
        }
        print(f"\n  request: {json.dumps(payload)}")

        adapter._client._send(APIPayload.NEW_ORDER_REQ, payload)
        print("\n  awaiting execution event ...")

        for attempt in range(3):
            reply = adapter._client.await_message(APIPayload.EXECUTION_EVENT, timeout=15)
            body = reply.get("payload") or {}
            print(f"\n  --- raw reply {attempt + 1} ---")
            print("  payloadType:", reply.get("payloadType"))
            print("  keys:", sorted(body.keys()))
            print("  executionType:", body.get("executionType"))
            print("  errorCode:", body.get("errorCode"))
            print("  position:", json.dumps(body.get("position"))[:300])
            print("  order:", json.dumps(body.get("order"))[:300])
            print("  deal:", json.dumps(body.get("deal"))[:200])
            if body.get("position") or body.get("deal"):
                break

        # Reconcile: did anything actually open?
        positions = adapter.get_open_positions()
        print(f"\n  open positions after the attempt: {len(positions)}")
        for position in positions:
            print(f"    {position}")

        print(f"\nchecked {utcnow():%Y-%m-%d %H:%M:%S} UTC")
        return 0
    finally:
        adapter.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
