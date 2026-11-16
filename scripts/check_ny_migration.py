"""Verify the New York migration against a copy of the real 90k-sample store."""

import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from costs.spread_profile import SpreadProfile  # noqa: E402

COPY = Path.home() / "AppData/Local/Temp/nas_copy.sqlite"

with SpreadProfile(COPY) as store:
    print(f"  rows backfilled  : {store.migrated}")
    first, last, hours = store.coverage()
    print(f"  samples          : {store.total_samples()}")
    print(f"  span             : {first:%Y-%m-%d %H:%M} -> {last:%Y-%m-%d %H:%M} UTC")
    print(f"  NY hours covered : {len(hours)}/24")
    print(f"  uncovered        : {store.uncovered_hours() or 'none'}")

    print()
    print("  THE CHECK THAT MATTERS: is the rollover now ONE bucket instead of two?")
    print("  (Before the fix it was h21 in EDT and h22 in EST, each blended with a calm hour.)")
    print()
    print(f"  {'pair':<8} {'NY hour 17 med/p90':>22} {'n':>7}")
    for symbol in ("EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"):
        buckets = {p.hour: p for p in store.hourly(symbol)}
        rollover = buckets.get(17)
        if rollover:
            print(f"  {symbol:<8} {rollover.median:>10.2f} / {rollover.p90:<9.2f} "
                  f"{rollover.count:>7}")
        else:
            print(f"  {symbol:<8} {'-- no bucket at NY 17':>22}")

    print()
    print("  and the calm hours either side, for contrast:")
    for symbol in ("EURUSD", "GBPUSD"):
        buckets = {p.hour: p for p in store.hourly(symbol)}
        for hour in (15, 16, 17, 18, 19, 20):
            p = buckets.get(hour)
            if p:
                print(f"    {symbol} NY {hour:02d}:00  median {p.median:>5.2f}  "
                      f"p90 {p.p90:>6.2f}  n={p.count}")
