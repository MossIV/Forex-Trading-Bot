"""Fetch BlackBull M5 & D1 bar history + symbol records for a broad 83-stock US equity basket.

Strictly read-only — NO orders. Writes to a dedicated SQLite cache (`data/cache/us_equities.sqlite`)
and symbol store (`reports/us_equities_records.json`) so the core FX cache stays untouched and
every Path A (5m Stocks-in-Play ORB) backtest runs 100% offline and reproducibly.

    .venv/Scripts/python.exe scripts/fetch_us_equities_m5.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_adapter import APIPayload  # noqa: E402
from broker.openapi_client import MorePayload, OpenApiClient, trendbars_to_candles  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from data.cache import OHLCVCache  # noqa: E402
from data.symbol_cache import DEFAULT_SYMBOL_CACHE_PATH, SymbolRecordCache  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402

US_CACHE_PATH = Path("data/cache/us_equities.sqlite")
US_RECORDS_PATH = Path("reports/us_equities_records.json")

#: Pre-declared broad cross-sector US liquid stock basket (83 enabled tickers on BlackBull).
#: Selected across 9 sectors (Semis, MegaTech/Cloud, Consumer/Internet, EV/Industrials,
#: Financials/Fintech/Crypto, Energy, Retail/Media, Travel/Gaming, China ADRs/Metals)
#: BEFORE inspecting any M5 backtest results — no survivorship cherry-picking.
US_BASKET: list[str] = [
    # Semis & Hardware
    "NVDA", "AMD", "AVGO", "INTC", "MU", "QCOM", "TSM", "MRVL", "AMAT",
    # Mega-Cap Tech & Cloud/Software
    "AAPL", "MSFT", "GOOG", "AMZN", "NFLX", "CRM", "ORCL", "ADBE", "NOW", "PANW",
    "CRWD", "SNOW", "DDOG", "PLTR", "UBER", "ABNB", "SPOT", "ROKU", "SNAP",
    # EV, Autos & Industrials
    "TSLA", "RIVN", "F", "GM", "BA", "CAT", "DE", "GE", "HON", "UPS",
    # Financials, Payments & Crypto-Proxies
    "JPM", "BAC", "GS", "MS", "WFC", "V", "MA", "PYPL", "COIN", "MSTR", "HOOD", "SOFI",
    # Energy
    "XOM", "CVX", "OXY", "SLB", "HAL", "COP",
    # Pharma / Retail / Consumer / Media
    "MRK", "WMT", "COST", "TGT", "HD", "LOW", "NKE", "SBUX", "MCD", "DIS", "CMCSA",
    # Travel & Gaming
    "AAL", "DAL", "CCL", "RCL", "DKNG", "MGM", "WYNN",
    # China ADRs & Materials
    "BABA", "JD", "PDD", "NIO", "LI", "FCX", "NEM", "AA", "CLF",
]

#: Pre-declared 167 additional liquid S&P 500 / Nasdaq 100 / mid-cap US equities enabled on
#: BlackBull (Gate B breadth test: 83 -> 250 stocks so Top-5 RVOL captures genuine high-catalyst
#: Stocks in Play rather than mild mega-cap drift). Selected strictly by index/sector membership
#: BEFORE fetching any M5 bars.
US_BASKET_EXTENDED: list[str] = [
    # Semis / Hardware / Networking
    "KLAC", "LRCX", "ADI", "NXPI", "ON", "MCHP", "TER", "SWKS", "QRVO", "MPWR",
    "WDC", "STX", "HPQ", "DELL", "HPE", "ANET", "CSCO",
    # Software / Cloud / Cyber / Internet / Fintech
    "INTU", "IBM", "ACN", "TTD", "ZS", "NET", "FTNT", "OKTA", "MDB", "TEAM",
    "DOCU", "TWLO", "ZM", "PINS", "LYFT", "RBLX", "U", "AFRM", "UPST", "HUBS",
    "CDNS", "SNPS", "ADSK", "TTWO", "EBAY", "ETSY", "BKNG", "EXPE",
    # Financials / Exchanges / Insurance / Alternatives
    "USB", "PNC", "TFC", "SCHW", "BLK", "SPGI", "MCO", "ICE", "CME", "NDAQ",
    "CB", "PGR", "TRV", "MET", "AIG", "AXP", "SYF", "FIS", "GPN", "IBKR",
    "BX", "KKR", "APO",
    # Industrials / Aerospace / Defense / Transport
    "RTX", "LMT", "NOC", "GD", "LHX", "MMM", "ETN", "EMR", "PH", "ROK",
    "ITW", "CMI", "PCAR", "URI", "UNP", "CSX", "NSC", "FDX", "LUV", "ODFL",
    "WM", "PWR", "OTIS", "TT",
    # Consumer Staples / Retail / Restaurants / Hotels / Gaming / Auto
    "PG", "KO", "PEP", "PM", "MO", "CL", "KMB", "GIS", "KHC", "MDLZ",
    "HSY", "MNST", "STZ", "KR", "DG", "DLTR", "ROST", "TJX", "LULU", "DECK",
    "ANF", "BBY", "ORLY", "AZO", "TSCO", "CMG", "YUM", "DRI", "WEN", "MAR",
    "HLT", "H", "LVS", "CZR", "NCLH", "XPEV",
    # Energy / Midstream / Utilities / Materials / REITs
    "EOG", "DVN", "MPC", "VLO", "PSX", "FANG", "KMI", "WMB", "OKE", "TRGP",
    "NEE", "DUK", "SO", "AEP", "EXC", "VST", "APD", "SHW", "ECL", "DD",
    "NUE", "STLD", "ALB", "SCCO", "AEM", "AMT", "PLD", "EQIX", "PSA", "O",
    "SPG", "DLR", "CCI",
    # Telecom & Media
    "T", "CHTR", "FOX", "FOXA", "LYV", "NYT",
]

US_BASKET_BROAD: list[str] = US_BASKET + US_BASKET_EXTENDED

NY = ZoneInfo("America/New_York")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch BlackBull US equity M5 & D1 bars.")
    parser.add_argument("--universe", choices=("core", "broad"), default="core",
                        help="core=83 D-071 stocks, broad=250 cross-sector US equities")
    parser.add_argument("--m5-count", type=int, default=60_000)
    parser.add_argument("--d1-count", type=int, default=1_000)
    parser.add_argument("--refresh", action="store_true", help="re-fetch already cached symbols")
    parser.add_argument("--spot-seconds", type=float, default=3.5,
                        help="seconds per 50-symbol spot snapshot batch")
    args = parser.parse_args()

    basket = US_BASKET_BROAD if args.universe == "broad" else US_BASKET

    if not load_env():
        print("Could not load .env")
        return 2

    fx_rates = SymbolRecordCache(DEFAULT_SYMBOL_CACHE_PATH).load_fx()

    client = OpenApiClient(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
        request_timeout=30.0,
    )

    records: dict[str, dict] = {}
    spots_usd: dict[str, float] = {}
    lev_tiers: dict[int, float] = {}

    try:
        client.authenticate()
        acct_id = client._require_account()
        assets_res = client._authenticated_call(
            APIPayload.ASSET_LIST_REQ, {"ctidTraderAccountId": acct_id}
        )
        assets = {
            int(a["assetId"]): str(a.get("name") or "")
            for a in (assets_res.get("payload") or {}).get("asset", [])
        }
        symbols = client.get_symbols()
        by_name = {str(s.get("symbolName") or "").upper(): s for s in symbols if s.get("enabled")}

        present = [t for t in basket if t in by_name]
        missing = [t for t in basket if t not in by_name]
        print(f"Fetching {len(present)}/{len(basket)} US equities ({args.universe}, missing={missing})")

        # Load any existing records so previously measured spreads are preserved if silent now
        prev_records: dict[str, dict] = {}
        if US_RECORDS_PATH.exists():
            prev_records = (json.loads(US_RECORDS_PATH.read_text(encoding="utf-8")).get("symbols") or {})

        ids = [int(by_name[t]["symbolId"]) for t in present]
        details: dict[int, dict] = {}
        for i in range(0, len(ids), 100):
            for d in client.get_symbols_by_id(ids[i:i + 100]):
                details[int(d["symbolId"])] = d

        # Resolve leverage tiers
        lids = sorted({int(d["leverageId"]) for d in details.values() if d.get("leverageId")})
        for lid in lids:
            res = client._authenticated_call(2177, {"ctidTraderAccountId": acct_id, "leverageId": lid})
            tiers = ((res.get("payload") or {}).get("leverage") or {}).get("tiers") or []
            if tiers:
                lev_tiers[lid] = float(tiers[0].get("leverage", 0)) / 100.0

        # Spot spreads snapshot in 50-symbol chunks (avoid overwhelming single subscription push)
        id_to_t = {int(by_name[t]["symbolId"]): t for t in present}
        raw_q: dict[str, tuple[int | None, int | None]] = {}
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            client.subscribe_spots(chunk)
            deadline = time.time() + args.spot_seconds
            while time.time() < deadline:
                try:
                    msg = client.await_message(MorePayload.SPOT_EVENT, timeout=max(0.3, deadline - time.time()))
                except Exception:
                    break
                p = msg.get("payload") or {}
                sym = id_to_t.get(p.get("symbolId"))
                if not sym or p.get("trendbar"):
                    continue
                pb, pa = raw_q.get(sym, (None, None))
                raw_q[sym] = (p.get("bid") if p.get("bid") is not None else pb,
                              p.get("ask") if p.get("ask") is not None else pa)
            try:
                client.unsubscribe_spots(chunk)
            except Exception:
                pass

        for t in present:
            sid = int(by_name[t]["symbolId"])
            d = dict(details[sid])
            d["symbolName"] = t
            d["baseAsset"] = t
            d["quoteAsset"] = assets.get(int(by_name[t].get("quoteAssetId", -1)), "USD")
            lid = int(d.get("leverageId") or 0)
            d["symbolLeverage"] = lev_tiers.get(lid, 5.0)
            b, a = raw_q.get(t, (None, None))
            if b and a and a >= b:
                d["spotSpreadUsd"] = round((a - b) / 100_000.0, 5)
                d["spotBidUsd"] = round(b / 100_000.0, 5)
                spots_usd[t] = d["spotSpreadUsd"]
            elif t in prev_records and prev_records[t].get("spotSpreadUsd"):
                d["spotSpreadUsd"] = prev_records[t]["spotSpreadUsd"]
                d["spotBidUsd"] = prev_records[t].get("spotBidUsd")
                spots_usd[t] = float(d["spotSpreadUsd"])
            records[t] = d

        # Merge into existing store so core symbols are never dropped if fetching a subset
        merged_records = dict(prev_records)
        merged_records.update(records)
        US_RECORDS_PATH.parent.mkdir(parents=True, exist_ok=True)
        US_RECORDS_PATH.write_text(
            json.dumps({
                "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "fx_rates": fx_rates,
                "symbols": merged_records,
            }, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        print(f"Saved {len(merged_records)} US equity records ({len(spots_usd)}/{len(records)} in run with spot spreads) to {US_RECORDS_PATH}")

        # Fetch & cache M5 + D1 bars
        US_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with OHLCVCache(US_CACHE_PATH) as cache:
            for idx, t in enumerate(present, 1):
                sid = int(by_name[t]["symbolId"])
                dig = int(details[sid]["digits"])
                existing_m5 = cache.count(t, Timeframe.M5)
                existing_d1 = cache.count(t, Timeframe.D1)
                if not args.refresh and existing_m5 > 5000 and existing_d1 > 100:
                    print(f"  [{idx:>2}/{len(present)}] {t:<6} cached (M5={existing_m5}, D1={existing_d1})")
                    continue
                try:
                    raw_m5 = client.get_trendbars(sid, period="M5", count=args.m5_count)
                    c_m5 = trendbars_to_candles(t, Timeframe.M5, dig, raw_m5)
                    raw_d1 = client.get_trendbars(sid, period="D1", count=args.d1_count)
                    c_d1 = trendbars_to_candles(t, Timeframe.D1, dig, raw_d1)
                    if c_m5:
                        cache.upsert(c_m5)
                    if c_d1:
                        cache.upsert(c_d1)
                    span = f"{c_m5[0].timestamp:%Y-%m-%d}..{c_m5[-1].timestamp:%Y-%m-%d}" if c_m5 else "-"
                    print(f"  [{idx:>2}/{len(present)}] {t:<6} M5={len(c_m5):>5} ({span})  D1={len(c_d1):>4}")
                except Exception as exc:
                    print(f"  [{idx:>2}/{len(present)}] {t:<6} FAILED: {type(exc).__name__}: {exc}")

            # Verify NY-hour bar structure on NVDA
            nvda_m5 = cache.read("NVDA", Timeframe.M5)
            if nvda_m5:
                hrs = Counter(b.timestamp.astimezone(NY).hour for b in nvda_m5)
                open_0930 = sum(1 for b in nvda_m5 if (b.timestamp.astimezone(NY).hour, b.timestamp.astimezone(NY).minute) == (9, 30))
                print(f"\nNVDA M5 NY-hour distribution: {dict(sorted(hrs.items()))}")
                print(f"NVDA M5 exact 09:30 NY opening bars: {open_0930}")
    finally:
        client.close()

    print(f"Done at {utcnow():%Y-%m-%d %H:%M:%S} UTC.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
