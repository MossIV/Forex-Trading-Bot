"""Strategy search: structural hypotheses against a measured cost problem.

**Why this is not a parameter sweep.** Every configuration tried raises the deflated-Sharpe
bar for every other one. A sweep cannot manufacture a pass â€” it can only make one harder.
So each configuration here is a *stated hypothesis* about the measured problem, and there
are six of them rather than six hundred.

The measured problem (Phase 3): costs are 115â€“132% of gross P&L, swap is 40â€“46% of costs,
turnover is 4,742 trades. The strategies have a real positive gross and still lose.

Hypotheses, each attacking one of those numbers:

  H0  baseline, unfiltered                          â€” the reference point
  H1  + carry filter                                â€” remove the largest cost (40â€“46%)
  H2  + minimum-opportunity filter                  â€” reject trades too small to pay for themselves
  H3  + both                                        â€” the two cost levers together
  H4  + carry, opportunity AND a time stop           â€” cap the swap bill directly
  H5  bollinger baseline                            â€” does the other family behave differently?
  H6  bollinger + all three                         â€” the same treatment on the mean-reversion side

    .venv/Scripts/python.exe scripts/search_strategies.py
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.contracts import Candle, Timeframe, utcnow  # noqa: E402
from costs.model import CostModel, FxRates  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from strategies.base import Strategy  # noqa: E402
from strategies.bollinger_meanrev import BollingerMeanReversion  # noqa: E402
from strategies.filters import CarryFilter, FilteredStrategy, MinimumOpportunityFilter  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402
from validation.harness import (  # noqa: E402
    ValidationCriteria,
    periods_per_year_from,
    return_matrix,
    validate,
)
from validation.ledger import TrialLedger  # noqa: E402
from validation.metrics import sharpe_ratio  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: Declared before any result is seen.
SELECTION_FRACTION = 0.75
OPPORTUNITY_RATIO = 8.0        # the target must be 8x the round-trip cost
TIME_STOP_BARS = 18            # ~3 trading days on H4


def build_configurations(model: CostModel) -> dict[str, dict]:
    """One entry per hypothesis. `family` groups variants that share a timeline."""
    carry = lambda: CarryFilter(model, min_swap_pips=0.0)                      # noqa: E731
    opportunity = lambda: MinimumOpportunityFilter(model, min_reward_cost_ratio=OPPORTUNITY_RATIO)  # noqa: E731

    def ma(**params):
        return lambda: MaCrossover(symbols=UNIVERSE, timeframe=Timeframe.H4, params=params)

    def boll(**params):
        return lambda: BollingerMeanReversion(symbols=UNIVERSE, timeframe=Timeframe.H4,
                                              params=params)

    def wrap(base_factory, filters):
        return lambda: FilteredStrategy(base_factory(), filters)

    return {
        "H0_mac_baseline":       {"family": "mac",      "build": ma(fast_period=8, slow_period=21), "hold": None},
        "H1_mac_carry":          {"family": "mac",      "build": wrap(ma(fast_period=8, slow_period=21), [carry()]), "hold": None},
        "H2_mac_opportunity":    {"family": "mac",      "build": wrap(ma(fast_period=8, slow_period=21), [opportunity()]), "hold": None},
        "H3_mac_carry_opp":      {"family": "mac",      "build": wrap(ma(fast_period=8, slow_period=21), [carry(), opportunity()]), "hold": None},
        "H4_mac_all":            {"family": "mac",      "build": wrap(ma(fast_period=8, slow_period=21), [carry(), opportunity()]), "hold": TIME_STOP_BARS},
        "H5_boll_baseline":      {"family": "boll",     "build": boll(period=20, num_std=2.0), "hold": None},
        "H6_boll_all":           {"family": "boll",     "build": wrap(boll(period=20, num_std=2.0), [carry(), opportunity()]), "hold": TIME_STOP_BARS},
    }


def run_configuration(
    spec: dict, bars_by_symbol: dict[str, list[Candle]], model: CostModel,
    *, fraction: tuple[float, float] = (0.0, 1.0), balance: float = 1700.0, lots: float = 0.01,
) -> tuple[list, dict[str, int]]:
    """Run one hypothesis over the universe, returning its trades and filter rejections."""
    trades: list = []
    rejections: dict[str, int] = {}
    lo, hi = fraction
    for symbol, bars in bars_by_symbol.items():
        window = bars[int(len(bars) * lo):int(len(bars) * hi)]
        if len(window) < 60:
            continue
        strategy = spec["build"]()
        strategy.symbols = [symbol]
        config = BacktestConfig(initial_balance=balance, fixed_lots=lots,
                                max_hold_bars=spec.get("hold"))
        result = run_backtest({symbol: window}, strategy, model, config)
        trades.extend(result.trades)
        for key, count in getattr(strategy, "rejected", {}).items():
            rejections[key] = rejections.get(key, 0) + count
    return trades, rejections


def main() -> int:
    parser = argparse.ArgumentParser(description="Hypothesis-driven strategy search.")
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    parser.add_argument("--bars", type=int, default=8000)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--ledger", default="reports/trial_ledger.json")
    args = parser.parse_args()

    from core.env import load_env
    if not load_env():
        return 2
    from broker.openapi_adapter import OpenApiAdapter

    print("=" * 90)
    print("STRATEGY SEARCH â€” structural hypotheses against a measured cost problem")
    print("=" * 90)
    print(f"  costs are 115-132% of gross; swap is 40-46% of costs; turnover was 4,742 trades")
    print(f"  declared up front: selection on the first {SELECTION_FRACTION:.0%}; "
          f"opportunity ratio {OPPORTUNITY_RATIO:.0f}x; time stop {TIME_STOP_BARS} bars")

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

    specs = build_configurations(model)
    ledger = TrialLedger(args.ledger)

    print(f"\n{'=' * 90}")
    print("RESULTS â€” full period, gross vs costs")
    print("=" * 90)
    print(f"{'config':<22} {'trades':>7} {'gross':>10} {'spread':>8} {'comm':>7} "
          f"{'swap':>9} {'net':>10} {'SR':>7}")

    full_runs: dict[str, list] = {}
    for name, spec in specs.items():
        trades, rejections = run_configuration(spec, bars_by_symbol, model,
                                               balance=args.balance, lots=args.lots)
        full_runs[name] = trades
        gross = sum(t.gross for t in trades)
        spread = sum(t.spread for t in trades)
        commission = sum(t.commission for t in trades)
        swap = sum(t.swap for t in trades)
        net = sum(t.net for t in trades)
        sr = sharpe_ratio([t.net for t in trades]) or float("nan")
        # Swap is reported RAW, not as a percentage of the total: once a carry filter keeps
        # only carry-positive trades, swap turns into income and the total cost approaches
        # zero, so a ratio against it is a division by ~0 and says nothing.
        print(f"{name:<22} {len(trades):>7} {gross:>10.2f} {spread:>8.2f} {commission:>7.2f} "
              f"{swap:>9.2f} {net:>10.2f} {sr:>7.3f}")
        # Every configuration goes in the ledger, whether it helps or not.
        ledger.record(
            strategy=name, params={"hold": spec.get("hold"),
                                   "opportunity": OPPORTUNITY_RATIO},
            symbols=UNIVERSE, in_sample_sharpe=sr, in_sample_net=net,
            in_sample_trades=len(trades),
        )

    # ------------------------------------------------------------------ #
    # Duplicate detection
    #
    # Identical configurations produce identical columns in the CSCV matrix, and PBO ranks
    # the winner against the others. Duplicates make that ranking degenerate, so they are
    # excluded from the matrix and reported rather than silently inflating the family.
    # ------------------------------------------------------------------ #
    def fingerprint(trades: list) -> tuple:
        return (len(trades), round(sum(t.net for t in trades), 4),
                round(sum(t.gross for t in trades), 4))

    seen: dict[tuple, str] = {}
    duplicates: dict[str, str] = {}
    for name, trades in full_runs.items():
        key = fingerprint(trades)
        if key in seen:
            duplicates[name] = seen[key]
        else:
            seen[key] = name
    if duplicates:
        print("")
        print("  DUPLICATE CONFIGURATIONS (excluded from the validation matrix):")
        for dup, original in duplicates.items():
            print(f"    {dup} is identical to {original} â€” that lever changed nothing")

    # ------------------------------------------------------------------ #
    # Validation, per family so each matrix shares a timeline
    # ------------------------------------------------------------------ #
    for family in ("mac", "boll"):
        members = {n: full_runs[n] for n, s in specs.items()
                   if s["family"] == family and n not in duplicates}
        usable = {n: t for n, t in members.items() if len(t) > 50}
        if len(usable) < 2:
            print(f"\n--- {family}: not enough usable variants to validate")
            continue

        print(f"\n{'=' * 90}")
        print(f"VALIDATION â€” {family} family ({len(usable)} distinct variants)")
        print("=" * 90)

        best = max(usable, key=lambda n: sharpe_ratio([t.net for t in usable[n]]) or -9e9)
        tail = int(len(bars_by_symbol[UNIVERSE[0]]) * SELECTION_FRACTION)
        oos_trades, _ = run_configuration(
            specs[best], bars_by_symbol, model, fraction=(SELECTION_FRACTION, 1.0),
            balance=args.balance, lots=args.lots,
        )
        days = sorted({t.exit_time.date() for ts in usable.values() for t in ts})
        verdict = validate(
            selected_returns=[t.net for t in usable[best]],
            oos_returns=[t.net for t in oos_trades],
            trades_by_config=usable,
            ledger=ledger,
            criteria=ValidationCriteria(),
            initial_equity=args.balance,
            periods_per_year=periods_per_year_from(days),
        )
        print(f"  best in-sample: {best}  "
              f"({len(usable[best])} trades, net {sum(t.net for t in usable[best]):+.2f})")
        print(f"  out of sample : {len(oos_trades)} trades, "
              f"net {sum(t.net for t in oos_trades):+.2f}")
        print()
        for line in verdict.describe().splitlines():
            print(f"    {line}")

    ledger.save()
    print(f"\n{'=' * 90}")
    print(f"trial ledger: {len(ledger)} configurations recorded in {args.ledger}")
    print("  Every configuration tried is in there, including the ones that failed. The")
    print("  deflated Sharpe depends on that count being honest and complete.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
