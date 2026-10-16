"""Settle the request price convention, and find where validation errors actually go.

Sending `stopLoss = price x 10**digits` (109000 for a 1.09 stop) produced NO execution
event at all — just a timeout. The adapter declares `ORDER_ERROR_EVENT = 2132` and never
reads it, so a validation failure delivered there would be indistinguishable from silence.

This sends the same order twice — once with a scaled SL, once with a decimal SL — and
reports whatever comes back on either channel. Only the decimal form can be correct, since
`position.price` is a `double` and the two must agree.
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

SCALED_SL, DECIMAL_SL = 109000, 1.09000


def base_payload(adapter, record, volume, tag):
    return {
        "ctidTraderAccountId": adapter._client._require_account(),
        "symbolId": int(record["symbolId"]),
        "orderType": DOMAIN_TO_API_ORDER_TYPE[OrderType.MARKET],
        "tradeSide": TradeSide.BUY,
        "volume": volume,
        "timeInForce": 2,
        "clientOrderId": f"scale2-{tag}-{int(utcnow().timestamp())}",
        "label": f"scale2_{tag}",
    }


def collect(client, seconds=12.0):
    """Read whatever arrives on EITHER channel, for a bounded window."""
    import time
    deadline = time.monotonic() + seconds
    seen = []
    while time.monotonic() < deadline:
        for payload_type in (APIPayload.EXECUTION_EVENT, APIPayload.ORDER_ERROR_EVENT):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                reply = client.await_message(payload_type, timeout=min(remaining, 3.0))
            except Exception:  # noqa: BLE001
                continue
            seen.append((payload_type, reply.get("payload") or {}))
    return seen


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
        client = adapter._client

        print("=" * 84)
        print("REQUEST PRICE CONVENTION — scaled int vs decimal")
        print("=" * 84)

        for tag, sl in (("scaled", SCALED_SL), ("decimal", DECIMAL_SL)):
            payload = base_payload(adapter, record, volume, tag)
            payload["stopLoss"] = sl
            print(f"\n--- sending stopLoss={sl} ({tag}) ---")
            client._send(APIPayload.NEW_ORDER_REQ, payload)
            events = collect(client)
            if not events:
                print("    nothing arrived on execution OR error channel")
                continue
            for payload_type, body in events:
                kind = "EXECUTION" if payload_type == APIPayload.EXECUTION_EVENT else "ERROR"
                print(f"    [{kind} {payload_type}] executionType={body.get('executionType')} "
                      f"errorCode={body.get('errorCode')}")
                if body.get("description"):
                    print(f"        description: {body.get('description')}")
                position = body.get("position") or {}
                order = body.get("order") or {}
                if position.get("price"):
                    print(f"        position.price={position['price']}")
                if order.get("stopLoss"):
                    print(f"        order.stopLoss={order['stopLoss']}")

        print("\n--- cleaning up ---")
        for position in adapter.get_open_positions():
            adapter.close_position(position.ticket)
        print(f"  positions remaining: {len(adapter.get_open_positions())}")
        return 0
    finally:
        adapter.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
