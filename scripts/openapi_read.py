"""Live read-only check of the Open API through the real broker.

Read-only by design: it authenticates, reads account/balance, resolves symbol ids,
and pulls historical candles. **It places no orders.**

What it settles:
  * V25 — the demo account's balance and equity (must support the D-013 sizing basis)
  * V17 — the actual broker-specific symbol ids (never assume ``EURUSD``)
  * G-1 — historical data pulled from the real broker, not from a free feed

    .venv/Scripts/python.exe scripts/openapi_read.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_client import OpenApiClient, OpenApiError, trendbars_to_candles  # noqa: E402
from core.contracts import Timeframe  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402

#: Confirmed universe (D-016).
WANTED = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

DEMO_HOST = os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com")
DEMO_PORT = int(os.environ.get("OPENAPI_PORT", "5036"))


def find_symbol(symbols: list[dict], name: str) -> dict | None:
    """Match a symbol by exact name, then by prefix (broker names may carry a suffix)."""
    for record in symbols:
        if record.get("symbolName") == name:
            return record
    for record in symbols:
        symbol_name = record.get("symbolName") or ""
        if symbol_name.startswith(name):
            return record
    return None


def main() -> int:
    if not load_env():
        return 2

    client = OpenApiClient(
        host=DEMO_HOST,
        port=DEMO_PORT,
        client_id=os.environ.get("OPENAPI_CLIENT_ID", ""),
        client_secret=os.environ.get("OPENAPI_CLIENT_SECRET", ""),
        access_token=os.environ.get("OPENAPI_ACCESS_TOKEN", ""),
    )
    if not (client.client_id and client.client_secret and client.access_token):
        print("Missing OPENAPI_CLIENT_ID / OPENAPI_CLIENT_SECRET / OPENAPI_ACCESS_TOKEN in .env")
        return 2

    try:
        account = client.authenticate()
    except OpenApiError as exc:
        print(f"AUTH FAILED: {exc}")
        return 1

    print("=== session ===")
    print(f"  endpoint                : {client.host}:{client.port}")
    print(f"  ctidTraderAccountId     : {client.ctid_trader_account_id}")
    print(f"  isLive                  : {account.get('isLive')}")
    print(f"  traderLogin             : {account.get('traderLogin')}")
    print(f"  broker                  : {account.get('brokerTitleShort') or account.get('brokerName')}")

    # --- V25: balance / equity ------------------------------------------------ #
    print("\n=== account (V25) ===")
    try:
        trader = client.get_trader()
    except OpenApiError as exc:
        print(f"  trader info failed: {exc}")
        trader = {}
    if trader:
        balance = trader.get("balance")
        money_digits = trader.get("moneyDigits", 2)
        print(f"  balance (raw)           : {balance}")
        if isinstance(balance, int):
            print(f"  moneyDigits             : {money_digits}"
                  f"  ->  {balance / (10 ** money_digits):.2f}")
        print(f"  leverageInCents         : {trader.get('leverageInCents')}"
              f"  ->  1:{trader.get('leverageInCents', 0) / 100:g}")
        print(f"  depositAssetId          : {trader.get('depositAssetId')}")
        print(f"  swapFree                : {trader.get('swapFree')}")
        print(f"  accountType             : {trader.get('accountType')}")
        print(f"  (all fields)            : {sorted(trader)}")
        print("\n  NOTE: balance scaling is 10 ** moneyDigits, not a hardcoded /100.")
    else:
        print("  no trader record returned")

    # --- V17: symbol ids ------------------------------------------------------ #
    print("\n=== symbols (V17) ===")
    try:
        symbols = client.get_symbols()
    except OpenApiError as exc:
        print(f"  symbol list failed: {exc}")
        return 1
    print(f"  total symbols on this account: {len(symbols)}")

    resolved: list[tuple[str, dict]] = []
    print("\n  our 6-pair universe:")
    for name in WANTED:
        record = find_symbol(symbols, name)
        if record is None:
            print(f"    {name:<8} NOT FOUND")
            continue
        resolved.append((name, record))
        suffix = "" if record.get("symbolName") == name else f"  (listed as {record.get('symbolName')!r})"
        print(f"    {name:<8} symbolId={record.get('symbolId'):<6}{suffix}")

    if not resolved:
        print("\n  No universe symbols resolved — cannot pull candles.")
        client.close()
        return 1

    # digits are NOT in the symbol list; they come from the symbol-by-id record,
    # which also carries min/max volume (an API-level answer to V7).
    print("\n  symbol details (digits + volume limits):")
    details: dict[int, dict] = {}
    try:
        for record in client.get_symbols_by_id([int(r["symbolId"]) for _, r in resolved]):
            details[int(record["symbolId"])] = record
    except OpenApiError as exc:
        print(f"    symbol-by-id failed: {exc}")
    for name, record in resolved:
        detail = details.get(int(record["symbolId"]), {})
        print(f"    {name:<8} digits={detail.get('digits')}  pipPosition={detail.get('pipPosition')}  "
              f"lotSize={detail.get('lotSize')}  minVolume={detail.get('minVolume')}  "
              f"maxVolume={detail.get('maxVolume')}")

    # --- historical candles from the real broker ------------------------------ #
    name, record = resolved[0]
    symbol_id = int(record["symbolId"])
    digits = int(details.get(symbol_id, {}).get("digits") or 5)
    print(f"\n=== historical H4 candles for {name} (symbolId={symbol_id}, digits={digits}) ===")
    try:
        raw = client.get_trendbars(symbol_id, period="H4", count=200)
        candles = trendbars_to_candles(name, Timeframe.H4, digits, raw)
    except OpenApiError as exc:
        print(f"  trendbar request failed: {exc}")
        client.close()
        return 1
    print(f"  raw trendbars returned: {len(raw)}  ->  {len(candles)} candles")
    for candle in candles[-5:]:
        print(f"    {candle.timestamp.isoformat()}  "
              f"O {candle.open:.5f}  H {candle.high:.5f}  L {candle.low:.5f}  C {candle.close:.5f}")

    if candles:
        print(f"\n  span: {candles[0].timestamp.isoformat()} .. {candles[-1].timestamp.isoformat()}")

    print("\n=== G-1 ===")
    print("  Historical data pulled from the REAL broker, and symbol ids resolved.")
    print("  Note: this used the Open API account-auth path, not the free Yahoo feed.")
    client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
