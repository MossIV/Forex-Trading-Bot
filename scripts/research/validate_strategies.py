"""Phase 4 gate (G-4): the harness must FAIL a deliberately overfit control.

The order here is deliberate and is the whole point:

  1. **Run the control first.** A grid of `NoiseStrategy` seeds â€” a strategy with
     parameters and *no edge whatsoever*. If the harness does not reject it, the harness
     is measuring something other than skill and nothing it says about a real strategy is
     worth reading.
  2. **Only then** run the real strategies.

A single time split is declared up front (75% selection / 25% out-of-sample) rather than a
full purged walk-forward, for tractability. That is a stated compromise, not a hidden one:
`validation.splits` implements the purged walk-forward and CPCV, and a full run is the
honest way to do this once a configuration is worth the compute.

    .venv/Scripts/python.exe scripts/validate_strategies.py
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.contracts import Candle, Timeframe, utcnow  # noqa: E402
from costs.model import CostModel, FxRates  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from strategies.base import Strategy  # noqa: E402
from strategies.bollinger_meanrev import BollingerMeanReversion  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402
from validation.controls import NoiseStrategy  # noqa: E402
from validation.harness import (  # noqa: E402
    ValidationCriteria,
    periods_per_year_from,
    return_matrix,
    validate,
)
from validation.ledger import TrialLedger  # noqa: E402
from validation.metrics import sharpe_ratio  # noqa: E402

#: Declared up front, before any result is seen.
SELECTION_FRACTION = 0.75

#: The control. A grid of seeds, each a separate configuration.
CONTROL_GRID = [{"seed": s, "probability": 0.02} for s in (1, 2, 3, 4, 5, 6)]

#: The real strategies, as modest parameter grids.
REAL_GRIDS: dict[str, tuple[type[Strategy], list[dict]]] = {
    "ma_crossover": (MaCrossover, [
        {"fast_period": 8, "slow_period": 21},
        {"fast_period": 12, "slow_period": 26},
        {"fast_period": 16, "slow_period": 34},
        {"fast_period": 20, "slow_period": 50},
    ]),
    "bollinger_meanrev": (BollingerMeanReversion, [
        {"period": 14, "num_std": 1.5},
        {"period": 20, "num_std": 2.0},
        {"period": 28, "num_std": 2.0},
        {"period": 20, "num_std": 2.5},
    ]),
}


def slice_bars(bars: list[Candle], start_fraction: float, end_fraction: float) -> list[Candle]:
    lo = int(len(bars) * start_fraction)
    hi = int(len(bars) * end_fraction)
    return bars[lo:hi]


def run_grid(
    strategy_class: type[Strategy],
    params: dict,
    bars_by_symbol: dict[str, list[Candle]],
    model: CostModel,
    config: BacktestConfig,
    *,
    fraction: tuple[float, float] = (0.0, 1.0),
) -> list:
    """Run one configuration over the universe and return its trades."""
    trades = []
    lo, hi = fraction
    for symbol, bars in bars_by_symbol.items():
        window = slice_bars(bars, lo, hi)
        if len(window) < 50:
            continue
        instance = strategy_class(symbols=[symbol], timeframe=Timeframe.H4, params=params)
        result = run_backtest({symbol: window}, instance, model, config)
        trades.extend(result.trades)
    return trades


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 4 validation gate.")
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    parser.add_argument("--symbols", nargs="*", default=["EURUSD", "USDJPY"])
    parser.add_argument("--bars", type=int, default=6000)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--ledger", default="reports/trial_ledger.json")
    parser.add_argument("--preset", default="ecn_standard")
    args = parser.parse_args()

    print("=" * 86)
    print("PHASE 4 â€” VALIDATION GATE (G-4)")
    print("=" * 86)
    print(f"  declared BEFORE any result: selection on the first {SELECTION_FRACTION:.0%}, "
          f"out-of-sample on the last {1 - SELECTION_FRACTION:.0%}")
    print(f"  account preset: {args.preset}   symbols: {', '.join(args.symbols)}")

    # ---- data + costs -------------------------------------------------- #
    from core.env import load_env
    if not load_env():
        return 2
    from broker.openapi_adapter import OpenApiAdapter

    universe = [s.upper() for s in args.symbols]
    adapter = OpenApiAdapter(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
        preload_symbols=universe + ["NZDUSD"],
    )
    if not adapter.connect():
        print("could not connect to the broker")
        return 1

    symbol_costs: dict[str, SymbolCosts] = {}
    latest: dict[str, float] = {}
    try:
        for symbol in universe + ["NZDUSD"]:
            symbol_costs[symbol] = SymbolCosts.from_symbol_record(
                adapter._symbol_record(symbol))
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

    model = CostModel({s: symbol_costs[s] for s in universe}, args.preset,
                      FxRates("NZD", rates))

    with OHLCVCache(args.cache) as cache:
        bars_by_symbol = {}
        for symbol in universe:
            bars = cache.read(symbol, Timeframe.H4)
            if bars:
                bars_by_symbol[symbol] = bars[-args.bars:]
    if not bars_by_symbol:
        print("no cached bars â€” run scripts/fetch_broker_history.py first")
        return 1

    config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots)

    # ------------------------------------------------------------------ #
    # 1. THE CONTROL â€” must be rejected
    # ------------------------------------------------------------------ #
    print(f"\n{'=' * 86}")
    print("STEP 1 â€” CONTROL: a noise strategy with parameters and no edge")
    print("=" * 86)
    ledger = TrialLedger(args.ledger)
    control_runs: dict[str, list] = {}
    for params in CONTROL_GRID:
        label = f"noise_seed{params['seed']}"
        trades = run_grid(NoiseStrategy, params, bars_by_symbol, model, config)
        returns = [t.net for t in trades]
        control_runs[label] = trades
        ledger.record(strategy="noise_control", params=params, symbols=universe,
                      in_sample_sharpe=sharpe_ratio(returns) if len(returns) > 2 else float("nan"),
                      in_sample_net=sum(returns), in_sample_trades=len(returns))
    print(f"  {len(control_runs)} configurations, "
          f"{sum(len(t) for t in control_runs.values())} trades total")

    control_selected = max(
        control_runs, key=lambda k: sharpe_ratio([t.net for t in control_runs[k]]) or -9e9)
    control_trades = control_runs[control_selected]
    print(f"  in-sample winner: {control_selected} "
          f"(SR {sharpe_ratio([t.net for t in control_trades]):.3f})")

    _, control_matrix = return_matrix(control_runs)
    days = sorted({t.exit_time.date() for ts in control_runs.values() for t in ts})
    control_verdict = validate(
        selected_returns=[t.net for t in control_trades],
        oos_returns=[t.net for t in control_trades
                     if t.exit_time > control_trades[len(control_trades) // 2].exit_time],
        trades_by_config=control_runs,
        ledger=_control_ledger(ledger),
        initial_equity=args.balance,
        periods_per_year=periods_per_year_from(days),
    )
    print()
    print(control_verdict.describe())

    if control_verdict.passed:
        print("\n" + "!" * 86)
        print("G-4 FAILED â€” the harness PASSED a strategy with no edge.")
        print("Nothing it says about a real strategy is worth reading until this is fixed.")
        print("!" * 86)
        return 1

    print(f"\n  G-4 CONTROL REJECTED as required "
          f"({len(control_verdict.failures)} check(s) failed)")

    # ------------------------------------------------------------------ #
    # 2. THE REAL STRATEGIES â€” reported, not blessed
    # ------------------------------------------------------------------ #
    print(f"\n{'=' * 86}")
    print("STEP 2 â€” the real strategies, on the same harness")
    print("=" * 86)

    for family, (strategy_class, grid) in REAL_GRIDS.items():
        print(f"\n--- {family} ({len(grid)} configurations) ---")
        runs: dict[str, list] = {}
        for params in grid:
            label = ",".join(f"{k}={v}" for k, v in sorted(params.items()))
            trades = run_grid(strategy_class, params, bars_by_symbol, model, config,
                              fraction=(0.0, SELECTION_FRACTION))
            runs[label] = trades
            ledger.record(strategy=family, params=params, symbols=universe,
                          in_sample_sharpe=sharpe_ratio([t.net for t in trades]) or float("nan"),
                          in_sample_net=sum(t.net for t in trades), in_sample_trades=len(trades))
            print(f"    {label:<34} {len(trades):>5} trades  "
                  f"SR {sharpe_ratio([t.net for t in trades]) or float('nan'):>6.3f}")

        usable = {k: v for k, v in runs.items() if len(v) > 2}
        if len(usable) < 2:
            print("    not enough usable configurations to validate")
            continue

        winner = max(usable, key=lambda k: sharpe_ratio([t.net for t in usable[k]]))
        winner_params = dict(p.split("=") for p in winner.split(","))
        winner_params = {k: float(v) if "." in v else int(v) for k, v in winner_params.items()}

        # Out-of-sample on the held-out tail, declared up front.
        oos_trades = run_grid(strategy_class, winner_params, bars_by_symbol, model, config,
                              fraction=(SELECTION_FRACTION, 1.0))
        oos_returns = [t.net for t in oos_trades]

        all_days = sorted({t.exit_time.date() for ts in usable.values() for t in ts})
        verdict = validate(
            selected_returns=[t.net for t in usable[winner]],
            oos_returns=oos_returns,
            trades_by_config=usable,
            ledger=ledger,
            initial_equity=args.balance,
            periods_per_year=periods_per_year_from(all_days),
        )
        print(f"    winner: {winner}")
        print(f"    out-of-sample: {len(oos_returns)} trades, "
              f"net {sum(oos_returns):+.2f}")
        print()
        for line in verdict.describe().splitlines():
            print(f"    {line}")

    ledger.save()
    print(f"\n{'=' * 86}")
    print(f"trial ledger saved to {args.ledger} ({len(ledger)} configurations total)")
    print("  The ledger is cumulative across runs. A configuration cannot be un-tried,")
    print("  and the deflated Sharpe depends on the count being complete.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


def _control_ledger(ledger: TrialLedger) -> TrialLedger:
    """A view holding only the control's trials, so its deflation is not diluted."""
    view = TrialLedger.__new__(TrialLedger)
    view.path = ledger.path
    view.trials = [t for t in ledger.trials if t.strategy == "noise_control"]
    return view


if __name__ == "__main__":
    raise SystemExit(main())
