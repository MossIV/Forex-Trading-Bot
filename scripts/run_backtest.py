"""Run the backtest over the broker's cached bars — Phase 3's end-to-end check.

Runs ECN Standard and ECN Prime **side by side with no headline figure**, per OD-5: the
account type is undecided and the two schedules differ by 3 points of break-even win
rate, so naming one would be choosing the answer. `demo_measured` is included as the
like-for-like against the demo we actually trade.

**This is not evidence of edge.** Sizing is a fixed placeholder (Phase 5's risk manager
owns it), the spreads are a single calm-window reading (V29), slippage is not modelled
at all (V26), and no walk-forward or out-of-sample split has been applied (Phase 4).
The numbers below measure that the *engine* works, and nothing more.

    .venv/Scripts/python.exe scripts/run_backtest.py
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.bar_grid import trading_day  # noqa: E402
from core.contracts import Candle, Timeframe, utcnow  # noqa: E402
from costs.model import PRESETS, CostModel, FxRates  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from strategies.base import Strategy  # noqa: E402
from strategies.bollinger_meanrev import BollingerMeanReversion  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: The account is NZD, so every quote currency needs a conversion. Derived from the
#: broker's own quotes for NZDUSD and each pair — NOT invented. NZDUSD is a reference
#: symbol only; it is never traded.
REFERENCE_SYMBOL = "NZDUSD"


def build_strategies() -> list[Strategy]:
    """One instance per strategy per symbol, as the engine will run them."""
    out: list[Strategy] = []
    for symbol in UNIVERSE:
        out.append(MaCrossover(symbols=[symbol], timeframe=Timeframe.H4))
        out.append(BollingerMeanReversion(symbols=[symbol], timeframe=Timeframe.H4))
    return out


def derive_fx_rates(latest: dict[str, float], account_currency: str = "NZD") -> FxRates:
    """Build account-currency conversion rates from the broker's own quotes.

    NZDUSD quotes USD per NZD, so NZD-per-USD is its reciprocal; every other rate
    follows by dividing through. Nothing here is an assumed rate, which matters because
    an invented FX rate scales every P&L number.
    """
    nzdusd = latest.get("NZDUSD")
    if not nzdusd:
        raise SystemExit(
            f"{REFERENCE_SYMBOL} is unavailable, so the account-currency conversion "
            f"cannot be derived. Refusing to substitute an assumed rate — it would "
            f"silently scale every P&L figure."
        )
    nzd_per_usd = 1.0 / nzdusd
    rates: dict[str, float] = {account_currency: 1.0, "USD": nzd_per_usd}
    for code, pair in (("JPY", "USDJPY"), ("CAD", "USDCAD")):
        if latest.get(pair):
            rates[code] = nzd_per_usd / latest[pair]          # JPY/CAD per USD
    for code, pair in (("EUR", "EURUSD"), ("GBP", "GBPUSD"), ("AUD", "AUDUSD")):
        if latest.get(pair):
            rates[code] = latest[pair] * nzd_per_usd          # USD per X, then NZD
    return FxRates(account_currency, rates)


def fetch_reference_rates(symbols: list[str]) -> dict[str, float]:
    """Latest close per pair, straight from the broker (one connect)."""
    from scripts.fix_probe import load_env

    if not load_env():
        raise SystemExit("could not load .env")
    from broker.openapi_adapter import OpenApiAdapter

    adapter = OpenApiAdapter(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ["OPENAPI_CLIENT_ID"],
        client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
        preload_symbols=symbols,
    )
    if not adapter.connect():
        raise SystemExit("could not connect to the broker")
    try:
        latest: dict[str, float] = {}
        for symbol in symbols:
            try:
                bars = adapter.get_ohlcv(symbol, Timeframe.H4, count=2)
                if bars:
                    latest[symbol] = bars[-1].close
            except Exception as exc:  # noqa: BLE001
                print(f"  {symbol}: rate unavailable ({type(exc).__name__})")
        return latest
    finally:
        adapter.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Backtest over the broker's cached bars.")
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    parser.add_argument("--presets", nargs="*",
                        default=["ecn_standard", "ecn_prime", "demo_measured"])
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--max-bars", type=int, default=8500)
    args = parser.parse_args()

    print("=" * 86)
    print("PHASE 3 BACKTEST — arithmetic check, NOT evidence of edge")
    print("=" * 86)

    # ---- data ---------------------------------------------------------- #
    with OHLCVCache(args.cache) as cache:
        bars_by_symbol: dict[str, list[Candle]] = {}
        symbol_costs: dict[str, SymbolCosts] = {}
        for symbol in UNIVERSE:
            bars = cache.read(symbol, Timeframe.H4)
            if not bars:
                print(f"  {symbol}: no cached bars — run scripts/fetch_broker_history.py")
                continue
            bars_by_symbol[symbol] = bars[-args.max_bars:]

        print(f"\n  reference rates from the broker's own quotes ...")
        latest = fetch_reference_rates([REFERENCE_SYMBOL] + UNIVERSE)
        fx = derive_fx_rates(latest)

        # Symbol cost parameters come from the broker's symbol record. Taken from a
        # live read rather than a hardcoded table so a broker change cannot go unnoticed.
        from scripts.fix_probe import load_env
        load_env()
        from broker.openapi_adapter import OpenApiAdapter

        adapter = OpenApiAdapter(
            host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
            port=int(os.environ.get("OPENAPI_PORT", "5036")),
            client_id=os.environ["OPENAPI_CLIENT_ID"],
            client_secret=os.environ["OPENAPI_CLIENT_SECRET"],
            access_token=os.environ["OPENAPI_ACCESS_TOKEN"],
            preload_symbols=UNIVERSE,
        )
        if not adapter.connect():
            raise SystemExit("could not connect for symbol cost records")
        try:
            for symbol in UNIVERSE:
                symbol_costs[symbol] = SymbolCosts.from_symbol_record(
                    adapter._symbol_record(symbol))
        finally:
            adapter.disconnect()

    print(f"\n  NZD per USD = {fx.rates['USD']:.4f}   (derived, not assumed)")
    for symbol in sorted(bars_by_symbol):
        bars = bars_by_symbol[symbol]
        days = len({trading_day(b.timestamp) for b in bars})
        print(f"  {symbol:<8} {len(bars):>5} H4 bars over {days:>4} trading days  "
              f"{bars[0].timestamp:%Y-%m-%d} -> {bars[-1].timestamp:%Y-%m-%d}")

    # ---- run ----------------------------------------------------------- #
    strategies = build_strategies()
    config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots)

    print(f"\n{'=' * 86}")
    print(f"RESULTS — {len(strategies)} strategy instances, {args.lots} lots/trade, "
          f"balance {args.balance:.0f} NZD")
    print("=" * 86)

    summaries: dict[str, list] = {}
    for preset_name in args.presets:
        if preset_name not in PRESETS:
            print(f"  unknown preset {preset_name!r}; skipping")
            continue
        model = CostModel(symbol_costs, preset_name, fx)
        per_strategy: dict[str, list] = defaultdict(list)
        total_trades = 0
        for strategy in strategies:
            one = {s: bars_by_symbol[s] for s in strategy.symbols if s in bars_by_symbol}
            if not one:
                continue
            result = run_backtest(one, strategy, model, config)
            per_strategy[strategy.name].append(result)
            total_trades += len(result.trades)

        print(f"\n--- {preset_name} ---")
        print(f"  {PRESETS[preset_name].description}")
        grand_gross = grand_costs = grand_net = 0.0
        for name in sorted(per_strategy):
            results = per_strategy[name]
            gross = sum(r.gross for r in results)
            costs_ = sum(r.costs for r in results)
            net = sum(r.net for r in results)
            trades = sum(len(r.trades) for r in results)
            wins = sum(r.wins for r in results)
            win_rate = wins / trades if trades else float("nan")
            grand_gross += gross
            grand_costs += costs_
            grand_net += net
            print(f"    {name:<22} trades={trades:<5} win={win_rate:>5.1%}  "
                  f"gross={gross:>9.2f}  costs={costs_:>8.2f}  net={net:>9.2f}")

        swap_share = 0.0
        all_trades = [t for rs in per_strategy.values() for r in rs for t in r.trades]
        if all_trades:
            swap_total = sum(t.swap for t in all_trades)
            swap_share = swap_total / grand_costs if grand_costs else 0.0
        print(f"    {'TOTAL':<22} trades={total_trades:<5} "
              f"gross={grand_gross:>18.2f}  costs={grand_costs:>8.2f}  net={grand_net:>9.2f}")
        if all_trades:
            print(f"    swap is {swap_share:>5.1%} of all costs  "
                  f"({len([t for t in all_trades if t.swap])} of {len(all_trades)} trades "
                  f"were held overnight)")
        summaries[preset_name] = all_trades

    # ---- the identity, over real data ---------------------------------- #
    print(f"\n{'=' * 86}")
    print("ARITHMETIC IDENTITY (net = gross - spread - commission - swap)")
    print("=" * 86)
    for preset_name, trades in summaries.items():
        if not trades:
            continue
        worst = max(abs(t.net - (t.gross - t.spread - t.commission - t.swap)) for t in trades)
        print(f"  {preset_name:<14} {len(trades):>5} trades, "
              f"max |net - (gross - costs)| = {worst:.2e}")

    # ---- honesty box --------------------------------------------------- #
    any_swap = any(t.swap for trades in summaries.values() for t in trades)
    print(f"\n{'=' * 86}")
    print("WHAT THESE NUMBERS ARE NOT")
    print("=" * 86)
    print("""  * NOT evidence of edge. No walk-forward, no out-of-sample split, no CPCV,
    no deflated Sharpe. Those are Phase 4 and none exist yet.
  * SIZING IS A PLACEHOLDER. A fixed lot per trade; the risk manager (Phase 5) owns
    sizing, correlated heat and the kill switch.
  * SLIPPAGE IS NOT MODELLED (V26). Real fills are worse than the modelled ones, so
    these numbers are an upper bound on performance.
  * SPREADS are one calm 150s window (V29). A quiet reading makes costs look lower
    than they will be, and the p10/p90 band was only 0.1 pip wide.
  * The broker's H4 archive has a 13-day hole in Apr 2023 (V30), and entry across
    gaps longer than 60h was skipped rather than scored.""")
    print(f"\n  triple-swap Wednesday present in the run: "
          f"{'yes' if any_swap else 'no overnight trades — swap untested here'}")
    print(f"  generated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
