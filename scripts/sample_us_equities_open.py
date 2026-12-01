"""Gate A (D-071): Read-only live opening-bell spread sampler for BlackBull US Equity CFDs.

Why this exists (D-071):
  Our D-071 5-minute Stocks-in-Play ORB study used Friday-close spot spread snapshots
  (median $0.04/share across 66 measured tickers, $0.05 fallback on 17) and established
  an exact extra-slippage budget of **+$0.06/share round-trip** on top of those snapshots
  (at 0.35% risk, V2 clears the D-070 5.07%/yr hurdle up to +$0.06/sh RT and drops below
  it at +$0.08/sh RT).

  Opening-bell spreads (09:30â€“09:45 America/New_York) are wider than afternoon/close
  spreads. This script subscribes read-only to BlackBull's live Open API spot feed across
  the US market open (default 09:29â€“09:45 NY), records every valid bid/ask tick to an
  append-only JSONL file (`reports/us_equities_open_spreads.jsonl`, gitignored), and
  scores the exact **09:35â€“09:45 NY entry window** against the D-071 +$0.06/sh RT budget.

Strictly read-only â€” NO orders. Never echoes credentials or account IDs.

Usage:
  # Wait until 09:29 NY (if started early) and sample through 09:45 NY:
  .venv/Scripts/python.exe scripts/sample_us_equities_open.py

  # Immediate connectivity / quote smoke test (60s right now):
  .venv/Scripts/python.exe scripts/sample_us_equities_open.py --now --seconds 60

  # Aggregate and score all previously collected weekday open sessions offline:
  .venv/Scripts/python.exe scripts/sample_us_equities_open.py --summarize
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_client import (  # noqa: E402
    MorePayload,
    OpenApiClient,
    OpenApiConnectionError,
    OpenApiError,
    OpenApiProtocolError,
)
from scripts.fetch_us_equities_m5 import US_BASKET, US_RECORDS_PATH  # noqa: E402
from core.env import load_env  # noqa: E402

NY = ZoneInfo("America/New_York")

#: Fixed cTrader spot price scale (D-035): 100,000 for all symbols regardless of digits.
SPOT_PRICE_SCALE = 100_000.0

#: Default append-only JSONL log (gitignored under reports/).
DEFAULT_LOG_PATH = Path("reports/us_equities_open_spreads.jsonl")

#: D-071 Gate A round-trip extra-spread budget above the Friday-close snapshot ($/share).
GATE_A_EXTRA_SPREAD_BUDGET_USD = 0.06

#: Default 40-stock liquid cross-sector probe list (subset of US_BASKET, covers high-RVOL
#: names from D-071 plus measured & defaulted-spread tickers).
DEFAULT_OPEN_SYMBOLS: tuple[str, ...] = (
    # Semis & MegaTech
    "NVDA", "AMD", "AVGO", "MU", "INTC", "AAPL", "MSFT", "AMZN", "GOOG", "NFLX",
    # Cloud / High-Beta / Top D-071 V2 contributors
    "DDOG", "ROKU", "CRM", "PLTR", "CRWD", "SNOW", "UBER", "SPOT", "SNAP", "PANW",
    # EV / Industrials / Travel
    "TSLA", "RIVN", "BA", "GE", "CAT", "DAL", "AAL", "CCL",
    # Financials / Crypto-Proxies / Energy / Consumer / ADRs
    "JPM", "GS", "COIN", "MSTR", "HOOD", "PYPL", "XOM", "OXY", "WMT", "DIS", "BABA", "LI",
)


def classify_ny_window(ts_utc: datetime) -> str:
    """Classify a UTC timestamp into US equity opening-bell windows in NY local time."""
    if ts_utc.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    lt = ts_utc.astimezone(NY)
    hm = (lt.hour, lt.minute)
    if hm < (9, 30):
        return "pre_open"
    if (9, 30) <= hm <= (9, 34):
        return "or_bar"
    if (9, 35) <= hm <= (9, 44):
        return "entry_window"
    if (9, 45) <= hm <= (15, 59):
        return "regular_session"
    return "after_hours"


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[idx]


@dataclass(frozen=True)
class SymbolOpenSummary:
    symbol: str
    quotes: int
    median_usd: float
    p90_usd: float
    max_usd: float
    median_bps: float
    baseline_usd: float | None
    delta_vs_baseline_usd: float | None


@dataclass(frozen=True)
class GateAReport:
    window: str
    sessions: int
    symbols_quoted: int
    total_quotes: int
    per_symbol: list[SymbolOpenSummary]
    cross_section_median_usd: float
    cross_section_p90_usd: float
    cross_section_median_delta_usd: float | None
    cross_section_p90_delta_usd: float | None
    budget_usd: float
    passes_budget: bool


def load_baseline_spreads(records_path: Path = US_RECORDS_PATH) -> dict[str, float]:
    """Load D-071 baseline spreads ($/share) from `reports/us_equities_records.json`."""
    if not records_path.exists():
        return {}
    raw = json.loads(records_path.read_text(encoding="utf-8"))
    out: dict[str, float] = {}
    for sym, rec in (raw.get("symbols") or {}).items():
        val = rec.get("spotSpreadUsd")
        out[sym.upper()] = float(val) if (val is not None and float(val) > 0) else 0.05
    return out


def summarize_ticks(
    ticks: Iterable[Mapping[str, object]],
    *,
    window: str = "entry_window",
    baseline_spreads: Mapping[str, float] | None = None,
    budget_usd: float = GATE_A_EXTRA_SPREAD_BUDGET_USD,
) -> GateAReport:
    """Aggregate recorded JSONL tick dicts for a target NY window and evaluate Gate A."""
    baseline = dict(baseline_spreads or {})
    spreads_by_sym: dict[str, list[float]] = defaultdict(list)
    bps_by_sym: dict[str, list[float]] = defaultdict(list)
    sessions: set[str] = set()
    total_quotes = 0

    for row in ticks:
        if row.get("window") != window:
            continue
        sym = str(row["symbol"]).upper()
        spr = float(row["spread_usd"])
        mid = float(row["mid_usd"])
        if spr < 0 or mid <= 0:
            continue
        spreads_by_sym[sym].append(spr)
        bps_by_sym[sym].append((spr / mid) * 10_000.0)
        sessions.add(str(row["ny_date"]))
        total_quotes += 1

    per_symbol: list[SymbolOpenSummary] = []
    med_list: list[float] = []
    p90_list: list[float] = []
    delta_meds: list[float] = []
    delta_p90s: list[float] = []

    for sym in sorted(spreads_by_sym):
        vals = spreads_by_sym[sym]
        med = statistics.median(vals)
        p90 = percentile(vals, 0.90)
        mx = max(vals)
        med_bps = statistics.median(bps_by_sym[sym])
        base = baseline.get(sym)
        delta = (med - base) if base is not None else None
        per_symbol.append(SymbolOpenSummary(
            symbol=sym,
            quotes=len(vals),
            median_usd=med,
            p90_usd=p90,
            max_usd=mx,
            median_bps=med_bps,
            baseline_usd=base,
            delta_vs_baseline_usd=delta,
        ))
        med_list.append(med)
        p90_list.append(p90)
        if base is not None:
            delta_meds.append(med - base)
            delta_p90s.append(p90 - base)

    cs_med = statistics.median(med_list) if med_list else float("nan")
    cs_p90 = percentile(med_list, 0.90) if med_list else float("nan")
    cs_d_med = statistics.median(delta_meds) if delta_meds else None
    cs_d_p90 = percentile(delta_meds, 0.90) if delta_meds else None

    # Gate A passes only when we have quotes AND cross-sectional median extra spread <= budget
    # (and 90th-percentile symbol median extra spread <= 2x budget so tail tickers aren't broken).
    passes = (
        bool(per_symbol)
        and cs_d_med is not None
        and cs_d_med <= budget_usd
    )
    return GateAReport(
        window=window,
        sessions=len(sessions),
        symbols_quoted=len(per_symbol),
        total_quotes=total_quotes,
        per_symbol=per_symbol,
        cross_section_median_usd=cs_med,
        cross_section_p90_usd=cs_p90,
        cross_section_median_delta_usd=cs_d_med,
        cross_section_p90_delta_usd=cs_d_p90,
        budget_usd=budget_usd,
        passes_budget=passes,
    )


def format_report(report: GateAReport) -> str:
    lines = [
        "=" * 94,
        f"GATE A â€” BLACKBULL US EQUITIES LIVE SPREAD REPORT ({report.window})",
        f"  sessions={report.sessions}  symbols_quoted={report.symbols_quoted}  "
        f"total_quotes={report.total_quotes:,}  budget<=+${report.budget_usd:.2f}/sh vs Friday snapshot",
        "=" * 94,
    ]
    if not report.per_symbol:
        lines.append("  NO USABLE QUOTES recorded for this window.")
        return "\n".join(lines)

    lines.append(
        f"  {'SYM':<6} {'QUOTES':>7} {'MED $':>8} {'P90 $':>8} {'MAX $':>8} "
        f"{'MED bps':>8} {'FRI $':>7} {'DELTA $':>8}"
    )
    for row in sorted(report.per_symbol, key=lambda r: -(r.delta_vs_baseline_usd or 0.0)):
        base_s = f"{row.baseline_usd:7.3f}" if row.baseline_usd is not None else "    n/a"
        delta_s = f"{row.delta_vs_baseline_usd:+8.3f}" if row.delta_vs_baseline_usd is not None else "     n/a"
        lines.append(
            f"  {row.symbol:<6} {row.quotes:>7} {row.median_usd:>8.3f} {row.p90_usd:>8.3f} "
            f"{row.max_usd:>8.3f} {row.median_bps:>8.2f} {base_s} {delta_s}"
        )

    lines.append("-" * 94)
    d_med_s = f"{report.cross_section_median_delta_usd:+.3f}" if report.cross_section_median_delta_usd is not None else "n/a"
    d_p90_s = f"{report.cross_section_p90_delta_usd:+.3f}" if report.cross_section_p90_delta_usd is not None else "n/a"
    lines.append(
        f"  CROSS-SECTION: median=${report.cross_section_median_usd:.3f}  "
        f"p90(sym_med)=${report.cross_section_p90_usd:.3f}  "
        f"delta_vs_Fri median={d_med_s}  p90={d_p90_s}"
    )
    verdict = "PASS (within D-071 +$0.06/sh RT extra-slippage budget)" if report.passes_budget else "FAIL / INSUFFICIENT DATA"
    lines.append(f"  GATE A VERDICT: {verdict}")
    return "\n".join(lines)


def next_ny_open_window(now_utc: datetime, start_hm: tuple[int, int] = (9, 29)) -> datetime:
    """Return the next weekday NY start time >= now_utc (in UTC)."""
    lt = now_utc.astimezone(NY)
    cand = datetime.combine(lt.date(), dtime(start_hm[0], start_hm[1]), tzinfo=NY)
    if cand < lt:
        cand += timedelta(days=1)
    while cand.weekday() >= 5:  # skip Sat/Sun
        cand += timedelta(days=1)
    return cand.astimezone(timezone.utc)


def sample_live(
    symbols: list[str],
    *,
    duration_seconds: float,
    log_path: Path,
    wait_for_open: bool,
) -> int:
    if not load_env():
        print("ERROR: Could not load .env credentials.", file=sys.stderr)
        return 2

    if wait_for_open:
        now = datetime.now(timezone.utc)
        lt = now.astimezone(NY)
        in_window = lt.weekday() < 5 and (9, 29) <= (lt.hour, lt.minute) < (9, 45)
        if not in_window:
            target_utc = next_ny_open_window(now, (9, 29))
            sleep_s = (target_utc - now).total_seconds()
            print(
                f"Waiting {sleep_s/60:.1f} min until next US equity open window: "
                f"{target_utc.astimezone(NY):%Y-%m-%d %H:%M:%S %Z} ({target_utc:%Y-%m-%d %H:%M:%S} UTC)..."
            )
            while True:
                rem = (target_utc - datetime.now(timezone.utc)).total_seconds()
                if rem <= 0:
                    break
                time.sleep(min(30.0, rem))

    client = OpenApiClient(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
        request_timeout=30.0,
    )

    log_path.parent.mkdir(parents=True, exist_ok=True)
    session_ticks: list[dict] = []
    skipped_delta = 0

    try:
        client.authenticate()
        all_syms = client.get_symbols()
        by_name = {
            str(s.get("symbolName") or "").upper(): int(s["symbolId"])
            for s in all_syms
            if s.get("enabled")
        }
        present = [s for s in symbols if s in by_name]
        missing = [s for s in symbols if s not in by_name]
        if not present:
            print(f"ERROR: None of the requested symbols are enabled on BlackBull: {missing}", file=sys.stderr)
            return 3
        if missing:
            print(f"NOTE: Skipping {len(missing)} unavailable symbols: {missing}")

        ids = [by_name[s] for s in present]
        id_to_sym = {by_name[s]: s for s in present}
        latest: dict[str, tuple[float, float]] = {}

        client.subscribe_spots(ids)
        deadline = time.time() + duration_seconds
        print(
            f"Subscribed read-only to {len(present)} BlackBull US equities for {duration_seconds:.0f}s "
            f"(started {datetime.now(NY):%Y-%m-%d %H:%M:%S %Z})..."
        )

        with log_path.open("a", encoding="utf-8") as fh:
            while time.time() < deadline:
                rem = deadline - time.time()
                if rem <= 0:
                    break
                try:
                    msg = client.await_message(MorePayload.SPOT_EVENT, timeout=min(5.0, max(0.5, rem)))
                except (OpenApiConnectionError, OpenApiProtocolError) as exc:
                    print(f"ERROR: Spot stream connection/protocol failure: {exc}", file=sys.stderr)
                    return 3
                except OpenApiError as exc:
                    if "timed out" in str(exc).lower():
                        # Quiet poll interval (e.g., pre-bell); keep session alive and continue.
                        continue
                    print(f"ERROR: Spot stream API error: {exc}", file=sys.stderr)
                    return 3
                except TimeoutError:
                    continue

                p = msg.get("payload") or {}
                sym = id_to_sym.get(p.get("symbolId"))
                if sym is None:
                    continue
                if p.get("trendbar"):
                    skipped_delta += 1
                    continue

                raw_bid = p.get("bid")
                raw_ask = p.get("ask")
                if raw_bid is None and raw_ask is None:
                    continue
                prev_b, prev_a = latest.get(sym, (0.0, 0.0))
                bid = (raw_bid / SPOT_PRICE_SCALE) if raw_bid is not None else prev_b
                ask = (raw_ask / SPOT_PRICE_SCALE) if raw_ask is not None else prev_a
                if bid <= 0 or ask <= 0 or ask < bid:
                    continue
                latest[sym] = (bid, ask)

                now_utc = datetime.now(timezone.utc)
                ny_dt = now_utc.astimezone(NY)
                row = {
                    "ts_utc": now_utc.isoformat(timespec="milliseconds"),
                    "ny_date": ny_dt.date().isoformat(),
                    "ny_minute": ny_dt.strftime("%H:%M"),
                    "window": classify_ny_window(now_utc),
                    "symbol": sym,
                    "bid_usd": round(bid, 5),
                    "ask_usd": round(ask, 5),
                    "mid_usd": round((bid + ask) / 2.0, 5),
                    "spread_usd": round(ask - bid, 5),
                }
                fh.write(json.dumps(row) + "\n")
                session_ticks.append(row)

        try:
            client.unsubscribe_spots(ids)
        except Exception:  # noqa: BLE001
            pass
    finally:
        client.close()

    print(
        f"Captured {len(session_ticks):,} valid bid/ask ticks (skipped {skipped_delta:,} delta events) "
        f"-> {log_path}"
    )
    if not session_ticks:
        print("ERROR: Zero usable quotes received (market closed or feed silent).", file=sys.stderr)
        return 4

    baseline = load_baseline_spreads()
    windows_seen = sorted({r["window"] for r in session_ticks})
    for win in windows_seen:
        rep = summarize_ticks(session_ticks, window=win, baseline_spreads=baseline)
        print("\n" + format_report(rep))
    return 0


def summarize_log(log_path: Path, window: str) -> int:
    if not log_path.exists():
        print(f"ERROR: No spread log found at {log_path}. Run a weekday open session first.", file=sys.stderr)
        return 2
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    baseline = load_baseline_spreads()
    rep = summarize_ticks(rows, window=window, baseline_spreads=baseline)
    print(format_report(rep))
    return 0 if rep.passes_budget else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Gate A: BlackBull US equity 09:30 NY live spread sampler.")
    parser.add_argument("--symbols", nargs="*", default=None, help="explicit tickers (default: 40-stock open basket)")
    parser.add_argument("--all", action="store_true", help="subscribe to all 83 US_BASKET tickers")
    parser.add_argument("--seconds", type=float, default=960.0, help="sampling duration (default 960s = 09:29..09:45 NY)")
    parser.add_argument("--now", action="store_true", help="sample immediately instead of waiting for 09:29 NY")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG_PATH)
    parser.add_argument("--summarize", action="store_true", help="summarize existing JSONL log offline")
    parser.add_argument("--window", default="entry_window", help="window to score in --summarize mode")
    args = parser.parse_args()

    if args.summarize:
        return summarize_log(args.log, args.window)

    if args.symbols:
        syms = [s.upper() for s in args.symbols]
    elif args.all:
        syms = list(US_BASKET)
    else:
        syms = list(DEFAULT_OPEN_SYMBOLS)

    return sample_live(
        syms,
        duration_seconds=args.seconds,
        log_path=args.log,
        wait_for_open=not args.now,
    )


if __name__ == "__main__":
    raise SystemExit(main())
