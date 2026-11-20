"""Carry, scored the way D-058 says every candidate must now be.

**Two things this does differently from the previous searches**, both lessons already paid for:

1. **It reports two windows and the recent one decides.** Whole-sample figures misled twice
   (D-050's era-dependent sign, D-056's withdrawn result), and both times the split was what
   exposed it. A candidate profitable historically and losing recently is rejected, and the
   report says so in those words.
2. **It executes on H4, not D1.** Every D1 bar's stamp is at NY hour 17 — the rollover — so a
   D1 fill pays the worst spread of the day. D-059 measured that as ~3% of total P&L with the
   costs finally correct; small, but free.

**The signal is the broker's own swap schedule**, not an interest-rate feed. On this account it
is a textbook carry basket: short JPY and CAD, long EUR.

**What would falsify this.** Carry is a documented factor whose failure mode is a crash — a
basket earning a little each day and losing a great deal when the funding currency rallies. So
the shape to watch for is *positive median month, negative mean, brutal worst drawdown*. If the
harness reports a majority of months positive but a drawdown beyond the halt, that is the
family behaving exactly as the literature says it does, and it is still not tradeable.

    .venv/Scripts/python.exe scripts/carry_search.py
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
from scripts.market_session import UNIVERSE, load_env, load_market  # noqa: E402
from strategies.carry import CarryStrategy  # noqa: E402
from validation.metrics import sharpe_ratio  # noqa: E402
from validation.scoring import score_candidate, variance_of_trial_sharpes  # noqa: E402

#: (label, params). The deadband is the main lever: below it, a pair that pays a hundredth of a
#: pip is a spread paid for nothing.
VARIANTS: tuple[tuple[str, dict], ...] = (
    ("carry, monthly", {"rebalance_days": 21, "min_carry_pips": 0.05}),
    ("carry, daily", {"rebalance_days": 1, "min_carry_pips": 0.05}),
    ("carry, no deadband", {"rebalance_days": 21, "min_carry_pips": 0.0}),
    ("carry, deadband 0.5", {"rebalance_days": 21, "min_carry_pips": 0.5}),
    ("carry, tight stop", {"rebalance_days": 21, "min_carry_pips": 0.05, "stop_atr": 3.0}),
    ("carry, wide stop", {"rebalance_days": 21, "min_carry_pips": 0.05, "stop_atr": 10.0}),
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Carry on D1 signals, executed on H4.")
    parser.add_argument("--bars", type=int, default=60000)
    parser.add_argument("--balance", type=float, default=1700.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--execution", default="H4", choices=["D1", "H4", "M15"])
    parser.add_argument("--recent-years", type=float, default=5.0)
    parser.add_argument("--sizing", choices=["fixed", "risk"], default="fixed",
                        help="'fixed' is the flat-lot placeholder (the trades do not depend on "
                             "equity, so a smaller lot is a RESCALING, not new evidence); "
                             "'risk' sizes each position to a fixed fraction of equity")
    parser.add_argument("--risk-fraction", type=float, default=0.005,
                        help="fraction of equity risked per trade when --sizing risk")
    parser.add_argument("--gate", action="store_true",
                        help="run the Phase-5 risk layer INSIDE the backtest (D-066): the "
                             "halts, margin ceiling, spread rule and R-4.4 windows, which "
                             "otherwise are described but not in force. NOTE it also OWNS "
                             "SIZING, so compare arms with --sizing risk in both or the "
                             "difference attributes to neither (D-066)")
    args = parser.parse_args()

    if not load_env():
        return 2
    _, model, bars_by_symbol = load_market(preset=args.preset, bars=args.bars,
                                           timeframe=Timeframe(args.execution))
    if not bars_by_symbol:
        print(f"no cached {args.execution} bars")
        return 1

    # D1 signals drive the strategy; H4 bars carry the fills.
    signal_bars: dict[str, list] = {}
    if args.execution != "D1":
        with OHLCVCache(DEFAULT_CACHE_PATH) as cache:
            signal_bars = {s: cache.read(s, Timeframe.D1) for s in bars_by_symbol}

    config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots,
                            exit_on_reverse=True)
    sizing = None
    if args.sizing == "risk":
        from risk.sizing import RiskBudget, risk_budget_sizing

        sizing = risk_budget_sizing(RiskBudget(risk_fraction=args.risk_fraction),
                                    fx=model.fx)
    span = max(len(v) for v in bars_by_symbol.values())

    print("=" * 100)
    print("CARRY — hold the paid side, signal on D1, fill on " + args.execution)
    print("=" * 100)
    print(f"  {args.preset}, {args.lots} lots, {len(bars_by_symbol)} pairs, "
          f"{span} {args.execution} bars")
    print(f"  measured spreads (the store now reads), R-4.4 NOT applied to D1 entries")
    print(f"  windows: full sample AND the last {args.recent_years:g} years — "
          f"the RECENT one decides\n")

    runs: list[tuple[str, list]] = []
    all_vetoes: Counter[str] = Counter()
    all_checks = 0
    for label, params in VARIANTS:
        trades = []
        vetoes: Counter[str] = Counter()
        checks = 0
        for symbol, bars in bars_by_symbol.items():
            strategy = CarryStrategy(model, symbols=[symbol], timeframe=Timeframe.D1,
                                     params=params)
            gate = None
            if args.gate:
                # The gate owns sizing as well as the vetoes — a gate-off arm sized by
                # something else would change two things at once (D-066).
                from risk.gate import RiskGate
                from risk.manager import RiskLimits, RiskManager
                from risk.sizing import RiskBudget

                rate = model.fx.convert(1.0, model.symbols[symbol].quote_currency)
                gate = RiskGate(
                    RiskManager(cost_model=model, limits=RiskLimits(), account_rate=rate),
                    budget=RiskBudget(risk_fraction=args.risk_fraction),
                    account_rate_for=lambda ccy, m=model: m.fx.convert(1.0, ccy),
                )
            result = run_backtest({symbol: bars}, strategy, model, config,
                                  sizing=None if args.gate else sizing,
                                  signal_bars_by_symbol=signal_bars or None,
                                  gate=gate)
            trades.extend(result.trades)
            vetoes.update(result.gate_vetoes)
            checks += result.gate_checks

        runs.append((label, trades))
        if args.gate:
            all_vetoes.update(vetoes)
            all_checks += checks

    # **Report duplicate configurations explicitly**, because a lever that changed nothing is a
    # finding rather than a footnote — and two variants with byte-identical trades make the
    # winner's rank degenerate in any selection statistic. Measured on this family: the
    # `min_carry_pips` deadband rejects nothing, so "carry, monthly" and "carry, no deadband"
    # are the same configuration (see the analysis logs beside D-061/D-067).
    def fingerprint(trades: list) -> tuple:
        return tuple(sorted((t.symbol, t.entry_time, t.direction.value, round(t.net, 6))
                            for t in trades))

    grouped: dict[tuple, list[str]] = {}
    for label, trades in runs:
        grouped.setdefault(fingerprint(trades), []).append(label)
    duplicates = [labels for labels in grouped.values() if len(labels) > 1]

    # **Two passes: the deflation needs a number the first pass cannot know.** `E[max SR]` is
    # proportional to sqrt(Var(SR_trials)), so declaring trials without the variance corrects for
    # nothing (D-067). Score once to learn the dispersion across the variants, then re-score with
    # it — and say which figure the report is showing.
    trial_variance = variance_of_trial_sharpes([
        score_candidate(label, trades, args.balance, recent_years=args.recent_years,
                        n_trials=len(VARIANTS))
        for label, trades in runs])
    results = [
        score_candidate(label, trades, args.balance, recent_years=args.recent_years,
                        n_trials=len(VARIANTS), variance_of_sharpe=trial_variance)
        for label, trades in runs]
    print(f"  trial variance of the deciding-window Sharpes: {trial_variance:.5f} "
          f"(0 would make the deflation inert)")
    if duplicates:
        print("  DUPLICATE CONFIGURATIONS — identical trades, so the lever did nothing:")
        for labels in duplicates:
            print(f"    {' == '.join(labels)}")
    print()

    for score in results:
        print(score.report())
        print()

    passing = [s for s in results if s.passes]
    if args.gate and all_checks:
        print("=" * 100)
        print(f"  RISK GATE: {all_checks} entries judged, {sum(all_vetoes.values())} refused")
        for reason, count in all_vetoes.most_common():
            print(f"    {reason}: {count}")
        print("  (the halt is per symbol and reduce-only, and the book-cumulative rules")
        print("   cannot bind because the engine replays one symbol at a time — D-066)")
    print("=" * 100)
    if passing:
        print(f"  {len(passing)} of {len(results)} PASS on the deciding window:")
        for score in passing:
            print(f"    {score.label}: recent net {score.recent.net:+.2f}, "
                  f"months+ {score.recent.periods_positive}/{score.recent.periods}, "
                  f"DSR {score.recent.deflated_sharpe:.3f}")
    else:
        print(f"  NO VARIANT PASSES the deciding window. {len(results)} tried.")
        print("  Remember what a carry failure looks like: positive in most months and still")
        print("  rejected, because one crash outweighs the drip. Check the DD column.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
