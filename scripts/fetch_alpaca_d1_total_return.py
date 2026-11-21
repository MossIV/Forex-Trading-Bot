"""Fetch 6.3y (2020-07..2026-11) dividend+split adjusted (`adjustment=all`) D1 bars from Alpaca.

Caches 12 cross-asset macro ETFs + our 83 pre-declared core US equities into
`data/cache/us_d1_total_return.sqlite` (gitignored) for D-074 head-to-head swing/ETF studies.
Runs in ~10 seconds (D1 bars only). Never echoes credentials.

    .venv/Scripts/python.exe scripts/fetch_alpaca_d1_total_return.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import Timeframe, utcnow  # noqa: E402
from data.cache import OHLCVCache  # noqa: E402
from scripts.fetch_alpaca_us_m5 import alpaca_bars_to_candles, fetch_bars_chunk  # noqa: E402
from scripts.fetch_us_equities_m5 import US_BASKET  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402

D1_TR_CACHE_PATH = Path("data/cache/us_d1_total_return.sqlite")

MACRO_ETFS: list[str] = [
    "SPY", "QQQ", "IWM", "EFA", "EEM",
    "TLT", "IEF", "SHY",
    "GLD", "DBC", "UUP", "VNQ",
]


def main() -> int:
    load_env()
    api_key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret_key = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    if not api_key or not secret_key:
        print("ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY must be set in .env", file=sys.stderr)
        return 2

    all_syms = list(dict.fromkeys(MACRO_ETFS + list(US_BASKET)))
    D1_TR_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    print(f"Fetching total-return (adjustment=all) D1 bars for {len(all_syms)} symbols -> {D1_TR_CACHE_PATH}", flush=True)

    with OHLCVCache(D1_TR_CACHE_PATH) as cache:
        for i in range(0, len(all_syms), 20):
            batch = all_syms[i:i + 20]
            raw = fetch_bars_chunk(
                batch,
                timeframe_api="1Day",
                start="2016-01-01T00:00:00Z",
                end="2026-11-20T23:59:59Z",
                feed="iex",
                adjustment="all",
                api_key=api_key,
                secret_key=secret_key,
            )
            for sym in batch:
                candles = alpaca_bars_to_candles(sym, Timeframe.D1, raw.get(sym, []))
                if candles:
                    cache.upsert(candles)
                span = f"{candles[0].timestamp:%Y-%m-%d}..{candles[-1].timestamp:%Y-%m-%d}" if candles else "-"
                print(f"  {sym:<6} D1={len(candles):>4} ({span})", flush=True)

    print(f"Done at {utcnow():%Y-%m-%d %H:%M:%S} UTC.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
