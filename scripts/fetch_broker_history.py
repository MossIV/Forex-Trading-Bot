"""Fetch the broker's OWN bar history into the local cache — the "B" pillar (D-034/D-037).

Why this matters more than it sounds: a backtest that replays the broker's own bars
**cannot** have a bar-grid mismatch, because there is no resampling step in the loop. The
grid parity that D-034 has to *check* becomes structural instead of tested.

Measured depth on the demo (2026-10-04):

    H4   8,508 bars   back to 2021-04-16   (server cap; ~5.5 years)
    D1  10,630 bars   back to 1989-04-05   (~37 years)

The D1 depth is a trap as much as a gift. **Data from 1989 is not usable**: it predates
the euro's introduction in 1999, so "EURUSD" before then cannot be a real traded rate.
A configurable ``--since`` floor defaults to 2005-01-01 for D1, which is a judgement call
recorded here rather than a silent truncation.

    .venv/Scripts/python.exe scripts/fetch_broker_history.py
    .venv/Scripts/python.exe scripts/fetch_broker_history.py --since 2015-01-01
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.bar_grid import is_on_grid  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from data.integrity import check_series  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]
TIMEFRAMES = [Timeframe.H4, Timeframe.D1]

#: Ask for far more than the server will give; it caps the response itself. Requesting a
#: generous number avoids paging loops for no gain.
FETCH_COUNT = 60_000

#: D1 back to 1989 predates the euro. Nothing before this floor is a real traded rate, so
#: it is excluded by default rather than silently included as if it were history.
DEFAULT_SINCE = {"H4": "2021-01-01", "D1": "2005-01-01"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch broker bar history into the cache.")
    parser.add_argument("--symbols", nargs="*", default=UNIVERSE)
    parser.add_argument("--timeframes", nargs="*", default=[t.value for t in TIMEFRAMES])
    parser.add_argument("--since", default=None,
                        help="ISO date floor for all timeframes (overrides per-timeframe defaults)")
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    args = parser.parse_args()

    from scripts.fix_probe import load_env

    if not load_env():
        return 2

    from broker.openapi_adapter import OpenApiAdapter

    symbols = [s.upper() for s in args.symbols]
    timeframes = [Timeframe(t) for t in args.timeframes]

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

    floors: dict[Timeframe, datetime] = {}
    for timeframe in timeframes:
        iso = args.since or DEFAULT_SINCE.get(timeframe.value, "2005-01-01")
        floors[timeframe] = datetime.fromisoformat(iso).replace(tzinfo=timezone.utc)

    print("=" * 78)
    print("FETCHING BROKER BAR HISTORY")
    print(f"  source : the broker's own trendbars (no resampling -> no grid mismatch)")
    print(f"  cache  : {args.cache}")
    print("=" * 78)

    written: dict[tuple[str, str], int] = {}
    fetched: dict[tuple[str, str], list] = {}

    try:
        for symbol in symbols:
            print(f"\n--- {symbol} ---")
            for timeframe in timeframes:
                floor = floors[timeframe]
                try:
                    bars = adapter.get_ohlcv(symbol, timeframe, count=FETCH_COUNT)
                except Exception as exc:  # noqa: BLE001
                    print(f"  {timeframe.value:<3} fetch failed: {type(exc).__name__}: {exc}")
                    continue
                bars = [b for b in bars if b.timestamp >= floor]
                fetched[(symbol, timeframe.value)] = bars
                span = (f"{bars[0].timestamp:%Y-%m-%d} -> {bars[-1].timestamp:%Y-%m-%d}"
                        if bars else "-")
                off_grid = sum(1 for b in bars if not is_on_grid(b.timestamp, timeframe))
                print(f"  {timeframe.value:<3} {len(bars):>6} bars  {span}   off-grid={off_grid}")
    finally:
        adapter.disconnect()

    print(f"\n{'=' * 78}")
    print("WRITING TO CACHE")
    print("=" * 78)
    with OHLCVCache(args.cache) as cache:
        for (symbol, timeframe_value), bars in fetched.items():
            if not bars:
                continue
            count = cache.upsert(bars)
            written[(symbol, timeframe_value)] = count

        print(f"\n{'symbol':<8} {'tf':<4} {'written':>8} {'cached':>8}  {'span':<25} {'unexp':>5} {'wknd':>5}")
        total_unexpected = 0
        for symbol in symbols:
            for timeframe in timeframes:
                bars = cache.read(symbol, timeframe)
                if not bars:
                    continue
                report = check_series(bars)
                # Weekend gaps are EXPECTED on FX — the week runs Sunday ~21:00 to
                # Friday ~21:00. Only unexpected gaps indicate a data fault, and
                # counting both trains the reader to ignore the number.
                unexpected = len(report.unexpected_gaps)
                total_unexpected += unexpected
                span = f"{bars[0].timestamp:%Y-%m-%d} -> {bars[-1].timestamp:%Y-%m-%d}"
                print(f"{symbol:<8} {timeframe.value:<4} "
                      f"{written.get((symbol, timeframe.value), 0):>8} {len(bars):>8}  "
                      f"{span:<25} {unexpected:>5} {len(report.weekend_gaps):>5}")

    print(f"\n{'=' * 78}")
    print(f"done at {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    print(f"integrity: {total_unexpected} unexpected gap(s) across all series")
    print("(weekend gaps are expected on FX and are reported separately, not counted)")
    print("\nThese are the broker's own bars, so backtest/live grid parity is structural")
    print("rather than checked. Whatever the backtester replays, the live engine will see")
    print("the same boundaries.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
