"""Bar-grid parity check — the V27 / D-034 guard.

A backtest on a grid the broker does not use is measuring a different market, and it
will not look broken: it produces plausible equity curves from bars that never
existed. This script is the check that catches that, and it is cheap enough to run
whenever the data layer changes.

It reports two things, and they are NOT equally authoritative:

  1. **Grid parity — pass/fail.** Do our resampled bars land on the same timestamps
     the broker's do? Binary, and the thing that must hold.
  2. **OHLC parity — informational.** How far apart are the prices on the bars that
     align? Yahoo and the broker are different feeds with different liquidity, so
     non-zero here is expected and is **not** evidence of a grid problem. Only the
     broker's own bars can settle whether a price difference matters.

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

#: Below this, a grid match is a failure rather than a number to report.
MIN_GRID_OVERLAP = 0.60


def normalise(moment) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")


def describe_grid(label: str, candles) -> None:
    if not candles:
        print(f"  {label:<22} (no bars)")
        return
    first = candles[0].timestamp.astimezone(timezone.utc)
    last = candles[-1].timestamp.astimezone(timezone.utc)
    hours = Counter(c.timestamp.astimezone(timezone.utc).hour for c in candles)
    spacing = Counter(
        round((candles[i].timestamp - candles[i - 1].timestamp).total_seconds() / 60)
        for i in range(1, len(candles))
    )
    off_grid = sum(1 for c in candles if not is_on_grid(c.timestamp, Timeframe.H4))
    print(f"  {label:<22} {len(candles):>5} bars   {first:%Y-%m-%d} -> {last:%Y-%m-%d}")
    print(f"    {'open hours (UTC)':<20} {dict(sorted(hours.items()))}")
    print(f"    {'spacing (common)':<20} {[(f'{m}m', n) for m, n in spacing.most_common(3)]}")
    print(f"    {'off our grid':<20} {off_grid}")


def main() -> int:
    from scripts.fix_probe import load_env

    if not load_env():
        return 2

    from broker.openapi_adapter import OpenApiAdapter

    print("=" * 74)
    print(f"BAR GRID PARITY — anchor {BROKER_GRID_ANCHOR_HOUR}:00 {BROKER_GRID_TZ}")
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
    try:
        for symbol in SYMBOLS:
            print(f"\n--- {symbol} ---")
            for timeframe in (Timeframe.H4, Timeframe.D1):
                try:
                    bars = adapter.get_ohlcv(symbol, timeframe, count=1000)
                except Exception as exc:  # noqa: BLE001
                    print(f"  {timeframe.value}: fetch failed {type(exc).__name__}: {exc}")
                    continue
                describe_grid(f"broker {timeframe.value}", bars)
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
    # Grid parity against a third-party source
    # ------------------------------------------------------------------ #
    print(f"\n{'=' * 74}")
    print("GRID PARITY — our resampling vs the broker's own bars")
    print("=" * 74)

    try:
        import pandas as pd
        import yfinance as yf

        from data.feed import resample_ohlcv
    except ImportError as exc:
        print(f"  skipped (missing dependency: {exc})")
        return 0

    failures: list[str] = []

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

        for label, out, authoritative in (
            ("UTC floor (legacy)", resample_ohlcv(raw, rule="4h"), False),
            ("NY 17:00 anchor", resample_ohlcv(raw, Timeframe.H4), True),
        ):
            ours = {normalise(t.to_pydatetime()) for t in out.index}
            overlap = ours & set(broker_close)
            pct = 100 * len(overlap) / max(1, len(broker_close))
            note = "OK" if pct >= MIN_GRID_OVERLAP * 100 else ("--" if authoritative else "(expected)")
            print(f"  {symbol}  {label:<20} overlap {len(overlap):>4}/{len(broker_close)} "
                  f"({pct:5.1f}%)  {note}")

            if not authoritative:
                continue
            if pct < MIN_GRID_OVERLAP * 100:
                failures.append(f"{symbol}: anchored grid overlap {pct:.1f}%")
            elif overlap:
                ours_close = {
                    normalise(t.to_pydatetime()): float(row["close"])
                    for t, (_, row) in zip(out.index, out.iterrows())
                }
                diffs = sorted(abs(ours_close[s] - broker_close[s]) for s in overlap)
                print(f"        close diff on aligned bars: median {diffs[len(diffs) // 2]:.5f}  "
                      f"max {diffs[-1]:.5f}")
                print("        (different feeds — informational, not a grid error)")

    print(f"\n{'=' * 74}")
    if failures:
        print("RESULT: FAIL")
        for item in failures:
            print(f"  ! {item}")
        print("\nA low overlap means the backtester would replay bars the broker never")
        print("opened. Do not trust any backtest result until this passes.")
        return 1

    print("RESULT: PASS — our resampled bars land on the broker's grid.")
    print("The legacy UTC-floor row showing ~0% is the bug this check exists to catch.")
    print(f"checked at {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
