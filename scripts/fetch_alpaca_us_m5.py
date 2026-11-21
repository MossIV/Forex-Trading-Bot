"""Gate B2 (D-071): Fetch 5+ years of US equity M5 & D1 bars via Alpaca Market Data REST API.

Why this exists (D-071):
  BlackBull's cTrader M5 history cap gives ~10.5 months (11 calendar months) of broad
  cross-sector coverage — too short for monthly Deflated Sharpe (DSR >= 0.95) to have
  statistical power, and blind to the 2022 bear market. Alpaca's free Market Data API
  provides 5+ years of split-adjusted 5-minute (`5Min`) and daily (`1Day`) US equity bars
  (IEX feed, free developer account, no paid subscription).

  Zero new third-party dependencies (pure Python stdlib `urllib.request`). Writes into a
  dedicated SQLite cache (`data/cache/us_equities_alpaca.sqlite`, gitignored) compatible
  with `scripts/us_equities_orb_study.py --cache data/cache/us_equities_alpaca.sqlite`
  replayed under BlackBull's exact measured cost card (`reports/us_equities_records.json`).

Required .env variables (never echoed):
  ALPACA_API_KEY=...
  ALPACA_SECRET_KEY=...

Usage:
  .venv/Scripts/python.exe scripts/fetch_alpaca_us_m5.py --universe broad --start 2021-01-01
  .venv/Scripts/python.exe scripts/us_equities_orb_study.py --cache data/cache/us_equities_alpaca.sqlite --risk-fraction 0.0035
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import http.client
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import Candle, Timeframe, utcnow  # noqa: E402
from data.cache import OHLCVCache  # noqa: E402
from scripts.fetch_us_equities_m5 import US_BASKET, US_BASKET_BROAD  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402

ALPACA_DATA_BASE = "https://data.alpaca.markets/v2/stocks/bars"
ALPACA_CACHE_PATH = Path("data/cache/us_equities_alpaca.sqlite")


def parse_alpaca_timestamp(raw: str) -> datetime:
    """Parse an Alpaca RFC-3339 UTC timestamp string into an aware UTC datetime."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"Alpaca timestamp missing timezone: {raw!r}")
    return dt.astimezone(timezone.utc)


def alpaca_bars_to_candles(
    symbol: str,
    timeframe: Timeframe,
    raw_bars: list[Mapping[str, Any]],
) -> list[Candle]:
    """Convert Alpaca v2 stock bar dicts (`t, o, h, l, c, v`) into sorted valid Candles."""
    out: list[Candle] = []
    sym = symbol.upper()
    for row in raw_bars:
        o = float(row["o"])
        h = float(row["h"])
        lo = float(row["l"])
        c = float(row["c"])
        v = float(row.get("v", 0.0))
        if o <= 0 or h <= 0 or lo <= 0 or c <= 0 or v < 0:
            continue
        # Guard against rare vendor OHLC rounding glitches where open/close sit 1e-6 outside [l, h]
        h = max(h, o, c)
        lo = min(lo, o, c)
        out.append(Candle(
            symbol=sym,
            timeframe=timeframe,
            open=o,
            high=h,
            low=lo,
            close=c,
            volume=v,
            timestamp=parse_alpaca_timestamp(str(row["t"])),
        ))
    out.sort(key=lambda b: b.timestamp)
    return out


def fetch_bars_chunk(
    symbols: list[str],
    *,
    timeframe_api: str,
    start: str,
    end: str,
    feed: str,
    adjustment: str,
    api_key: str,
    secret_key: str,
    max_retries: int = 6,
) -> dict[str, list[dict[str, Any]]]:
    """Fetch paginated bars for a batch of symbols using HTTP keep-alive + gzip."""
    collected: dict[str, list[dict[str, Any]]] = {s.upper(): [] for s in symbols}
    page_token: str | None = None
    headers = {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": secret_key,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "Connection": "keep-alive",
    }
    conn = http.client.HTTPSConnection("data.alpaca.markets", timeout=30.0)

    try:
        while True:
            params: dict[str, str] = {
                "symbols": ",".join(symbols),
                "timeframe": timeframe_api,
                "start": start,
                "end": end,
                "limit": "10000",
                "feed": feed,
                "adjustment": adjustment,
                "sort": "asc",
            }
            if page_token:
                params["page_token"] = page_token
            path = f"/v2/stocks/bars?{urllib.parse.urlencode(params)}"

            payload: dict[str, Any] | None = None
            for attempt in range(max_retries):
                try:
                    conn.request("GET", path, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    if resp.status == 200:
                        if resp.getheader("Content-Encoding", "").lower() == "gzip":
                            raw = gzip.decompress(raw)
                        payload = json.loads(raw.decode("utf-8"))
                        break
                    if resp.status == 429:
                        wait_s = min(60.0, 1.5 * (2.0 ** attempt))
                        time.sleep(wait_s)
                        continue
                    if resp.status in (401, 403):
                        raise RuntimeError(
                            f"Alpaca API authentication/permission failed (HTTP {resp.status}); "
                            "check ALPACA_API_KEY / ALPACA_SECRET_KEY and --feed (free tier uses 'iex')."
                        )
                    if resp.status >= 500 and attempt + 1 < max_retries:
                        time.sleep(2.0 ** attempt)
                        continue
                    raise RuntimeError(f"Alpaca API HTTP {resp.status}: {resp.reason}")
                except (http.client.HTTPException, OSError):
                    conn.close()
                    conn = http.client.HTTPSConnection("data.alpaca.markets", timeout=30.0)
                    if attempt + 1 < max_retries:
                        time.sleep(1.0 + attempt)
                        continue
                    raise

            if payload is None:
                raise RuntimeError("Alpaca API exhausted rate-limit retries (HTTP 429).")

            bars_map = payload.get("bars") or {}
            for sym, rows in bars_map.items():
                collected.setdefault(sym.upper(), []).extend(rows)

            page_token = payload.get("next_page_token")
            if not page_token:
                break
            time.sleep(0.08)
    finally:
        conn.close()

    return collected


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch multi-year US equity M5 + D1 bars from Alpaca.")
    parser.add_argument("--universe", choices=("core", "broad"), default="broad")
    parser.add_argument("--start", default="2021-01-01", help="ISO start date (default 2021-01-01)")
    parser.add_argument("--end", default="2026-11-20", help="ISO end date (default 2026-11-20)")
    parser.add_argument("--feed", choices=("iex", "sip"), default="iex", help="free tier uses 'iex'")
    parser.add_argument("--adjustment", choices=("split", "all", "raw"), default="split")
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--cache", type=Path, default=ALPACA_CACHE_PATH)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()

    load_env()
    api_key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret_key = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    if not api_key or not secret_key:
        print(
            "ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY must be set in .env (free Alpaca developer account).\n"
            "Create a free key at https://alpaca.markets, add both to .env, and re-run this script.",
            file=sys.stderr,
        )
        return 2

    basket = list(US_BASKET_BROAD if args.universe == "broad" else US_BASKET)
    args.cache.parent.mkdir(parents=True, exist_ok=True)
    print(
        f"Fetching {len(basket)} US equities ({args.universe}) from Alpaca ({args.feed}, {args.adjustment}) "
        f"{args.start}..{args.end} -> {args.cache}",
        flush=True,
    )

    with OHLCVCache(args.cache) as cache:
        todo: list[str] = []
        for sym in basket:
            if not args.refresh and cache.count(sym, Timeframe.M5) > 20_000 and cache.count(sym, Timeframe.D1) > 400:
                continue
            todo.append(sym)
        print(f"  already cached: {len(basket) - len(todo)}  to fetch: {len(todo)}", flush=True)

        batches = [todo[i:i + args.batch_size] for i in range(0, len(todo), args.batch_size)]

        def _fetch_one_batch(batch: list[str]) -> list[tuple[str, list[Candle], list[Candle]]]:
            m5_raw = fetch_bars_chunk(
                batch,
                timeframe_api="5Min",
                start=f"{args.start}T00:00:00Z",
                end=f"{args.end}T23:59:59Z",
                feed=args.feed,
                adjustment=args.adjustment,
                api_key=api_key,
                secret_key=secret_key,
            )
            d1_raw = fetch_bars_chunk(
                batch,
                timeframe_api="1Day",
                start=f"{args.start}T00:00:00Z",
                end=f"{args.end}T23:59:59Z",
                feed=args.feed,
                adjustment=args.adjustment,
                api_key=api_key,
                secret_key=secret_key,
            )
            return [
                (
                    sym,
                    alpaca_bars_to_candles(sym, Timeframe.M5, m5_raw.get(sym, [])),
                    alpaca_bars_to_candles(sym, Timeframe.D1, d1_raw.get(sym, [])),
                )
                for sym in batch
            ]

        done_count = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = [pool.submit(_fetch_one_batch, b) for b in batches]
            for fut in concurrent.futures.as_completed(futures):
                for sym, c_m5, c_d1 in fut.result():
                    if c_m5:
                        cache.upsert(c_m5)
                    if c_d1:
                        cache.upsert(c_d1)
                    done_count += 1
                    span = f"{c_m5[0].timestamp:%Y-%m-%d}..{c_m5[-1].timestamp:%Y-%m-%d}" if c_m5 else "-"
                    print(
                        f"  [{done_count:>3}/{len(todo)}] {sym:<6} M5={len(c_m5):>6} ({span})  D1={len(c_d1):>4}",
                        flush=True,
                    )

    print(f"Done at {utcnow():%Y-%m-%d %H:%M:%S} UTC.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
