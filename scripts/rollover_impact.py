"""Does refusing the rollover window actually change the result?

D-046 measured the spread at 21:00 UTC as ~9× wider than calm hours. This asks the next
question: **does acting on it move the net?**

Runs the one configuration that Phase 4 liked best — `ma_crossover` with the carry filter,
which flipped swap from a cost into a credit (D-043) — under three window policies:

  none             the current default, so Phase 3/4 results stay comparable
  rollover 10min   R-4.4 as written: no entries around the broker's swap time
  rollover 240min  also refuses the 17:00 bar, testing how much is the window vs the setup

The third matters because on an H4 grid the 21:00 bar is the ONLY bar inside a 10-minute
window. A 10-minute filter is therefore almost free and almost certainly does nothing — if
the answer only moves when the window is 4 hours wide, then the effect is trailing-session
liquidity, not the rollover itself.

    .venv/Scripts/python.exe scripts/rollover_impact.py
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.contracts import Candle, Timeframe, utcnow  # noqa: E402
from costs.model import CostModel, FxRates  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from strategies.filters import CarryFilter, FilteredStrategy  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402
from validation.metrics import sharpe_ratio  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: (label, avoid_rollover, lead_minutes)
POLICIES = (
    ("none", False, None),
    ("rollover 10min", True, 10),
    ("rollover 240min", True, 240),
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure the rollover filter's impact.")
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    parser.add_argument("--bars", type=int, default=8000)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    args = parser.parse_args()

    from scripts.fix_probe import load_env
    if not load_env():
        return 2
    from broker.openapi_adapter import OpenApiAdapter

    adapter = OpenApiAdapter(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
        preload_symbols=UNIVERSE + ["NZDUSD"],
    )
    if not adapter.connect():
        print("could not connect")
        return 1

    symbol_costs: dict[str, SymbolCosts] = {}
    latest: dict[str, float] = {}
    try:
        for symbol in UNIVERSE + ["NZDUSD"]:
            symbol_costs[symbol] = SymbolCosts.from_symbol_record(adapter._symbol_record(symbol))
            bars = adapter.get_ohlcv(symbol, Timeframe.H4, count=3)
            if bars:
                latest[symbol] = bars[-1].close
    finally:
        adapter.disconnect()

    nzd_per_usd = 1.0 / latest["NZDUSD"]
    rates = {"NZD": 1.0, "USD": nzd_per_usd}
    for code, pair in (("JPY", "USDJPY"), ("CAD", "USDCAD")):
        if pair in latest:
            rates[code] = nzd_per_usd / latest[pair]
    for code, pair in (("EUR", "EURUSD"), ("GBP", "GBPUSD"), ("AUD", "AUDUSD")):
        if pair in latest:
            rates[code] = latest[pair] * nzd_per_usd

    model = CostModel({s: symbol_costs[s] for s in UNIVERSE}, args.preset, FxRates("NZD", rates))

    with OHLCVCache(args.cache) as cache:
        bars_by_symbol = {}
        for symbol in UNIVERSE:
            bars = cache.read(symbol, Timeframe.H4)
            if bars:
                bars_by_symbol[symbol] = bars[-args.bars:]
    if not bars_by_symbol:
        print("no cached bars")
        return 1

    print("=" * 88)
    print("ROLLOVER FILTER IMPACT — ma_crossover + carry filter (the Phase 4 best)")
    print("=" * 88)
    print(f"  {args.preset}, {args.lots} lots, {args.bars} H4 bars per pair, {len(UNIVERSE)} pairs")
    print(f"  the rollover is 21:00 UTC; on an H4 grid that is ONE bar per day\n")
    print(f"{'policy':<18} {'trades':>7} {'blocked':>8} {'gross':>10} {'spread':>9} "
          f"{'swap':>9} {'net':>10} {'SR':>7}")

    baseline = None
    for label, avoid, lead in POLICIES:
        config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots,
                                avoid_rollover=avoid, rollover_lead_minutes=lead)
        trades, blocked = [], 0
        for symbol, bars in bars_by_symbol.items():
            strategy = FilteredStrategy(
                MaCrossover(symbols=[symbol], timeframe=Timeframe.H4,
                            params={"fast_period": 8, "slow_period": 21}),
                [CarryFilter(model, min_swap_pips=0.0)],
            )
            result = run_backtest({symbol: bars}, strategy, model, config)
            trades.extend(result.trades)
            blocked += result.windows_blocked

        gross = sum(t.gross for t in trades)
        spread = sum(t.spread for t in trades)
        swap = sum(t.swap for t in trades)
        net = sum(t.net for t in trades)
        sr = sharpe_ratio([t.net for t in trades]) or float("nan")
        print(f"{label:<18} {len(trades):>7} {blocked:>8} {gross:>10.2f} {spread:>9.2f} "
              f"{swap:>9.2f} {net:>10.2f} {sr:>7.3f}")
        if baseline is None:
            baseline = net

    print()
    print("  'blocked' counts BARS where an entry was refused by the window, not trades lost.")
    print("  A 10-minute window on an H4 grid can only catch the 21:00 bar, so it is expected")
    print("  to be nearly free. If only the 240-minute policy moves the net, the effect is")
    print("  trailing-session liquidity rather than the rollover instant itself.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
