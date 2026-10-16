"""Dump the RAW filled event, to find where the position price actually lives.

Both the order state machine and the reconciliation reader report `open_price = 1e-05`
for EURUSD. Two independent readers agreeing on a wrong value is the signature of a wrong
assumption about the FIXED field they share, not of two separate bugs — so the raw event
is the only place the answer can come from.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_adapter import APIPayload, DOMAIN_TO_API_ORDER_TYPE, TradeSide, lots_to_volume  # noqa: E402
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

        payload = {
            "ctidTraderAccountId": adapter._client._require_account(),
            "symbolId": int(record["symbolId"]),
            "orderType": DOMAIN_TO_API_ORDER_TYPE[OrderType.MARKET],
            "tradeSide": TradeSide.BUY,
            "volume": volume,
            "timeInForce": 2,
            "clientOrderId": f"price-probe-{int(utcnow().timestamp())}",
            "label": "price_probe",
        }
        print("=" * 84)
        print("RAW FILLED EVENT — where is the price?")
        print("=" * 84)
        print(f"  digits={record['digits']} pipPosition={record['pipPosition']}")

        adapter._client._send(APIPayload.NEW_ORDER_REQ, payload)
        for attempt in range(4):
            reply = adapter._client.await_message(APIPayload.EXECUTION_EVENT, timeout=15)
            body = reply.get("payload") or {}
            et = body.get("executionType")
            print(f"\n--- event {attempt + 1}: executionType={et} ---")
            print(json.dumps(body, indent=2)[:1800])
            if et == 3:            # ORDER_FILLED
                break

        # And what does the REST endpoint say about the same position?
        print("\n--- reconciliation view of the position ---")
        for position in adapter.get_open_positions():
            print(f"  ticket={position.ticket} open_price={position.open_price} "
                  f"size={position.size}")
            raw = adapter._raw_position(position.ticket) if hasattr(adapter, "_raw_position") else None
            if raw:
                print(f"  raw: {json.dumps(raw)[:400]}")

        print("\ncleaning up ...")
        for position in adapter.get_open_positions():
            adapter.close_position(position.ticket)
        print(f"  positions remaining: {len(adapter.get_open_positions())}")
        return 0
    finally:
        adapter.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
