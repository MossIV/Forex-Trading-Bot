"""Run the reference strategies over history â€” Phase 2's gate (G-2).

**Signal generation only. Nothing is executed, no risk decision is made, and no
order is sent** (spec Â§6). This prints what each strategy *would* do and writes it
to a JSON-lines log so the gate can be verified by counting.

G-2: strategies run over history and emit SL/TP-carrying signals, with **zero
signals lacking SL/TP**. The exit code is non-zero if any signal is missing a stop,
because that failure is otherwise silent â€” in the prior project it produced a bot
that looked healthy and never traded.

    .venv/Scripts/python.exe scripts/run_strategies.py                    # live candles
    .venv/Scripts/python.exe scripts/run_strategies.py --source synthetic # offline
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.contracts import Candle, Timeframe  # noqa: E402
from data.feed import SyntheticFeed  # noqa: E402
from strategies.base import Strategy  # noqa: E402
from strategies.bollinger_meanrev import BollingerMeanReversion  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402
from strategies.ml_stub import MlStub  # noqa: E402
from strategies.signal_log import SignalLog  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]
TIMEFRAMES = [Timeframe.H4]
LOG_PATH = Path("reports/signals.jsonl")


def build() -> list[Strategy]:
    """One instance per strategy per symbol â€” the shape the engine will use."""
    strategies: list[Strategy] = []
    for symbol in UNIVERSE:
        strategies.append(MaCrossover(symbols=[symbol], timeframe=Timeframe.H4))
        strategies.append(BollingerMeanReversion(symbols=[symbol], timeframe=Timeframe.H4))
        strategies.append(MlStub(symbols=[symbol], timeframe=Timeframe.H4))
    return strategies


def fetch_live(symbol: str, timeframe: Timeframe) -> list[Candle]:
    """Real candles through the broker adapter. Read-only."""
    from broker.openapi_adapter import OpenApiAdapter

    adapter = OpenApiAdapter(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ.get("OPENAPI_CLIENT_ID", ""),
        client_secret=os.environ.get("OPENAPI_CLIENT_SECRET", ""),
        access_token=os.environ.get("OPENAPI_ACCESS_TOKEN", ""),
        preload_symbols=UNIVERSE,
    )
    if not adapter.connect():
        raise SystemExit("could not connect to the broker")
    try:
        return adapter.get_ohlcv(symbol, timeframe, count=1000)
    finally:
        adapter.disconnect()


def run(strategy: Strategy, candles: list[Candle], log: SignalLog) -> None:
    """Feed the strategy bar by bar, exactly as the orchestrator will."""
    required = strategy.get_required_history_length()
    for index in range(len(candles)):
        history = candles[: index + 1]
        if len(history) < required:
            continue
        log.summary.bars_processed += 1
        for signal in strategy.on_bar(candles[index], history):
            log.record(signal, bar_index=index)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run strategies over history (no execution).")
    parser.add_argument("--source", choices=["openapi", "synthetic"], default="openapi")
    parser.add_argument("--log", default=str(LOG_PATH))
    args = parser.parse_args()

    if args.source == "openapi":
        from core.env import load_env
        if not load_env():
            return 2

    print(f"=== Phase 2: signal generation only ({args.source} candles, no execution) ===")

    # Gather candles once per symbol.
    candles_by_symbol: dict[str, list[Candle]] = {}
    for symbol in UNIVERSE:
        try:
            if args.source == "openapi":
                bars = fetch_live(symbol, TIMEFRAMES[0])
            else:
                bars = SyntheticFeed(seed=11).fetch(symbol, TIMEFRAMES[0], bars=1000)
        except Exception as exc:  # noqa: BLE001
            print(f"  {symbol:<8} candle fetch failed: {type(exc).__name__}: {exc}")
            bars = []
        candles_by_symbol[symbol] = bars
        print(f"  {symbol:<8} {len(bars):>5} bars")

    strategies = build()
    print(f"\nrunning {len(strategies)} strategy instances ...")

    per_strategy: dict[str, int] = {}
    with SignalLog(args.log) as log:
        for strategy in strategies:
            for symbol in strategy.symbols:
                bars = candles_by_symbol.get(symbol) or []
                if not bars:
                    continue
                before = log.summary.signals_emitted
                run(strategy, bars, log)
                emitted = log.summary.signals_emitted - before
                per_strategy[strategy.name] = per_strategy.get(strategy.name, 0) + emitted

        log.close()
        summary = log.summary
        written = log.read_back()

    print("\n=== results ===")
    for name, count in sorted(per_strategy.items()):
        print(f"  {name:<22} {count:>5} signals")
    print(f"\n  {summary.describe()}")
    print(f"  log: {args.log}  ({len(written)} lines written)")

    print("\n=== sample signals ===")
    for row in written[:5]:
        print(f"  {row['timestamp'][:16]}  {row['strategy_id']:<20} {row['symbol']:<7} "
              f"{row['direction']:<6} sl={row['suggested_sl']} tp={row['suggested_tp']}")

    print("\n=== G-2 ===")
    print(f"  signals written          : {summary.signals_emitted}")
    print(f"  signals missing SL or TP : {len(summary.missing_stops)}")
    if summary.missing_stops:
        for item in summary.missing_stops[:10]:
            print(f"    ! {item}")
        print("  GATE FAILED â€” a signal without a stop would be rejected by the risk")
        print("  manager, silently producing a bot that never trades.")
        return 1

    if summary.signals_emitted == 0:
        print("  No signals were emitted at all. That is suspicious rather than reassuring â€”")
        print("  in the prior project this was the signature of strategies emitting signals")
        print("  the risk manager silently rejected.")
        return 1

    print("  GATE PASSED â€” every signal carries SL and TP.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
