"""Does the risk layer change what a run would have done? — the empirical half of D-066.

**What this exists to measure.** `risk/manager.py` had every veto and nothing called it, so
every published number was produced with the 10%/15% halts, the margin ceiling, the spread rule
and the R-4.4 windows *described but not in force*. `risk/gate.py` wires them in; this script
runs one configuration twice — gate off (the existing path) and gate on — and reports the
difference **and the reason for it, by veto code**.

Three caveats the output states rather than hides:

* **Per symbol, like every other script here.** The engine replays one symbol at a time, so the
  kill switch's drawdown is that symbol's path and the book-cumulative rules (correlated heat,
  the cross-symbol position count) cannot bind. A halt here is a halt on one symbol's equity,
  not on the account's.
* **The spread veto needs a measured profile.** With no profile attached every hour costs the
  same, so the rule is *structurally* unable to fire. That is reported, not glossed: D-048 is
  the lesson that a filter cannot be evaluated against a cost the model does not charge.
* **This is not a verdict on any strategy.** It measures what the risk layer removes. A
  configuration that improves under the gate has improved from *uninvestable toward
  investable*, not from bad to good.

    .venv/Scripts/python.exe scripts/risk_gate_impact.py
    .venv/Scripts/python.exe scripts/risk_gate_impact.py --profile reports/spread_profile.sqlite
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig, run_backtest  # noqa: E402
from core.contracts import Timeframe, utcnow  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from risk.gate import RiskGate  # noqa: E402
from risk.manager import RiskLimits, RiskManager  # noqa: E402
from risk.sizing import RiskBudget, risk_budget_sizing  # noqa: E402
from scripts.market_session import UNIVERSE, load_env, load_market  # noqa: E402
from strategies.carry import CarryStrategy  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402
from validation.scoring import score_candidate  # noqa: E402

#: The variant Phase 4 liked best (D-061): hold the paid side, rebalance monthly.
PARAMS = {"rebalance_days": 21, "min_carry_pips": 0.05}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run one configuration with and without the Phase-5 risk gate.")
    parser.add_argument("--bars", type=int, default=60000)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--execution", default="H4", choices=["D1", "H4", "M15"])
    parser.add_argument("--risk-fraction", type=float, default=0.005)
    parser.add_argument("--sizing", choices=["risk", "fixed"], default="risk",
                        help="what the gate-OFF arm uses. 'risk' is the only sizing that "
                             "changes the trades (D-063); 'fixed' is the flat-lot placeholder")
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--recent-years", type=float, default=5.0)
    parser.add_argument("--profile", default=None,
                        help="spread-profile sqlite. Without one that covers this period the "
                             "spread veto is structurally inert — and the run says so.")
    parser.add_argument("--strategy", choices=["carry", "ma"], default="carry",
                        help="'carry' has stops far too wide for a small risk budget, so its "
                             "entries are refused at the SIZING step and the other vetoes never "
                             "get a chance to speak. 'ma' has ATR-sized stops, which is what "
                             "exercises the rest of the layer.")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()

    if not load_env():
        return 2

    flat, model, bars_by_symbol = load_market(
        preset=args.preset, bars=args.bars, timeframe=Timeframe(args.execution),
        offline=args.offline, **({"profile_path": args.profile} if args.profile else {}))
    if not bars_by_symbol:
        print(f"no cached {args.execution} bars")
        return 1

    signal_bars: dict[str, list] = {}
    if args.execution != "D1" and args.strategy == "carry":
        with OHLCVCache(DEFAULT_CACHE_PATH) as cache:
            signal_bars = {s: cache.read(s, Timeframe.D1) for s in bars_by_symbol}

    def build_strategy(symbol: str):
        if args.strategy == "ma":
            return MaCrossover(symbols=[symbol], timeframe=Timeframe(args.execution))
        return CarryStrategy(model, symbols=[symbol], timeframe=Timeframe.D1, params=PARAMS)

    has_profile = model.spread_lookup is not None
    config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots,
                            exit_on_reverse=True)
    span = max(len(v) for v in bars_by_symbol.values())

    print("=" * 100)
    print("RISK GATE IMPACT — one configuration, with and without the Phase-5 risk layer")
    print("=" * 100)
    label = ("carry (monthly), signal on D1" if args.strategy == "carry"
             else f"ma_crossover, signal on {args.execution}")
    print(f"  {label}, fill on {args.execution}, {len(bars_by_symbol)} pairs, {span} bars")
    print(f"  account {args.balance:,.0f} NZD, risk {args.risk_fraction:.2%}/trade, "
          f"preset {args.preset}")
    print(f"  gate-OFF arm sizes by: {args.sizing}"
          + (f" ({args.lots} lots)" if args.sizing == "fixed" else ""))
    print("  gate-ON arm always sizes by RISK — the gate owns sizing, so a comparison against")
    print("  a FIXED-lot arm changes two things at once and cannot be attributed to the vetoes.")
    if has_profile:
        print("  spread: MEASURED profile attached — the spread veto can fire.")
    else:
        print("  spread: NO profile attached, so every hour costs the same and the "
              "SPREAD veto is")
        print("          STRUCTURALLY INERT here. Pass --profile to give it something to see.")
    print("  per symbol: the halt is that symbol's equity path, not the account's; the")
    print("  book-cumulative rules (correlated heat, cross-symbol count) cannot bind at all.\n")

    arms = {}
    for label, gate_on in (("gate OFF (existing path)", False), ("gate ON", True)):
        trades = []
        vetoes: Counter[str] = Counter()
        checks = 0
        for symbol, bars in bars_by_symbol.items():
            costs = model.symbols[symbol]
            rate = model.fx.convert(1.0, costs.quote_currency)
            budget = RiskBudget(risk_fraction=args.risk_fraction)
            manager = RiskManager(cost_model=model, limits=RiskLimits(), account_rate=rate)
            gate = RiskGate(manager, budget=budget,
                            account_rate_for=lambda ccy, m=model: m.fx.convert(1.0, ccy))
            strategy = build_strategy(symbol)
            result = run_backtest(
                {symbol: bars}, strategy, model, config,
                sizing=None if gate_on or args.sizing == "fixed"
                else risk_budget_sizing(budget, fx=model.fx),
                signal_bars_by_symbol=signal_bars or None,
                gate=gate if gate_on else None,
            )
            trades.extend(result.trades)
            vetoes.update(result.gate_vetoes)
            checks += result.gate_checks
        score = score_candidate(label, trades, args.balance,
                                recent_years=args.recent_years,
                                # **One trial, deliberately.** The two arms are the SAME
                                # configuration under two policies, not independent attempts at
                                # the same question, so there is no selection to correct for. An
                                # earlier version declared two here, which would have deflated a
                                # number that was never a selection in the first place (D-067).
                                n_trials=1)
        arms[label] = (score, vetoes, checks, trades)

    for label, (score, vetoes, checks, trades) in arms.items():
        print("-" * 100)
        print(f"  {label}")
        print(score.report())
        print(f"    entries judged by the gate: {checks}"
              + (f", refused {sum(vetoes.values())}" if checks else " (gate not wired)"))
        if vetoes:
            for code, count in vetoes.most_common():
                print(f"      {count:>5}  {code}")
        print()

    off_score, _, _, off_trades = arms["gate OFF (existing path)"]
    on_score, on_vetoes, _, on_trades = arms["gate ON"]
    print("=" * 100)
    print("  THE DIFFERENCE")
    print(f"    trades    {len(off_trades):>6}  ->  {len(on_trades):<6} "
          f"({len(on_trades) - len(off_trades):+d})")
    print(f"    full net  {off_score.full.net:>10.2f}  ->  {on_score.full.net:<10.2f} "
          f"({on_score.full.net - off_score.full.net:+.2f})")
    print(f"    recent    {off_score.recent.net:>10.2f}  ->  {on_score.recent.net:<10.2f} "
          f"({on_score.recent.net - off_score.recent.net:+.2f})")
    print(f"    full DD   {off_score.full.worst_drawdown:>10.1%}  ->  "
          f"{on_score.full.worst_drawdown:<10.1%} "
          f"({on_score.full.worst_drawdown - off_score.full.worst_drawdown:+.1%})")
    print(f"    passes    {off_score.passes!s:>10}  ->  {on_score.passes!s:<10}")
    if not on_vetoes and arms["gate ON"][2] == 0:
        print("\n  NOTE: the gate judged nothing — check the wiring before reading the rest.")
    print("\n  A smaller, calmer number is not automatically a better one, and a larger one is")
    print("  not automatically a worse one: the gate is removing trades the live system could")
    print("  not have taken. Read the veto breakdown above, not the net alone.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
