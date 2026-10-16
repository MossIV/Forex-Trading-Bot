"""Measure the real spread from the broker's live spot feed (V29).

The cost model's spreads were **assumptions** — BlackBull's published "spreads from"
figures (which are floors, not averages) and one third-party review. This replaces them
with measurements, because at H4 a 0.3-pip error in an invented spread is comparable to
the edge being measured.

Two things learned by probing before writing this:

* **Spot prices use the same fixed ×100000 scale as trendbars** (D-035). USDJPY bid comes
  through as `15788000`, which is 157.88. Using `10 ** digits` here would repeat the exact
  100x error on every JPY pair.
* **Events are incremental.** The first event for a symbol carries `sessionClose` and
  `timestamp`; later ones omit unchanged fields entirely. So bid/ask must be carried
  forward, not read from each event as if it were complete.

    .venv/Scripts/python.exe scripts/measure_spread.py --seconds 120
"""

from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_client import MorePayload  # noqa: E402
from core.contracts import utcnow  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: Spot prices arrive scaled by a FIXED 100000 for every symbol, exactly as trendbars do.
#: Not ``10 ** digits`` — see D-035.
SPOT_PRICE_SCALE = 100_000


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure live bid/ask spreads.")
    parser.add_argument("--seconds", type=float, default=90.0,
                        help="how long to sample; spreads vary by session, so this is a "
                             "spot reading and not a session profile")
    parser.add_argument("--symbols", nargs="*", default=UNIVERSE)
    parser.add_argument("--max-events", type=int, default=100_000)
    args = parser.parse_args()

    from scripts.fix_probe import load_env

    if not load_env():
        return 2

    from broker.openapi_adapter import OpenApiAdapter

    symbols = [s.upper() for s in args.symbols]
    adapter = OpenApiAdapter(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
        preload_symbols=symbols,
    )
    if not adapter.connect():
        print("could not connect to the broker")
        return 1

    records = {s: adapter._symbol_record(s) for s in symbols}
    by_id = {int(records[s]["symbolId"]): s for s in symbols}
    pips = {s: 10.0 ** (-int(records[s]["pipPosition"])) for s in symbols}

    # Latest absolute bid/ask per symbol. Events are incremental, so these persist.
    latest: dict[str, tuple[float, float]] = {}
    spreads: dict[str, list[float]] = {s: [] for s in symbols}
    skipped_delta = 0

    try:
        adapter._client.subscribe_spots([int(records[s]["symbolId"]) for s in symbols])

        deadline = time.time() + args.seconds
        events = 0
        print(f"sampling {', '.join(symbols)} for {args.seconds:g}s ...")
        while time.time() < deadline and events < args.max_events:
            try:
                message = adapter._client.await_message(
                    MorePayload.SPOT_EVENT, timeout=max(0.5, deadline - time.time())
                )
            except Exception:  # noqa: BLE001 — timeout is the normal exit
                break

            payload = message.get("payload") or {}
            symbol = by_id.get(payload.get("symbolId"))
            if symbol is None:
                continue
            events += 1

            # When `trendbar` is present the bid/ask are relative to the previous quote,
            # not absolute. Using them as absolute would produce a plausible wrong spread,
            # so they are counted and skipped rather than guessed at.
            if payload.get("trendbar"):
                skipped_delta += 1
                continue

            bid = payload.get("bid")
            ask = payload.get("ask")
            if bid is None and ask is None:
                continue
            bid_price = (bid / SPOT_PRICE_SCALE) if bid is not None \
                else latest.get(symbol, (0.0, 0.0))[0]
            ask_price = (ask / SPOT_PRICE_SCALE) if ask is not None \
                else latest.get(symbol, (0.0, 0.0))[1]
            if bid_price <= 0 or ask_price <= 0 or ask_price < bid_price:
                continue                       # incomplete or crossed; not a spread
            latest[symbol] = (bid_price, ask_price)
            spreads[symbol].append((ask_price - bid_price) / pips[symbol])
    finally:
        adapter.disconnect()

    print(f"\n{'=' * 78}")
    print(f"MEASURED SPREADS — {args.seconds:g}s sample, {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    print("=" * 78)
    print(f"  events read: {events}   skipped as delta-encoded: {skipped_delta}")
    print(f"\n{'pair':<8} {'quotes':>7} {'median':>8} {'p10':>8} {'p90':>8} {'min':>8} {'max':>8}")
    measured: dict[str, float] = {}
    for symbol in symbols:
        values = spreads[symbol]
        if not values:
            print(f"{symbol:<8} {'0':>7}   (no usable quotes)")
            continue
        median = statistics.median(values)
        measured[symbol] = median
        print(f"{symbol:<8} {len(values):>7} {median:>8.2f} "
              f"{percentile(values, 0.10):>8.2f} {percentile(values, 0.90):>8.2f} "
              f"{min(values):>8.2f} {max(values):>8.2f}")

    print("\n  (all figures in pips, using each symbol's own pipPosition)")

    if measured:
        print("\n" + "=" * 78)
        print("FOR THE COST MODEL")
        print("=" * 78)
        print("  _TYPICAL_SPREADS = {")
        for symbol in symbols:
            if symbol in measured:
                print(f'      "{symbol}": {measured[symbol]:.2f},')
        print("  }")

    print("""
READ THIS BEFORE TRUSTING THE NUMBERS

1. This is a SPOT READING, not a session profile. Spreads widen at rollover, around
   news releases and at the weekly open — R-4.4 exists precisely because of that. A
   single sample at one time of day cannot characterise a session, so the measured
   medians here replace the invented ones as a BETTER guess, not as truth.

2. It measures the DEMO account, which is a spread-only configuration. Raw-spread
   accounts (ECN Prime) cannot be measured from this demo at all — their cost sits in
   the commission instead, so their spreads remain assumed.

3. Any figure above is only valid for the session it was taken in. Sampling across a
   full week needs a scheduled job, not a one-shot run.
""")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
