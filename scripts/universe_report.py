"""Universe report: fetch, validate, cache and correlate the candidate pairs.

This script is the evidence for **gate G-1** ("live + historical data pulled
reliably; universe correlation measured").

What it does:
  1. Fetches D1 history for the candidate universe (D-005) from free Yahoo data.
  2. Writes it through the incremental SQLite cache (R-9.1).
  3. Runs the integrity checks on every series (R-9.2) and reports faults.
  4. Builds a daily-return correlation matrix and flags redundant pairs at the
     R-10.6 clustering threshold (|rho| >= 0.7).

Run from the repo root:
    .venv/Scripts/python.exe scripts/universe_report.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

# Runnable as a script from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import Candle, Timeframe  # noqa: E402
from data.cache import OHLCVCache  # noqa: E402
from data.feed import YahooFeed  # noqa: E402
from data.integrity import check_series  # noqa: E402

#: Confirmed universe (D-016, user-approved). Pruned from 8 to 6 by measured
#: correlation: NZDUSD (0.89 with AUDUSD) and GBPJPY (0.84 with EURJPY) were dropped
#: as near-duplicates. Deliberately spans more than one currency bloc so positions
#: do not all load on the USD leg.
UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

PERIOD = "5y"
TIMEFRAME = Timeframe.D1

#: R-10.6 clustering threshold.
CORRELATION_THRESHOLD = 0.70

REPORT_PATH = Path("docs/analysis/universe-correlation.md")


def fetch_universe(feed: YahooFeed) -> dict[str, list[Candle]]:
    data: dict[str, list[Candle]] = {}
    for symbol in UNIVERSE:
        try:
            candles = feed.fetch(symbol, TIMEFRAME, period=PERIOD)
        except Exception as exc:  # a single bad symbol must not kill the report
            print(f"  {symbol:<8} FETCH FAILED: {type(exc).__name__}: {exc}")
            candles = []
        data[symbol] = candles
        span = f"{candles[0].timestamp.date()} .. {candles[-1].timestamp.date()}" if candles else "-"
        print(f"  {symbol:<8} {len(candles):>5} bars   {span}")
    return data


def build_report(data: dict[str, list[Candle]]) -> tuple[str, bool]:
    import pandas as pd

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = [
        "# Universe Correlation Report",
        "",
        f"Generated: {now}  ",
        f"Source: Yahoo Finance (free tier, D-007)  ",
        f"Timeframe: {TIMEFRAME.value}  |  Requested period: {PERIOD}  ",
        f"Threshold flagged: |rho| >= {CORRELATION_THRESHOLD} (R-10.6)",
        "",
        "## 1. Data integrity",
        "",
        "| Pair | Bars | First | Last | Unexpected gaps | Weekend gaps | Duplicates | Verdict |",
        "|---|---:|---|---|---:|---:|---:|---|",
    ]

    clean = True
    for symbol in UNIVERSE:
        candles = data.get(symbol) or []
        if not candles:
            lines.append(f"| {symbol} | 0 | - | - | - | - | - | **NO DATA** |")
            clean = False
            continue
        report = check_series(candles)
        verdict = "OK" if report.ok else "**ISSUES**"
        if not report.ok:
            clean = False
        lines.append(
            f"| {symbol} | {report.bars} | {report.first.date()} | {report.last.date()} "
            f"| {len(report.unexpected_gaps)} | {len(report.weekend_gaps)} "
            f"| {len(report.duplicates)} | {verdict} |"
        )

    # Detail on any unexpected gap — these are the findings worth a human's eyes.
    lines += ["", "### Unexpected gaps (detail)", ""]
    any_gap = False
    for symbol in UNIVERSE:
        candles = data.get(symbol) or []
        if not candles:
            continue
        for gap in check_series(candles).unexpected_gaps:
            any_gap = True
            lines.append(
                f"- **{symbol}** `{gap.after.isoformat()}` -> `{gap.before.isoformat()}` "
                f"({gap.missing_bars} bar(s) missing, span {gap.span})"
            )
    if not any_gap:
        lines.append("_None — every series is contiguous apart from the expected weekly close._")

    # ------------------------------------------------------------------ #
    # Correlation
    # ------------------------------------------------------------------ #
    usable = {s: c for s, c in data.items() if len(c) >= 60}
    lines += ["", "## 2. Daily-return correlation", ""]

    if len(usable) < 2:
        lines.append("_Insufficient data to compute a correlation matrix._")
        return "\n".join(lines) + "\n", False

    closes = pd.DataFrame(
        {symbol: pd.Series({c.timestamp: c.close for c in candles}) for symbol, candles in usable.items()}
    ).dropna()
    returns = pd.DataFrame(
        {column: closes[column].apply(lambda v: float(v)).pct_change() for column in closes.columns}
    ).dropna()

    corr = returns.corr()

    lines += [
        f"Aligned observations: **{len(returns)}** daily returns "
        f"({returns.index.min().date()} .. {returns.index.max().date()}).",
        "",
        "| | " + " | ".join(f"**{s}**" for s in corr.columns) + " |",
        "|---|" + "---:|" * len(corr.columns),
    ]
    for symbol in corr.index:
        cells = " | ".join(f"{corr.loc[symbol, other]:+.2f}" for other in corr.columns)
        lines.append(f"| **{symbol}** | {cells} |")

    # ------------------------------------------------------------------ #
    # Clusters and the redundancy verdict
    # ------------------------------------------------------------------ #
    pairs: list[tuple[str, str, float]] = []
    columns = list(corr.columns)
    for i, a in enumerate(columns):
        for b in columns[i + 1:]:
            value = float(corr.loc[a, b])
            if abs(value) >= CORRELATION_THRESHOLD:
                pairs.append((a, b, value))
    pairs.sort(key=lambda item: -abs(item[2]))

    lines += ["", "## 3. Redundant pairs (|rho| >= threshold)", ""]
    if pairs:
        lines += ["| Pair A | Pair B | rho | Reading |", "|---|---|---:|---|"]
        for a, b, value in pairs:
            kind = "same-direction" if value > 0 else "inverse"
            lines.append(f"| {a} | {b} | {value:+.2f} | {kind} cluster |")
    else:
        lines.append("_No pair breaches the threshold — the universe is well diversified._")

    mean_abs = {
        symbol: sum(abs(float(corr.loc[symbol, other])) for other in columns if other != symbol)
        / (len(columns) - 1)
        for symbol in columns
    }
    ranked = sorted(mean_abs.items(), key=lambda item: -item[1])

    lines += [
        "",
        "### Mean |rho| per pair (redundancy ranking)",
        "",
        "| Pair | Mean abs correlation |",
        "|---|---:|",
    ]
    for symbol, value in ranked:
        lines.append(f"| {symbol} | {value:.2f} |")

    worst = ranked[0]
    lines += [
        "",
        "## 4. Recommendation",
        "",
        f"- Most redundant pair in the universe: **{worst[0]}** (mean |rho| {worst[1]:.2f}). "
        f"It is candidacy for removal if the universe needs shrinking for R-10.5 portfolio heat.",
        f"- {len(pairs)} pair(s) breach the R-10.6 clustering threshold and must be treated as "
        f"ONE risk unit by the correlation guard, not as independent positions.",
        "- Note the structural caveat: several pairs share USD as the base or quote leg, so a "
        "USD-wide move correlates the book even when the pairs look diverse. The correlation "
        "guard (R-10.6) is what converts this observation into an enforced limit.",
        "",
        "---",
        "",
        "_Generated by `scripts/universe_report.py`. Regenerate after any change to the universe._",
    ]

    return "\n".join(lines) + "\n", clean


def main() -> int:
    feed = YahooFeed()
    print(f"Fetching {len(UNIVERSE)} pairs, {TIMEFRAME.value}, period={PERIOD} ...")
    data = fetch_universe(feed)

    cached_rows = 0
    cache = OHLCVCache()
    try:
        for symbol, candles in data.items():
            cached_rows += cache.upsert(candles)
        print(f"\nCached {cached_rows} rows -> {cache.path}")
        print(f"Cache now holds {len(cache.symbols())} (symbol, timeframe) series.")
    finally:
        cache.close()

    markdown, clean = build_report(data)

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(markdown, encoding="utf-8")
    print(f"Wrote {REPORT_PATH}")

    # Print the summary table so the run is self-reporting.
    for line in markdown.splitlines():
        if line.startswith("|") and ("OK" in line or "ISSUES" in line or "NO DATA" in line):
            print("  " + line)

    return 0 if clean else 1


if __name__ == "__main__":
    raise SystemExit(main())
