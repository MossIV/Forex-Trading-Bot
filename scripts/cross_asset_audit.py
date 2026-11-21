"""Read-only BlackBull Open API audit of cross-asset CFDs and broader FX crosses (D-070).

Queries BlackBull's Open API (strictly read-only — NO orders) for:
  - Core D-016 FX universe (6 pairs) + NZDUSD conversion anchor
  - Broader FX crosses: AUDJPY, USDCHF, EURGBP
  - Cross-asset macro CFDs: XAUUSD, SPX500, US500, NAS100, WTI, BRENT

Measures and records:
  1. Real symbol specs: digits, pipPosition, lotSize, minVolume/stepVolume (real min lots),
     commissionType/rate, swapCalculationType (PIPS vs PERCENTAGE), swapLong/swapShort,
     triple-swap day (WED vs FRI), dynamic leverage tier.
  2. Live spot bid/ask spread snapshot (annotated with UTC timestamp and market-hours caveat).
  3. Refreshes ``reports/symbol_records.json`` with broker-resolved ``baseAsset``/``quoteAsset``
     and the expanded FX conversion table (adding CHF via USDCHF).
  4. Per-pair account requirement table (D-068 rule) at **3,400 NZD** (0.5% and 1.0% risk)
     for H4 (2xATR Donchian / 1.5xATR MA) and D1 (3xATR Carry / 4xATR TSMOM) stops.
  5. Empirical daily-return correlation matrix across the cached history so portfolio heat
     calculations use measured cross-asset correlations rather than an optimistic 0.0 default.

    .venv/Scripts/python.exe scripts/cross_asset_audit.py
"""
from __future__ import annotations

import argparse
import math
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_adapter import APIPayload  # noqa: E402
from broker.openapi_client import MorePayload, OpenApiClient  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from costs.model import FxRates  # noqa: E402
from costs.symbol_costs import SwapCalculationType, SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from data.symbol_cache import DEFAULT_SYMBOL_CACHE_PATH, SymbolRecordCache  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402
from strategies.indicators import atr  # noqa: E402

CORE_FX = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]
NEW_FX = ["AUDJPY", "USDCHF", "EURGBP"]
MACRO_CFDS = ["XAUUSD", "SPX500", "US500", "NAS100", "WTI", "BRENT"]
ALL_TRADABLE = CORE_FX + NEW_FX + MACRO_CFDS
ALL_QUERY = ALL_TRADABLE + ["NZDUSD"]

SPOT_PRICE_SCALE = 100_000


def _build_fx_rates(latest: dict[str, float]) -> dict[str, float]:
    """Units of NZD per 1 unit of each currency, from live broker closes."""
    if "NZDUSD" not in latest or latest["NZDUSD"] <= 0:
        raise RuntimeError("NZDUSD close is required to build NZD conversion rates")
    nzd_per_usd = 1.0 / latest["NZDUSD"]
    rates: dict[str, float] = {"NZD": 1.0, "USD": nzd_per_usd}
    for code, pair in (("JPY", "USDJPY"), ("CAD", "USDCAD"), ("CHF", "USDCHF")):
        if pair in latest and latest[pair] > 0:
            rates[code] = nzd_per_usd / latest[pair]
    for code, pair in (("EUR", "EURUSD"), ("GBP", "GBPUSD"), ("AUD", "AUDUSD")):
        if pair in latest and latest[pair] > 0:
            rates[code] = latest[pair] * nzd_per_usd
    return rates


def _median_atr(bars: list, period: int = 20, tail: int = 500) -> float:
    if len(bars) < period + 2:
        return float("nan")
    sample = bars[-tail:] if tail and len(bars) > tail else bars
    vals = atr(
        [b.high for b in sample],
        [b.low for b in sample],
        [b.close for b in sample],
        period,
    )
    finite = [v for v in vals if v is not None and v > 0]
    return statistics.median(finite) if finite else float("nan")


def _pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 20:
        return float("nan")
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return num / (dx * dy) if dx > 0 and dy > 0 else float("nan")


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only BlackBull cross-asset symbol audit.")
    parser.add_argument("--spot-seconds", type=float, default=10.0)
    parser.add_argument("--balance", type=float, default=3400.0)
    parser.add_argument("--account-leverage", type=float, default=20.0)
    parser.add_argument("--no-save-cache", action="store_true")
    args = parser.parse_args()

    if not load_env():
        print("Could not load .env")
        return 2

    client = OpenApiClient(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
    )

    records: dict[str, dict] = {}
    leverage_tiers: dict[int, float] = {}
    spots: dict[str, tuple[float, float]] = {}
    latest_close: dict[str, float] = {}

    try:
        acct = client.authenticate()
        acct_id = client._require_account()
        trader = client.get_trader()
        acct_lev = float(trader.get("leverageInCents", 2000)) / 100.0
        now_utc = utcnow()
        print("=" * 104)
        print("BLACKBULL OPEN API — CROSS-ASSET SYMBOL AUDIT (READ-ONLY, NO ORDERS)")
        print(f"  timestamp : {now_utc:%Y-%m-%d %H:%M:%S} UTC (weekday={now_utc.strftime('%A')})")
        print(f"  broker    : {acct.get('brokerTitleShort') or acct.get('brokerName')} "
              f"(isLive={acct.get('isLive')}, account leverage=1:{acct_lev:g})")
        print("=" * 104)

        # 1. Asset list -> exact baseAsset / quoteAsset names
        assets_res = client._authenticated_call(
            APIPayload.ASSET_LIST_REQ, {"ctidTraderAccountId": acct_id}
        )
        assets = {
            int(a["assetId"]): str(a.get("name") or "")
            for a in (assets_res.get("payload") or {}).get("asset", [])
        }

        # 2. Symbol list & full records
        symbols = client.get_symbols()
        by_name = {str(s.get("symbolName") or "").upper(): s for s in symbols}
        missing = [n for n in ALL_QUERY if n not in by_name]
        if missing:
            print(f"  WARNING: missing from broker catalogue: {missing}")

        present = [n for n in ALL_QUERY if n in by_name]
        ids = [int(by_name[n]["symbolId"]) for n in present]
        details = {int(d["symbolId"]): d for d in client.get_symbols_by_id(ids)}

        for name in present:
            light = by_name[name]
            sid = int(light["symbolId"])
            full = dict(details[sid])
            full["symbolName"] = name
            full["baseAsset"] = assets.get(int(light.get("baseAssetId", -1)), "")
            full["quoteAsset"] = assets.get(int(light.get("quoteAssetId", -1)), "")
            records[name] = full

        # 3. Dynamic leverage tiers
        lev_ids = sorted({int(r["leverageId"]) for r in records.values() if r.get("leverageId")})
        for lid in lev_ids:
            res = client._authenticated_call(
                2177, {"ctidTraderAccountId": acct_id, "leverageId": lid}
            )
            tiers = ((res.get("payload") or {}).get("leverage") or {}).get("tiers") or []
            if tiers:
                # First tier applies at retail volumes; cTrader scales leverage x100
                leverage_tiers[lid] = float(tiers[0].get("leverage", 0)) / 100.0

        # 4. Latest close prices (for FX table)
        for name in ("NZDUSD", "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF"):
            if name in records:
                candles = client.get_candles(
                    name, symbol_id=int(records[name]["symbolId"]),
                    digits=int(records[name]["digits"]), timeframe=Timeframe.H4, count=5,
                )
                if candles:
                    latest_close[name] = candles[-1].close

        # 5. Live spot spread snapshot
        id_to_name = {int(records[n]["symbolId"]): n for n in ALL_TRADABLE if n in records}
        client.subscribe_spots(list(id_to_name.keys()))
        deadline = time.time() + args.spot_seconds
        raw_quotes: dict[str, tuple[int | None, int | None]] = {}
        while time.time() < deadline:
            try:
                msg = client.await_message(
                    MorePayload.SPOT_EVENT, timeout=max(0.5, deadline - time.time())
                )
            except Exception:
                break
            p = msg.get("payload") or {}
            sym = id_to_name.get(p.get("symbolId"))
            if not sym or p.get("trendbar"):
                continue
            bid = p.get("bid")
            ask = p.get("ask")
            if bid is not None or ask is not None:
                pb, pa = raw_quotes.get(sym, (None, None))
                raw_quotes[sym] = (bid if bid is not None else pb, ask if ask is not None else pa)
        for sym, (b, a) in raw_quotes.items():
            if b and a and a >= b:
                spots[sym] = (b / SPOT_PRICE_SCALE, a / SPOT_PRICE_SCALE)
    finally:
        client.close()

    fx_dict = _build_fx_rates(latest_close)
    fx = FxRates("NZD", fx_dict)

    if not args.no_save_cache:
        store = SymbolRecordCache(DEFAULT_SYMBOL_CACHE_PATH)
        count = store.save(records, fx_dict)
        print(f"  Saved {count} symbol records + {len(fx_dict)} FX rates to {DEFAULT_SYMBOL_CACHE_PATH}")

    print("\n--- FX CONVERSION TABLE (NZD per 1 unit of quote currency) ---")
    print("  " + "  ".join(f"{k}={v:.5f}" for k, v in sorted(fx_dict.items())))

    # ---- Table 1: Broker symbol specifications & spreads ---- #
    print("\n--- 1. MEASURED SYMBOL SPECIFICATIONS, SPREADS & SWAPS ---")
    print(f"{'symbol':<8} {'quote':<5} {'units/lot':>9} {'minLot':>7} {'minUnit':>8} "
          f"{'pip':>7} {'spotBid':>10} {'sprPip':>7} {'sprBps':>7} "
          f"{'swapType':<5} {'swapL':>7} {'swapS':>7} {'x3':<3} {'symLev':>6}")
    sym_costs: dict[str, SymbolCosts] = {}
    day_map = {3: "WED", 5: "FRI"}
    for name in ALL_TRADABLE:
        if name not in records:
            continue
        r = records[name]
        sc = SymbolCosts.from_symbol_record(r)
        sym_costs[name] = sc
        min_l = sc.min_lots or 0.01
        min_units = sc.base_units_per_lot * min_l
        bid, ask = spots.get(name, (float("nan"), float("nan")))
        spr_pips = (ask - bid) / sc.pip_size if math.isfinite(bid) else float("nan")
        spr_bps = ((ask - bid) / bid) * 10_000.0 if math.isfinite(bid) and bid > 0 else float("nan")
        stype = "%pa" if sc.swap_calculation_type == SwapCalculationType.PERCENTAGE else "pips"
        x3 = day_map.get(sc.triple_swap_day, str(sc.triple_swap_day))
        slev = leverage_tiers.get(int(r.get("leverageId") or 0), float("nan"))
        print(
            f"{name:<8} {sc.quote_currency:<5} {sc.base_units_per_lot:>9.1f} {min_l:>7g} "
            f"{min_units:>8.2f} {sc.pip_size:>7g} {bid:>10.3f} {spr_pips:>7.2f} {spr_bps:>7.2f} "
            f"{stype:<5} {sc.swap_long:>+7.2f} {sc.swap_short:>+7.2f} {x3:<3} "
            f"{f'1:{slev:g}' if math.isfinite(slev) else '-':>6}"
        )
    print("  NOTE: Spot spread snapshot taken at UTC time above; Saturday snapshots reflect Friday")
    print("  market-close spreads (conservatively wider than mid-week London/NY liquid spreads).")
    print("  Effective leverage is min(account leverage 1:20, symbol dynamic leverage tier).")

    # ---- Table 2: Cached bar depth & per-pair account requirements at 3,400 NZD ---- #
    print(f"\n--- 2. PER-PAIR ACCOUNT REQUIREMENTS AT {args.balance:,.0f} NZD (D-068 FORMULA) ---")
    print("  min_equity = min_lots * (stop_dist * base_units_per_lot * nzd_per_quote) / risk_fraction")
    print(f"  Using recent median ATR(20) on cached broker bars; account leverage 1:{args.account_leverage:g}, "
          f"margin ceiling 25% ({args.balance * 0.25:,.0f} NZD).\n")
    print(f"{'symbol':<8} {'H4bars':>6} {'H4_span':<21} {'H4ATR':>8} "
          f"{'minNotNZD':>10} {'mrg20x':>7} "
          f"{'H4_2ATR@0.5%':>13} {'@1.0%':>8} {'3400?':>6} "
          f"{'D1_3ATR@0.5%':>13} {'@1.0%':>8} {'3400?':>6}")

    d1_closes_by_sym: dict[str, dict] = {}
    with OHLCVCache(DEFAULT_CACHE_PATH) as cache:
        for name in ALL_TRADABLE:
            if name not in sym_costs:
                continue
            sc = sym_costs[name]
            h4 = cache.read(name, Timeframe.H4)
            d1 = cache.read(name, Timeframe.D1)
            if d1:
                d1_closes_by_sym[name] = {b.timestamp.date(): b.close for b in d1}
            if not h4:
                print(f"{name:<8} {'0':>6}  (no cached H4 bars)")
                continue
            last_px = h4[-1].close
            h4_atr = _median_atr(h4, 20, tail=600)
            d1_atr = _median_atr(d1, 20, tail=250) if d1 else float("nan")
            rate = fx.convert(1.0, sc.quote_currency)
            min_l = sc.min_lots or 0.01
            min_notional_nzd = last_px * sc.base_units_per_lot * min_l * rate
            margin_nzd = min_notional_nzd / args.account_leverage

            # H4 2xATR stop (Donchian default)
            h4_loss_min = (2.0 * h4_atr) * sc.base_units_per_lot * min_l * rate
            h4_req_05 = h4_loss_min / 0.005
            h4_req_10 = h4_loss_min / 0.010
            h4_fit = "0.5%" if h4_req_05 <= args.balance else ("1.0%" if h4_req_10 <= args.balance else "NO")

            # D1 3xATR stop (Carry tight / Trend medium)
            d1_loss_min = (3.0 * d1_atr) * sc.base_units_per_lot * min_l * rate if math.isfinite(d1_atr) else float("nan")
            d1_req_05 = d1_loss_min / 0.005 if math.isfinite(d1_loss_min) else float("nan")
            d1_req_10 = d1_loss_min / 0.010 if math.isfinite(d1_loss_min) else float("nan")
            if math.isfinite(d1_req_05):
                d1_fit = "0.5%" if d1_req_05 <= args.balance else ("1.0%" if d1_req_10 <= args.balance else "NO")
            else:
                d1_fit = "-"

            span = f"{h4[0].timestamp:%Y-%m}..{h4[-1].timestamp:%Y-%m}"
            print(
                f"{name:<8} {len(h4):>6} {span:<21} {h4_atr:>8.4g} "
                f"{min_notional_nzd:>10,.0f} {margin_nzd:>7,.0f} "
                f"{h4_req_05:>13,.0f} {h4_req_10:>8,.0f} {h4_fit:>6} "
                f"{d1_req_05:>13,.0f} {d1_req_10:>8,.0f} {d1_fit:>6}"
            )

    # ---- Table 3: Empirical D1 return correlation matrix (common window 2023-05+) ---- #
    print("\n--- 3. EMPIRICAL D1 RETURN CORRELATION MATRIX (COMMON WINDOW 2023-05..2026-11) ---")
    syms_corr = [s for s in ALL_TRADABLE if s != "US500" and s in d1_closes_by_sym]
    # Compute daily simple returns per symbol
    rets: dict[str, dict] = {}
    for s in syms_corr:
        dates = sorted(d for d in d1_closes_by_sym[s] if d >= datetime(2023, 5, 15).date())
        r_map = {}
        for i in range(1, len(dates)):
            p0 = d1_closes_by_sym[s][dates[i - 1]]
            p1 = d1_closes_by_sym[s][dates[i]]
            if p0 > 0:
                r_map[dates[i]] = p1 / p0 - 1.0
        rets[s] = r_map

    header = f"{'':<8}" + "".join(f"{s[:6]:>7}" for s in syms_corr)
    print(header)
    high_pairs: list[tuple[str, str, float]] = []
    for i, a in enumerate(syms_corr):
        row = f"{a:<8}"
        for j, b in enumerate(syms_corr):
            if i == j:
                row += f"{1.00:>7.2f}"
                continue
            common = sorted(set(rets[a]) & set(rets[b]))
            c = _pearson([rets[a][d] for d in common], [rets[b][d] for d in common])
            row += f"{c:>7.2f}" if math.isfinite(c) else f"{'-':>7}"
            if j > i and math.isfinite(c) and abs(c) >= 0.25:
                high_pairs.append((a, b, c))
        print(row)

    print("\n  Pairs with |corr| >= 0.25 (for RiskManager correlation-adjusted heat):")
    for a, b, c in sorted(high_pairs, key=lambda item: -abs(item[2])):
        print(f"    ({a!r}, {b!r}): {c:+.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
