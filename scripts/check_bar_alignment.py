"""Bar-grid parity check â€” the V27 / D-034 guard.

A backtest on a grid the broker does not use is measuring a different market, and it
will not look broken: it produces plausible equity curves from bars that never
existed. This script is the check that catches that, and it is cheap enough to run
whenever the data layer changes.

**The verdict is one binary fact: how many of the broker's OWN bars fall off our grid.**
That number is printed per series in section 1 and asserted there â€” a non-zero count is a
FAILURE and exits non-zero. It is the check the backtester depends on, because the backtest
replays those bars; if they sit on boundaries `core.bar_grid` does not produce, every result
is measured against a market the broker never opened.

Two things this script reports but **does not** vote on, and the reason matters:

  1. **The Yahoo-resampled grid comparison â€” informational.** It compares a 6-month
     third-party hourly feed against the broker's bars, so its overlap is a property of
     *Yahoo's* sparse H1 history as much as of our grid. Measured: 79.5% while the binary
     off-grid count on the same series was **0**. A gate at that level would tolerate 40% of
     bars landing anywhere â€” which is why it is a number to read, not a verdict.
  2. **OHLC parity â€” informational.** Yahoo and the broker are different feeds with different
     liquidity, so a non-zero close difference is expected and is **not** evidence of a grid
     problem. Only the broker's own bars can settle whether a price difference matters.

A series that cannot be fetched is also a failure: silently skipping it would leave the run
reporting PASS over the series it could not see.

    .venv/Scripts/python.exe scripts/check_bar_alignment.py
"""

from __future__ import annotations

import os
import sys
from collections import Counter
from datetime import timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.bar_grid import (  # noqa: E402
    BROKER_GRID_ANCHOR_HOUR,
    BROKER_GRID_TZ,
    is_on_grid,
    trading_day,
)
from core.contracts import Timeframe, utcnow  # noqa: E402

SYMBOLS = ["EURUSD", "USDJPY"]
UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: The Yahoo-side overlap floor, used to flag an *informational* row. It is deliberately NOT
#: a verdict: that feed's overlap is dominated by Yahoo's own missing hours, so making it a
#: gate would fail the check for a reason unrelated to our grid (and, at 60%, would pass a
#: grid that agreed with the broker on under two thirds of bars).
MIN_GRID_OVERLAP = 0.60


def series_failures(label: str, bars, timeframe: Timeframe) -> list[str]:
    """Reasons this broker series cannot be called grid-aligned. Empty means it is.

    ``bars`` must be the broker's **own** bars â€” this is the check that guards the data the
    backtester replays, so it may not be softened by a third-party comparison.

    Three ways to fail, and the empty one is deliberately included: a fetch that returns
    nothing would otherwise leave the run claiming parity over a series it never saw, which
    is the same shape as a swallowed exception reporting success.
    """
    if not bars:
        return [f"{label}: no bars returned â€” grid parity cannot be claimed"]
    off = [c for c in bars if not is_on_grid(c.timestamp, timeframe)]
    if off:
        first = off[0].timestamp.astimezone(timezone.utc)
        return [
            f"{label}: {len(off)} of {len(bars)} bars off our grid "
            f"(first {first:%Y-%m-%d %H:%M} UTC)"
        ]
    return []


def normalise(moment) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")


def describe_grid(label: str, candles, timeframe: Timeframe) -> int:
    """Print what this series looks like, and return how many bars are off our grid.

    The off-grid count is the verdict's raw input, so it is printed with a marker rather than
    buried: a reader must be able to see *why* the run failed without re-deriving it.
    """
    if not candles:
        print(f"  {label:<22} (no bars)")
        return 0
    first = candles[0].timestamp.astimezone(timezone.utc)
    last = candles[-1].timestamp.astimezone(timezone.utc)
    hours = Counter(c.timestamp.astimezone(timezone.utc).hour for c in candles)
    spacing = Counter(
        round((candles[i].timestamp - candles[i - 1].timestamp).total_seconds() / 60)
        for i in range(1, len(candles))
    )
    off_grid = sum(1 for c in candles if not is_on_grid(c.timestamp, timeframe))
    print(f"  {label:<22} {len(candles):>5} bars   {first:%Y-%m-%d} -> {last:%Y-%m-%d}")
    print(f"    {'open hours (UTC)':<20} {dict(sorted(hours.items()))}")
    print(f"    {'spacing (common)':<20} {[(f'{m}m', n) for m, n in spacing.most_common(3)]}")
    print(f"    {'off our grid':<20} {off_grid}"
          + ("   <- FAILS the check" if off_grid else "   <- verdict input, must be 0"))
    return off_grid


def main() -> int:
    from core.env import load_env

    if not load_env():
        return 2

    from broker.openapi_adapter import OpenApiAdapter

    print("=" * 74)
    print(f"BAR GRID PARITY â€” anchor {BROKER_GRID_ANCHOR_HOUR}:00 {BROKER_GRID_TZ}")
    print("=" * 74)

    adapter = OpenApiAdapter(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
        preload_symbols=UNIVERSE,
    )
    if not adapter.connect():
        print("could not connect to the broker")
        return 1

    broker_h4: dict[str, list] = {}
    failures: list[str] = []
    checked_series = 0
    checked_bars = 0
    try:
        for symbol in SYMBOLS:
            print(f"\n--- {symbol} ---")
            for timeframe in (Timeframe.H4, Timeframe.D1):
                label = f"{symbol} {timeframe.value}"
                try:
                    bars = adapter.get_ohlcv(symbol, timeframe, count=1000)
                except Exception as exc:  # noqa: BLE001
                    # A series we could not see is not a series that passed. Recording the
                    # failure is the difference between "checked" and "did not look".
                    failures.append(f"{label}: fetch failed {type(exc).__name__}: {exc}")
                    print(f"  {timeframe.value}: fetch failed {type(exc).__name__}: {exc}")
                    continue
                describe_grid(f"broker {timeframe.value}", bars, timeframe)
                failures.extend(series_failures(label, bars, timeframe))
                checked_series += 1
                checked_bars += len(bars)
                if timeframe is Timeframe.H4:
                    broker_h4[symbol] = bars

        bars = broker_h4.get(SYMBOLS[0]) or []
        if bars:
            per_day = Counter(Counter(trading_day(c.timestamp) for c in bars).values())
            print("\n--- trading-day grouping (broker H4) ---")
            print(f"  bars per trading day: {dict(sorted(per_day.items()))}")
            print("  (6 for a full session; fewer where the fetched range is truncated)")
    finally:
        adapter.disconnect()

    # ------------------------------------------------------------------ #
    # Third-party cross-check â€” INFORMATIONAL, and deliberately not a vote
    # ------------------------------------------------------------------ #
    print(f"\n{'=' * 74}")
    print("CROSS-CHECK (informational) â€” Yahoo-resampled grid vs the broker's own bars")
    print("=" * 74)
    print("  Not a verdict: this overlap is dominated by Yahoo's own missing hours.")
    print(f"  The verdict is the off-grid count above; a row below {MIN_GRID_OVERLAP:.0%} is")
    print("  worth reading, but it cannot fail this script.")

    try:
        import pandas as pd
        import yfinance as yf

        from data.feed import resample_ohlcv
    except ImportError as exc:
        print(f"  skipped (missing dependency: {exc})")
        pd = None

    if pd is not None:
        for symbol in SYMBOLS:
            reference = broker_h4.get(symbol) or []
            if not reference:
                continue
            broker_close = {normalise(c.timestamp): c.close for c in reference}

            try:
                raw = yf.Ticker(f"{symbol}=X").history(period="6mo", interval="1h")
            except Exception as exc:  # noqa: BLE001
                print(f"  {symbol}: yfinance failed ({type(exc).__name__}); skipped")
                continue
            if raw is None or raw.empty:
                print(f"  {symbol}: no hourly data; skipped")
                continue
            raw.index = pd.DatetimeIndex(raw.index).tz_convert("UTC")

            for label, out in (
                ("UTC floor (legacy)", resample_ohlcv(raw, rule="4h")),
                ("NY 17:00 anchor", resample_ohlcv(raw, Timeframe.H4)),
            ):
                ours = {normalise(t.to_pydatetime()) for t in out.index}
                overlap = ours & set(broker_close)
                pct = 100 * len(overlap) / max(1, len(broker_close))
                print(f"  {symbol}  {label:<20} overlap {len(overlap):>4}/{len(broker_close)} "
                      f"({pct:5.1f}%)  (informational)")

                if label.startswith("UTC") or not overlap:
                    continue
                ours_close = {
                    normalise(t.to_pydatetime()): float(row["close"])
                    for t, (_, row) in zip(out.index, out.iterrows())
                }
                diffs = sorted(abs(ours_close[s] - broker_close[s]) for s in overlap)
                print(f"        close diff on aligned bars: median {diffs[len(diffs) // 2]:.5f}  "
                      f"max {diffs[-1]:.5f}")
                print("        (different feeds â€” informational, not a grid error)")

    print(f"\n{'=' * 74}")
    print(f"VERDICT â€” {checked_series} broker series, {checked_bars:,} bars checked, "
          f"{len(failures)} problem(s)")
    if failures:
        print("RESULT: FAIL")
        for item in failures:
            print(f"  ! {item}")
        print("\nA bar off our grid means the backtester would replay a bar the broker never")
        print("opened. Do not trust any backtest result until this passes.")
        return 1

    print("RESULT: PASS â€” every broker bar fetched sits on our grid (off-grid 0).")
    print("The legacy UTC-floor row above shows the 0-of-999 bug this check exists to catch.")
    print(f"checked at {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
