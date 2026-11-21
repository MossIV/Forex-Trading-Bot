"""Read-only BlackBull Open API audit of US Equity CFDs for Path A (5m Stocks-in-Play ORB).

Strictly read-only — NO orders, NO credentials or account IDs echoed.
Measures the exact broker realities that decide whether a 3,400 NZD account can trade US
single-stock CFDs intraday (09:30 -> 15:55 NY, zero overnight swap):
  1. Exact count of enabled US stock CFDs (regular vs `-24` extended-hours).
  2. Commission rate AND `preciseMinCommission` (catches hidden per-ticket minimums!).
  3. Dynamic leverage tier (`leverageId`) and implied margin / max concurrent positions at 3,400 NZD.
  4. Short-selling eligibility (`enableShortSelling` / `tradingMode`) and trading schedule.
  5. Real M5 & D1 history depth, M5 ATR(20), and Friday-close spot spreads on representative
     high-beta US stocks.

    .venv/Scripts/python.exe scripts/us_equities_audit.py
"""
from __future__ import annotations

import math
import os
import statistics
import sys
import time
from collections import Counter

sys.path.insert(0, r"D:\github\Forex-Trading-Bot")
sys.path.insert(0, str(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from broker.openapi_adapter import APIPayload  # noqa: E402
from broker.openapi_client import MorePayload, OpenApiClient, trendbars_to_candles  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from costs.model import FxRates  # noqa: E402
from data.symbol_cache import DEFAULT_SYMBOL_CACHE_PATH, SymbolRecordCache  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402
from strategies.indicators import atr  # noqa: E402

SAMPLE_TICKERS = [
    "NVDA", "TSLA", "AMD", "META", "AAPL", "MSFT", "AMZN", "NFLX",
    "PLTR", "COIN", "MSTR", "SMCI", "UBER", "SOFI", "SPY", "QQQ",
    "NVDA-24", "TSLA-24", "SPY-24", "QQQ-24",
]


def main() -> int:
    if not load_env():
        print("Could not load .env")
        return 2

    store = SymbolRecordCache(DEFAULT_SYMBOL_CACHE_PATH)
    fx = FxRates("NZD", store.load_fx())
    nzd_per_usd = fx.convert(1.0, "USD")

    client = OpenApiClient(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
    )

    try:
        acct = client.authenticate()
        acct_id = client._require_account()
        trader = client.get_trader()
        acct_lev = float(trader.get("leverageInCents", 2000)) / 100.0
        now_utc = utcnow()
        print("=" * 108)
        print("BLACKBULL OPEN API — US EQUITY CFD AUDIT (PATH A FEASIBILITY GATE, READ-ONLY)")
        print(f"  timestamp : {now_utc:%Y-%m-%d %H:%M:%S} UTC ({now_utc.strftime('%A')})")
        print(f"  broker    : {acct.get('brokerTitleShort') or acct.get('brokerName')} "
              f"(isLive={acct.get('isLive')}, account leverage=1:{acct_lev:g}, NZD/USD={nzd_per_usd:.4f})")
        print("=" * 108)

        assets_res = client._authenticated_call(
            APIPayload.ASSET_LIST_REQ, {"ctidTraderAccountId": acct_id}
        )
        assets = {
            int(a["assetId"]): str(a.get("name") or "")
            for a in (assets_res.get("payload") or {}).get("asset", [])
        }

        symbols = client.get_symbols()
        enabled = [s for s in symbols if s.get("enabled")]
        by_name = {str(s.get("symbolName") or "").upper(): s for s in enabled}

        # Identify USD-quoted equity/ETF CFDs (exclude FX 6-char, .F futures, .P, indices/commodities)
        non_eq = {
            "XAUUSD", "XAGUSD", "SPX500", "US500", "NAS100", "US30", "WTI", "BRENT",
            "NATGAS", "COPPER", "CORN", "WHEAT", "SOYBEAN", "SUGAR", "ARABICA", "ROBUSTA",
            "GASOLINE", "HEATINGOIL", "BTCUSD", "ETHUSD", "LTCUSD", "XRPUSD", "ADAUSD", "SOLUSD",
        }
        usd_eq = []
        for s in enabled:
            name = str(s.get("symbolName") or "")
            up = name.upper()
            q = assets.get(int(s.get("quoteAssetId", -1)), "")
            if q != "USD":
                continue
            if up in non_eq or up.endswith((".F", ".P")) or "." in up:
                continue
            if len(up) == 6 and up.isalpha() and up.endswith("USD"):
                continue
            usd_eq.append(s)

        ext24 = [s for s in usd_eq if str(s.get("symbolName", "")).endswith("-24")]
        reg = [s for s in usd_eq if not str(s.get("symbolName", "")).endswith("-24")]
        print(f"\n--- 1. UNIVERSE SIZE ---")
        print(f"  Enabled USD equity/ETF CFDs : {len(usd_eq)}  (regular={len(reg)}, '-24' extended={len(ext24)})")

        # Fetch full symbol records in batches of 100 across ALL enabled USD equity CFDs!
        all_details: dict[int, dict] = {}
        all_ids = [int(s["symbolId"]) for s in usd_eq]
        for i in range(0, len(all_ids), 100):
            batch = all_ids[i: i + 100]
            for d in client.get_symbols_by_id(batch):
                all_details[int(d["symbolId"])] = d

        # Aggregate distributions across the entire US equity catalogue
        comm_dist = Counter()
        min_comm_dist = Counter()
        lev_dist = Counter()
        short_dist = Counter()
        mode_dist = Counter()
        lot_dist = Counter()
        unit_dist = Counter()
        for s in usd_eq:
            d = all_details.get(int(s["symbolId"]), {})
            ct = d.get("commissionType")
            cr = (int(d.get("preciseTradingCommissionRate") or 0)) / (1e5 if ct == 3 else 1e8)
            mc = (int(d.get("preciseMinCommission") or 0)) / 1e8
            mct = d.get("minCommissionType")
            comm_dist[(ct, round(cr, 6))] += 1
            min_comm_dist[(mct, round(mc, 4))] += 1
            lev_dist[d.get("leverageId")] += 1
            short_dist[d.get("enableShortSelling")] += 1
            mode_dist[d.get("tradingMode")] += 1
            ls = int(d.get("lotSize") or 0)
            mv = int(d.get("minVolume") or 0)
            lot_dist[(ls / 100.0, mv / ls if ls else 0.0)] += 1
            unit_dist[d.get("measurementUnits")] += 1

        # Resolve dynamic leverage tiers
        lev_map: dict[int, list] = {}
        for lid in sorted(k for k in lev_dist if k is not None):
            try:
                res = client._authenticated_call(
                    2177, {"ctidTraderAccountId": acct_id, "leverageId": int(lid)}
                )
                tiers = ((res.get("payload") or {}).get("leverage") or {}).get("tiers") or []
                lev_map[int(lid)] = [(t.get("volume"), float(t.get("leverage", 0)) / 100.0) for t in tiers]
            except Exception as exc:
                lev_map[int(lid)] = [("err", str(exc))]

        print("\n--- 2. FULL CATALOGUE ECONOMICS (ALL ENABLED US EQUITIES) ---")
        print(f"  commissionType & rate   : {dict(comm_dist)}")
        print(f"    (type 2 = USD_PER_LOT, type 3 = %_OF_VALUE)")
        print(f"  minCommission (type, $) : {dict(min_comm_dist)}")
        print(f"  units/lot & minLot      : {dict(lot_dist)}")
        print(f"  measurementUnits        : {dict(unit_dist)}")
        print(f"  enableShortSelling      : {dict(short_dist)}")
        print(f"  tradingMode (0=ENABLED) : {dict(mode_dist)}")
        print(f"  leverageId counts       : {dict(lev_dist)}")
        print("  Dynamic leverage tiers  :")
        for lid, tiers in lev_map.items():
            print(f"    leverageId={lid} ({lev_dist[lid]} symbols): {tiers[:3]}")

        # Inspect one sample full record's keys & trading schedule
        sample_rec = all_details.get(int(by_name["NVDA"]["symbolId"])) if "NVDA" in by_name else None
        if sample_rec:
            print(f"\n  NVDA raw keys           : {sorted(sample_rec.keys())}")
            print(f"  NVDA scheduleTimeZone   : {sample_rec.get('scheduleTimeZone')}")
            print(f"  NVDA schedule (first 2) : {(sample_rec.get('schedule') or [])[:2]}")
            print(f"  NVDA swapLong/Short     : {sample_rec.get('swapLong')} / {sample_rec.get('swapShort')} "
                  f"(type={sample_rec.get('swapCalculationType')}, roll3={sample_rec.get('swapRollover3Days')})")

        # 3. Sample high-beta liquid US stocks: M5 depth, D1 depth, M5 ATR, spreads, 3,400 NZD feasibility
        found_samples = [t for t in SAMPLE_TICKERS if t in by_name]
        missing_samples = [t for t in SAMPLE_TICKERS if t not in by_name]
        print(f"\n--- 3. REPRESENTATIVE HIGH-BETA US STOCKS ({len(found_samples)} found, missing={missing_samples}) ---")

        # Spot check (6s)
        s_ids = [int(by_name[t]["symbolId"]) for t in found_samples]
        id_to_t = {int(by_name[t]["symbolId"]): t for t in found_samples}
        client.subscribe_spots(s_ids)
        deadline = time.time() + 6.0
        raw_q: dict[str, tuple[int | None, int | None]] = {}
        while time.time() < deadline:
            try:
                msg = client.await_message(MorePayload.SPOT_EVENT, timeout=max(0.5, deadline - time.time()))
            except Exception:
                break
            p = msg.get("payload") or {}
            sym = id_to_t.get(p.get("symbolId"))
            if not sym or p.get("trendbar"):
                continue
            pb, pa = raw_q.get(sym, (None, None))
            raw_q[sym] = (p.get("bid") if p.get("bid") is not None else pb,
                          p.get("ask") if p.get("ask") is not None else pa)

        print(f"{'ticker':<9} {'last$':>8} {'spr$':>7} {'sprBps':>7} {'comm$/sh':>8} {'minCom$':>8} "
              f"{'lev':>5} {'short?':>6} {'M5bars':>6} {'M5_span':<21} {'M5ATR$':>7} {'M5vol>0':>7} {'D1bars':>6}")
        for t in found_samples:
            sid = int(by_name[t]["symbolId"])
            d = all_details[sid]
            dig = int(d["digits"])
            ct = d.get("commissionType")
            cr = (int(d.get("preciseTradingCommissionRate") or 0)) / (1e5 if ct == 3 else 1e8)
            mc = (int(d.get("preciseMinCommission") or 0)) / 1e8
            lid = d.get("leverageId")
            slev = lev_map.get(int(lid), [(0, 0)])[0][1] if lid in lev_map else 0.0
            eff_lev = min(acct_lev, float(slev)) if isinstance(slev, (int, float)) and slev > 0 else acct_lev
            short_ok = d.get("enableShortSelling")

            raw_m5 = client.get_trendbars(sid, period="M5", count=15_000)
            c_m5 = trendbars_to_candles(t, Timeframe.M15, dig, raw_m5)
            raw_d1 = client.get_trendbars(sid, period="D1", count=2_000)
            c_d1 = trendbars_to_candles(t, Timeframe.D1, dig, raw_d1)
            last_px = c_d1[-1].close if c_d1 else (c_m5[-1].close if c_m5 else 0.0)
            m5_a = (
                statistics.median([v for v in atr([b.high for b in c_m5], [b.low for b in c_m5], [b.close for b in c_m5], 20) if v][-500:])
                if len(c_m5) > 30 else 0.0
            )
            nonzero_vol = sum(1 for b in c_m5[-500:] if b.volume > 0) / max(1, min(500, len(c_m5))) * 100.0
            b, a = raw_q.get(t, (None, None))
            spr_usd = ((a - b) / 100_000.0) if (b and a and a >= b) else float("nan")
            spr_bps = (spr_usd / last_px * 10000.0) if (math.isfinite(spr_usd) and last_px > 0) else float("nan")
            span = f"{c_m5[0].timestamp:%Y-%m-%d}..{c_m5[-1].timestamp:%Y-%m-%d}" if c_m5 else "-"
            print(f"{t:<9} {last_px:>8.2f} {spr_usd:>7.3f} {spr_bps:>7.2f} {cr:>8.4f} {mc:>8.2f} "
                  f"1:{eff_lev:<3g} {str(short_ok):>6} {len(c_m5):>6} {span:<21} {m5_a:>7.3f} {nonzero_vol:>6.0f}% {len(c_d1):>6}")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
