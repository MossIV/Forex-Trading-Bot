"""Settle the REQUEST price convention empirically.

Response prices are `double` (docs) and arrive decimal (`1.12254`, measured). But our
REQUEST sends `stopLoss = price x 10**digits` — 109000 for a 1.09 stop. If the request
field is also `double`, that is a stop at 109,000 and every SL/TP we send is nonsense.

Weak evidence (the broker accepted it) is not evidence. This places one order with a known
SL/TP and reads the values back off the position, which is a `double` and therefore
unambiguous.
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
    price_to_int,
)
from core.contracts import OrderType, utcnow  # noqa: E402

SL, TP = 1.09000, 1.15000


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
        digits = int(record["digits"])
        lot_size = int(record["lotSize"])
        step = int(record.get("stepVolume") or lot_size // 100)
        volume = lots_to_volume(0.01, lot_size, step)

        sent_sl = price_to_int(SL, digits)
        sent_tp = price_to_int(TP, digits)

        payload = {
            "ctidTraderAccountId": adapter._client._require_account(),
            "symbolId": int(record["symbolId"]),
            "orderType": DOMAIN_TO_API_ORDER_TYPE[OrderType.MARKET],
            "tradeSide": TradeSide.BUY,
            "volume": volume,
            "timeInForce": 2,
            "clientOrderId": f"scale-probe-{int(utcnow().timestamp())}",
            "label": "scale_probe",
            "stopLoss": sent_sl,
            "takeProfit": sent_tp,
        }

        print("=" * 84)
        print("REQUEST PRICE SCALING — what does the broker think we asked for?")
        print("=" * 84)
        print(f"  digits = {digits}")
        print(f"  intended SL/TP        : {SL} / {TP}")
        print(f"  sent as (x10^digits)  : stopLoss={sent_sl}  takeProfit={sent_tp}")

        adapter._client._send(APIPayload.NEW_ORDER_REQ, payload)

        position_id = None
        for _ in range(4):
            reply = adapter._client.await_message(APIPayload.EXECUTION_EVENT, timeout=15)
            body = reply.get("payload") or {}
            if body.get("executionType") == 3:
                position_id = (body.get("position") or {}).get("positionId")
                break

        print(f"\n  filled. positionId={position_id}")
        print("\n  reading the position back (position.stopLoss is a `double`) ...")

        adapter._client._send(APIPayload.RECONCILE_REQ, {
            "ctidTraderAccountId": adapter._client._require_account(),
        })
        reply = adapter._client.await_message(APIPayload.RECONCILE_RES)
        raw_positions = (reply.get("payload") or {}).get("position") or []
        for raw in raw_positions:
            if raw.get("positionId") == position_id:
                print(f"\n  raw position:")
                print(f"    price      = {raw.get('price')}")
                print(f"    stopLoss   = {raw.get('stopLoss')}")
                print(f"    takeProfit = {raw.get('takeProfit')}")

                print(f"\n  VERDICT")
                if raw.get("stopLoss") == SL:
                    print(f"    the request field IS scaled by 10^digits — {sent_sl} -> {SL} OK")
                elif raw.get("stopLoss") == sent_sl:
                    print(f"    the request field is NOT scaled — we sent a stop at "
                          f"{sent_sl}, not {SL}. Every SL/TP we send is wrong.")
                else:
                    print(f"    neither: got {raw.get('stopLoss')} for sent {sent_sl}, "
                          f"intended {SL} — inconclusive, investigate")

        print("\n  cleaning up ...")
        for position in adapter.get_open_positions():
            adapter.close_position(position.ticket)
        print(f"  positions remaining: {len(adapter.get_open_positions())}")
        return 0
    finally:
        adapter.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
