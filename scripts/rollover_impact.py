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
from costs.measured_spread import MeasuredSpreadLookup  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from strategies.filters import CarryFilter, FilteredStrategy  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402
from validation.metrics import sharpe_ratio  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: UTC hours whose fills count as "at the rollover". 21:00 is the measured swapTime; 22:00 is
#: included because the observed widening runs past it, and a genuine fill at either is the
#: thing the flat model could not see.
ROLLOVER_HOURS = (21, 22)

#: (label, use_measured_lookup, avoid_rollover, lead_minutes, defer_rollover)
POLICIES = (
    ("flat, no filter", False, False, None, False),
    ("measured, no filter", True, False, None, False),
    ("measured + cancel", True, True, 10, False),
    ("measured + defer", True, True, 10, True),
    ("measured defer 240", True, True, 240, True),
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure the rollover filter's impact.")
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    parser.add_argument("--bars", type=int, default=8000)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--profile", default=os.environ.get(
        "SPREAD_PROFILE_PATH",
        r"Y:\Ben\hermes\data\home\Forex-Trading-Bot\reports\spread_profile.sqlite"),
        help="spread profile store; omit or point at nothing to stay flat")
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

    model_flat = CostModel({s: symbol_costs[s] for s in UNIVERSE}, args.preset,
                           FxRates("NZD", rates))

    lookup = None
    if args.profile:
        lookup = MeasuredSpreadLookup.from_store(args.profile)
        print(lookup.describe())
        print()
    model_measured = CostModel({s: symbol_costs[s] for s in UNIVERSE}, args.preset,
                               FxRates("NZD", rates), spread_lookup=lookup)

    with OHLCVCache(args.cache) as cache:
        bars_by_symbol = {}
        for symbol in UNIVERSE:
            bars = cache.read(symbol, Timeframe.H4)
            if bars:
                bars_by_symbol[symbol] = bars[-args.bars:]
    if not bars_by_symbol:
        print("no cached bars")
        return 1

    print("=" * 96)
    print("ROLLOVER COST — ma_crossover + carry filter (the Phase 4 best)")
    print("=" * 96)
    print(f"  {args.preset}, {args.lots} lots, {args.bars} H4 bars per pair, {len(UNIVERSE)} pairs")
    print("  the rollover is 21:00 UTC; on an H4 grid that is ONE bar per day")
    print("  'flat' = one spread per symbol; 'measured' = the spread at each fill's moment\n")
    print(f"{'policy':<22} {'trades':>7} {'defer':>6} {'exp':>5} {'gross':>9} "
          f"{'spread':>9} {'swap':>9} {'net':>10} {'SR':>7}")

    baseline = None
    for label, use_lookup, avoid, lead, defer in POLICIES:
        model = model_measured if use_lookup else model_flat
        config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots,
                                avoid_rollover=avoid, rollover_lead_minutes=lead,
                                defer_rollover=defer)
        trades, blocked, deferred, expired = [], 0, 0, 0
        for symbol, bars in bars_by_symbol.items():
            strategy = FilteredStrategy(
                MaCrossover(symbols=[symbol], timeframe=Timeframe.H4,
                            params={"fast_period": 8, "slow_period": 21}),
                [CarryFilter(model, min_swap_pips=0.0)],
            )
            result = run_backtest({symbol: bars}, strategy, model, config)
            trades.extend(result.trades)
            blocked += result.windows_blocked
            deferred += result.deferred_entries
            expired += result.deferred_expired

        gross = sum(t.gross for t in trades)
        spread = sum(t.spread for t in trades)
        swap = sum(t.swap for t in trades)
        net = sum(t.net for t in trades)
        sr = sharpe_ratio([t.net for t in trades]) or float("nan")
        print(f"{label:<22} {len(trades):>7} {deferred:>6} {expired:>5} {gross:>9.2f} "
              f"{spread:>9.2f} {swap:>9.2f} {net:>10.2f} {sr:>7.3f}")
        if baseline is None:
            baseline = net

    print()
    print("  'defer' = signals held out of the window and entered on the first bar outside it")
    print("  'exp'   = deferred signals abandoned as stale")

    # ---- attribute the measured spread back to the rollover ------------------ #
    # The delta between flat and measured is the spread cost the flat model never charged.
    # Splitting it by fill hour says how much of it is the rollover specifically, rather
    # than an aggregate "costs went up" that tells us nothing about what to do.
    config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots)
    trades = []
    for symbol, bars in bars_by_symbol.items():
        strategy = FilteredStrategy(
            MaCrossover(symbols=[symbol], timeframe=Timeframe.H4,
                        params={"fast_period": 8, "slow_period": 21}),
            [CarryFilter(model_measured, min_swap_pips=0.0)],
        )
        trades.extend(run_backtest({symbol: bars}, strategy, model_measured, config).trades)

    rollover_cost = 0.0
    other_cost = 0.0
    rollover_n = 0
    for trade in trades:
        symbol_costs = model_measured.symbols[trade.symbol]
        flat = model_measured.spread_pips(trade.symbol)
        # The round trip's excess over flat, charged at this trade's pip value.
        excess_pips = trade.round_trip_spread_pips - flat
        if excess_pips == 0:
            continue
        excess_quote = excess_pips * symbol_costs.pip_value_per_lot * trade.lots
        excess_account = model_measured.fx.convert(
            excess_quote, symbol_costs.quote_currency)
        at_rollover = trade.entry_time.hour in ROLLOVER_HOURS or trade.exit_time.hour in ROLLOVER_HOURS
        if at_rollover:
            rollover_cost += excess_account
            rollover_n += 1
        else:
            other_cost += excess_account

    print()
    print("  WHERE THE EXTRA SPREAD COST COMES FROM (fills at 21:00 UTC vs everything else)")
    print(f"    round trips touching the rollover : {rollover_n:>4}  "
          f"{rollover_cost:>8.2f} NZD")
    print(f"    round trips not touching it       : {len(trades) - rollover_n:>4}  "
          f"{other_cost:>8.2f} NZD")
    print(f"    {'total excess over the flat model':<34} {rollover_cost + other_cost:>8.2f} NZD")

    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
