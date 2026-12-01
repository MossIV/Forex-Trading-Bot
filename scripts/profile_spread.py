"""Sample live bid/ask into the accumulating session profile (V29).

Replaces the single 150s spot reading, which was taken at **05:32 UTC â€” the Asian session**
and reported a p10/median/p90 band 0.1 pip wide. That reading is a *floor* on cost, not an
average, and it never touched the rollover window that R-4.4 exists to avoid.

Samples are flushed to the store every 30s, so stopping early loses at most half a minute
rather than the whole run. The profile accumulates across runs â€” the picture improves each
time this is executed, which is the only way to build a session profile without running for
a week.

Two encoding traps, both already measured:

* **Spot prices use the same fixed x100000 scale as trendbars** (D-035). USDJPY bid arrives
  as `15788000` = 157.88. `10 ** digits` would repeat the 100x error on every JPY pair.
* **Events are incremental and some are relative.** When `trendbar` is present the bid/ask
  are deltas from the previous quote, not absolute. Those are counted and skipped rather
  than read as prices.

    .venv/Scripts/python.exe scripts/profile_spread.py --seconds 900
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_client import MorePayload, OpenApiError  # noqa: E402
from costs.spread_profile import DEFAULT_PROFILE_PATH, SpreadProfile, SpreadSample  # noqa: E402
from core.contracts import utcnow  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: Spot prices arrive scaled by a FIXED 100000 for every symbol, exactly as trendbars do.
SPOT_PRICE_SCALE = 100_000

FLUSH_SECONDS = 30.0


def main() -> int:
    parser = argparse.ArgumentParser(description="Accumulate a session spread profile.")
    parser.add_argument("--seconds", type=float, default=600.0)
    parser.add_argument("--symbols", nargs="*", default=UNIVERSE)
    parser.add_argument("--store", default=DEFAULT_PROFILE_PATH)
    args = parser.parse_args()

    from core.env import load_env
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
        print("could not connect")
        return 1

    records = {s: adapter._symbol_record(s) for s in symbols}
    by_id = {int(records[s]["symbolId"]): s for s in symbols}
    pips = {s: 10.0 ** (-int(records[s]["pipPosition"])) for s in symbols}
    latest: dict[str, tuple[float, float]] = {}

    started = utcnow()
    print("=" * 88)
    print("SPREAD PROFILE â€” accumulating samples into the session store")
    print("=" * 88)
    print(f"  sampling {', '.join(symbols)}")
    print(f"  started  {started:%Y-%m-%d %H:%M:%S} UTC (hour {started.hour:02d})")
    print(f"  duration {args.seconds:g}s, flushing every {FLUSH_SECONDS:g}s")
    print(f"  store    {args.store}")

    pending: list[SpreadSample] = []
    counters = {s: 0 for s in symbols}
    skipped_delta = 0
    skipped_crossed = 0
    last_flush = time.monotonic()

    try:
        adapter._client.subscribe_spots([int(records[s]["symbolId"]) for s in symbols])

        with SpreadProfile(args.store) as store:
            before = store.total_samples()

            deadline = time.monotonic() + args.seconds
            last_event = time.monotonic()
            stalled_warned = False
            while time.monotonic() < deadline:
                # Flush on a TIME basis, not on message arrival. A first version checked
                # this only after receiving an event, so when the feed went quiet after
                # 30s nothing was written for the rest of the run â€” samples sat in memory
                # while the store looked idle.
                if pending and time.monotonic() - last_flush >= FLUSH_SECONDS:
                    store.record(pending)
                    pending = []
                    last_flush = time.monotonic()
                    print(f"  ... {sum(counters.values())} samples, {utcnow():%H:%M:%S} UTC")

                remaining = deadline - time.monotonic()
                try:
                    message = adapter._client.await_message(
                        MorePayload.SPOT_EVENT, timeout=max(0.5, min(remaining, 5.0))
                    )
                except OpenApiError:
                    # A quiet feed is normal between ticks, but a *sustained* silence is
                    # worth saying out loud rather than reporting as a successful run.
                    if not stalled_warned and time.monotonic() - last_event > 90:
                        print(f"  ... feed quiet for "
                              f"{time.monotonic() - last_event:.0f}s "
                              f"(market may be closed, or the subscription dropped)")
                        stalled_warned = True
                    continue
                last_event = time.monotonic()
                stalled_warned = False

                payload = message.get("payload") or {}
                symbol = by_id.get(payload.get("symbolId"))
                if symbol is None:
                    continue
                if payload.get("trendbar"):
                    skipped_delta += 1
                    continue

                bid, ask = payload.get("bid"), payload.get("ask")
                if bid is None and ask is None:
                    continue
                prior = latest.get(symbol, (0.0, 0.0))
                bid_price = bid / SPOT_PRICE_SCALE if bid is not None else prior[0]
                ask_price = ask / SPOT_PRICE_SCALE if ask is not None else prior[1]
                if bid_price <= 0 or ask_price <= 0 or ask_price < bid_price:
                    skipped_crossed += 1
                    continue
                latest[symbol] = (bid_price, ask_price)

                pending.append(SpreadSample.from_moment(
                    symbol,
                    datetime.fromtimestamp((payload.get("timestamp") or 0) / 1000,
                                           tz=timezone.utc) if payload.get("timestamp")
                    else utcnow(),
                    (ask_price - bid_price) / pips[symbol],
                ))
                counters[symbol] += 1

                if time.monotonic() - last_flush >= FLUSH_SECONDS:
                    store.record(pending)
                    pending = []
                    last_flush = time.monotonic()
                    print(f"  ... {sum(counters.values())} samples, "
                          f"{utcnow():%H:%M:%S} UTC")

            if pending:
                store.record(pending)

            # ---- report ------------------------------------------------ #
            first, last, covered = store.coverage()
            print(f"\n{'=' * 88}")
            print("PROFILE NOW CONTAINS")
            print("=" * 88)
            print(f"  samples total : {store.total_samples()}  (+{store.total_samples() - before} this run)")
            print(f"  skipped       : {skipped_delta} relative, {skipped_crossed} crossed/incomplete")
            print(f"  spans         : {first:%Y-%m-%d %H:%M} -> {last:%Y-%m-%d %H:%M} UTC"
                  if first else "  spans: nothing")
            print(f"  hours covered : {covered}")
            missing = store.uncovered_hours()
            print(f"  hours MISSING : {missing}"
                  + ("   <- no samples for these hours at all" if missing else ""))

            for symbol in symbols:
                overall = store.overall(symbol)
                if not overall.count:
                    continue
                print(f"\n--- {symbol} â€” {overall.count} samples, "
                      f"median {overall.median:.2f} pips, p10 {overall.p10:.2f}, "
                      f"p90 {overall.p90:.2f}, worst {overall.worst:.2f}")
                for hour in store.hourly(symbol):
                    marker = "  <-- rollover window" if hour.hour in (20, 21) else ""
                    print(hour.describe(baseline=overall.median) + marker)

            print(f"\n{'=' * 88}")
            print("BY SESSION")
            print("=" * 88)
            for symbol in symbols[:3]:
                sessions = store.session_summary(symbol)
                if not sessions:
                    continue
                print(f"  {symbol}: " + "   ".join(
                    f"{name} {p.median:.2f}" for name, p in sessions))

            Path("reports/spread_profile.json").write_text(store.to_json(), encoding="utf-8")
            print("\n  written reports/spread_profile.json")

    finally:
        adapter.disconnect()

    print(f"\n{'=' * 88}")
    print("WHAT THIS RUN CAN AND CANNOT TELL YOU")
    print("=" * 88)
    print(f"""  * It covers ONE window of one day: {started:%H:%M} UTC for {args.seconds / 60:.0f} minutes.
  * Re-run it at different times to fill in the missing hours. The store accumulates,
    so the profile sharpens rather than resetting.
  * A spread measured in a quiet hour is a FLOOR on cost, not an average. The number
    that matters for a strategy trading around the clock is the worst hour, not the best.
  * Nothing here has been fed back into the cost model yet â€” that is a deliberate step
    after seeing what the profile actually says.""")
    print(f"\nfinished {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
