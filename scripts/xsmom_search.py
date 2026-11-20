"""Cross-sectional momentum, scored the way every candidate now must be.

**Why this family is worth the run.** Time-series momentum bets each pair on its own merits, so
a market-wide move drives every position and the book is one bet wearing six hats. This ranks the
pairs *against each other* and holds the extremes on both sides, so a market-wide move cancels
and what is left is the dispersion between pairs. That is a different quantity, and it is the
last untested family with a documented basis.

**Executing on H4 by default, and refusing the D1 combination when the gate is on.** Every D1
bar's close *is* the rollover (NY 17:00), so a D1 fill pays the widest spread of the day — and
`R-4.4` forbids sending an order inside that window, which means the risk layer refuses
essentially every D1 entry. Worse, the window is a fixed 21:00 UTC while the stamp moves with US
DST, so admitting "D1" entries admits them **only in the months New York is on EDT** — a seasonal
selection on the sample, not a risk rule. Signals still come from D1 (the ranking is a slow
quantity and D1 reaches back to 2005); the *fills* move to H4. That is the same decoupling the
carry work uses, and for the same reason.

**Two arms are only comparable at the same sizing.** The gate owns sizing, so a gate-on run
against a fixed-lot gate-off run changes two things at once — the confounded comparison D-066
caught and kept. To compare policies, run both with `--sizing risk`.

**The account-size feasibility gate runs FIRST**, before any statistic: a stop the account cannot
express at the minimum lot is refused by the sizer, and no amount of Sharpe analysis fixes
arithmetic. The header prints the implied size per pair at 1,700 / 3,400 / the chosen balance.

    .venv/Scripts/python.exe scripts/xsmom_search.py
    .venv/Scripts/python.exe scripts/xsmom_search.py --gate --execution H4 --balance 25000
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
from strategies.cross_sectional import CrossSectionalMomentum  # noqa: E402
from strategies.indicators import atr  # noqa: E402
from validation.scoring import score_candidate, variance_of_trial_sharpes  # noqa: E402

from risk.sizing import RiskBudget  # noqa: E402

#: The broker's minimum lot, taken from the sizing layer rather than written again here. A stop
#: the account cannot express at this size is REFUSED by the sizer (R-10.15), so the equity at
#: which it becomes expressible is a property of the account, not of the run.
MIN_LOTS = RiskBudget().min_lots

#: (label, params). The look-back and the book width are the two real levers; the dispersion
#: floor is a floor on how far apart the extremes must be (it does NOT detect "no trend").
#:
#: **`21d`, not "monthly"**: the schedule is every 21 CALENDAR days anchored to the trading day
#: (D-067), and a month averages 30.4 — the earlier label said monthly and the rule was neither
#: monthly nor anchored.
VARIANTS: tuple[tuple[str, dict], ...] = (
    ("12mo 2v2 21d", {"lookback": 252, "rebalance_days": 21, "n_long": 2, "n_short": 2}),
    ("12mo 2v2 daily", {"lookback": 252, "rebalance_days": 1, "n_long": 2, "n_short": 2}),
    ("6mo 2v2 21d", {"lookback": 126, "rebalance_days": 21, "n_long": 2, "n_short": 2}),
    ("3mo 2v2 21d", {"lookback": 63, "rebalance_days": 21, "n_long": 2, "n_short": 2}),
    ("12mo 1v1 21d", {"lookback": 252, "rebalance_days": 21, "n_long": 1, "n_short": 1}),
    ("12mo 3v3 21d", {"lookback": 252, "rebalance_days": 21, "n_long": 3, "n_short": 3}),
    ("12mo 2v2 21d disp 2%", {"lookback": 252, "rebalance_days": 21, "n_long": 2, "n_short": 2,
                              "min_dispersion": 0.02}),
)

#: The sizes the project actually contemplates (D-013). Printed so the feasibility verdict is
#: about the account, not about whatever balance the run happens to use.
REFERENCE_BALANCES = ((1_700.0, "paper"), (3_400.0, "live"))


def stop_arithmetic(model, signal_bars: dict, params: dict, balance: float,
                    risk_fraction: float) -> list[tuple]:
    """Per-pair: ATR, the stop the strategy would use, and the size it implies.

    ``loss per lot = stop_distance x base_units_per_lot x account_rate``, and the implied size is
    ``balance x risk_fraction / loss_per_lot``. Below the broker's 0.01-lot minimum the sizer
    **refuses** rather than rounding up (R-10.15), so this is a selection gate, not a footnote.
    """
    atr_period = params.get("atr_period", 20)
    stop_atr = params.get("stop_atr", 6.0)
    target_atr = params.get("target_atr", 18.0)
    cap_fraction = params.get("max_distance_fraction", 0.5)

    rows: list[tuple] = []
    for symbol, bars in sorted(signal_bars.items()):
        if symbol not in model.symbols or len(bars) < atr_period + 2:
            continue
        costs = model.symbols[symbol]
        rate = model.fx.convert(1.0, costs.quote_currency)
        window = bars[-(atr_period + 1):]
        value = atr([b.high for b in window], [b.low for b in window],
                    [b.close for b in window], atr_period)[-1]
        if not value or value <= 0:
            continue
        price = bars[-1].close
        longest = target_atr * value
        scale = min(1.0, (cap_fraction * price) / longest) if longest > 0 else 1.0
        distance = stop_atr * value * scale
        loss_per_lot = distance * costs.base_units_per_lot * rate
        implied = (balance * risk_fraction / loss_per_lot) if loss_per_lot > 0 else 0.0
        rows.append((symbol, value / costs.pip_size, distance / costs.pip_size,
                     loss_per_lot, implied))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Cross-sectional momentum: D1 signals, "
                                                 "fill on the chosen execution timeframe.")
    parser.add_argument("--bars", type=int, default=6000)
    parser.add_argument("--balance", type=float, default=3400.0,
                        help="default is D-013's LIVE size. The paper size is 1,700, and a "
                             "fixed-lot run ignores equity entirely, so its drawdown is a "
                             "function of this number (D-063)")
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--execution", default=None, choices=["D1", "H4", "M15"],
                        help="default: H4 with --gate, D1 without. D1 + --gate is refused — see "
                             "the module docstring")
    parser.add_argument("--sizing", choices=["risk", "fixed"], default="risk",
                        help="the gate-off arm's sizing. Use 'risk' in BOTH arms when comparing "
                             "policies, or two things change at once (D-066)")
    parser.add_argument("--recent-years", type=float, default=5.0)
    parser.add_argument("--risk-fraction", type=float, default=0.005)
    parser.add_argument("--gate", action="store_true",
                        help="run the Phase-5 risk layer inside the backtest (D-066)")
    args = parser.parse_args()

    if args.execution is None:
        args.execution = "H4" if args.gate else "D1"
    if args.gate and args.execution == "D1":
        print("REFUSING: --gate with a D1 execution.")
        print("  Every D1 bar is stamped at NY 17:00 — the rollover — so R-4.4 refuses essentially")
        print("  every D1 entry, and because the window is fixed in UTC while the stamp moves, it")
        print("  refuses them only in the months New York is on EDT. That seasons the sample")
        print("  without measuring the strategy. Use --execution H4 (signals stay D1), or drop")
        print("  --gate to measure the ungated path.")
        return 2

    if not load_env():
        return 2
    _, model, bars_by_symbol = load_market(preset=args.preset, bars=args.bars,
                                           timeframe=Timeframe(args.execution))
    if not bars_by_symbol:
        print(f"no cached {args.execution} bars")
        return 1

    # The signal series is always D1 — the ranking is a slow quantity, and D1 reaches back to
    # 2005 where H4 only reaches 2021.
    signal_bars: dict[str, list] = {}
    with OHLCVCache(DEFAULT_CACHE_PATH) as cache:
        for symbol in UNIVERSE:
            rows = cache.read(symbol, Timeframe.D1)
            if rows:
                signal_bars[symbol] = rows
    if not signal_bars:
        print("no cached D1 bars: the ranking has nothing to read. Run "
              "scripts/fetch_broker_history.py first.")
        return 1

    config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots,
                            exit_on_reverse=True)
    span = max(len(v) for v in bars_by_symbol.values())

    print("=" * 104)
    print("CROSS-SECTIONAL MOMENTUM — rank the pairs, long the top, short the bottom")
    print("=" * 104)
    print(f"  {args.preset}, {args.balance:,.0f} NZD, {len(bars_by_symbol)} pairs, "
          f"{span} {args.execution} bars")
    print(f"  ranking on D1, fill on {args.execution}; risk {args.risk_fraction:.2%}/trade; "
          f"gate {'ON' if args.gate else 'off'}")
    print(f"  sizing: {'gate owns it (risk-based)' if args.gate else args.sizing}"
          + (f" ({args.lots} lots)" if not args.gate and args.sizing == "fixed" else ""))
    if args.gate:
        print("  to compare arms, re-run WITHOUT --gate and --sizing risk: otherwise the sizing")
        print("  regime changes as well as the vetoes, and the difference attributes to neither.")
    print("  windows: full sample AND the recent one — the RECENT one decides")
    print(f"  deflation: {len(VARIANTS)} trials declared, with the variance of their Sharpes")

    print("\n  ACCOUNT-SIZE FEASIBILITY (run before any statistic — R-10.15)")
    print(f"    {'pair':<9}{'ATR':>7}{'stop':>7}{'loss/lot':>11}"
          f"{'needs equity':>14}   implied size at")
    header = "".join(f"{label:>14}" for _, label in REFERENCE_BALANCES)
    print(f"    {'':<9}{'pips':>7}{'pips':>7}{'NZD':>11}{'at ' + f'{args.risk_fraction:.1%}':>14}"
          f"  {header}{'this run':>14}")
    rows = stop_arithmetic(model, signal_bars, VARIANTS[0][1], args.balance, args.risk_fraction)
    requirements: list[tuple[float, str]] = []
    for symbol, atr_pips, stop_pips, loss_per_lot, implied in rows:
        # The equity at which the MINIMUM lot fits inside the risk band. This is the number that
        # says what account the strategy needs; the implied-size columns say what the balance in
        # this run happens to support. Conflating the two is how "expressible at 25,000" gets
        # written down when the requirement is 18,500 (D-068).
        needs = MIN_LOTS * loss_per_lot / args.risk_fraction
        requirements.append((needs, symbol))
        cells = ""
        for reference, _ in REFERENCE_BALANCES:
            raw = reference * args.risk_fraction / loss_per_lot
            cells += f"{'REFUSED' if raw < MIN_LOTS else f'{raw:.2f}':>14}"
        mine = f"{'REFUSED' if implied < MIN_LOTS else f'{implied:.2f}':>14}"
        print(f"    {symbol:<9}{atr_pips:>7.0f}{stop_pips:>7.0f}{loss_per_lot:>11,.0f}"
              f"{needs:>14,.0f}  {cells}{mine}")
    binding_needs, binding_symbol = max(requirements)
    print(f"    -> the binding pair is {binding_symbol}: at {args.risk_fraction:.1%} risk the "
          f"minimum {MIN_LOTS:g} lots needs an account of {binding_needs:,.0f} NZD")
    print(f"       (a wider risk allowance scales it down: "
          f"{binding_needs * args.risk_fraction / 0.01:,.0f} NZD at 1.0% risk, the top of the "
          f"permitted band)")
    refused_here = sum(1 for *_, implied in rows if implied < MIN_LOTS)
    if refused_here and not args.gate and args.sizing == "fixed":
        print(f"    NOTE: {refused_here} of {len(rows)} pairs cannot be sized on this balance at "
              f"{args.risk_fraction:.2%} risk under")
        print(f"    the risk band. This run uses fixed {args.lots} lots, which ignores equity "
              f"entirely, so the")
        print(f"    sizes transfer to nothing and the drawdown below is a function of the balance "
              f"rather than")
        print(f"    of a risk decision (D-063).")

    runs: list[tuple[str, list]] = []
    all_vetoes: Counter[str] = Counter()
    all_checks = 0
    for label, params in VARIANTS:
        trades = []
        vetoes: Counter[str] = Counter()
        checks = 0
        for symbol, bars in bars_by_symbol.items():
            # A fresh strategy per symbol: the ranking is read from the shared snapshot, so
            # there is no per-symbol state to leak between them.
            strategy = CrossSectionalMomentum(signal_bars, symbols=[symbol],
                                              timeframe=Timeframe.D1, params=params)
            gate = None
            sizing = None
            if args.gate:
                from risk.gate import RiskGate
                from risk.manager import RiskLimits, RiskManager
                from risk.sizing import RiskBudget

                costs = model.symbols[symbol]
                rate = model.fx.convert(1.0, costs.quote_currency)
                gate = RiskGate(
                    RiskManager(cost_model=model, limits=RiskLimits(), account_rate=rate),
                    budget=RiskBudget(risk_fraction=args.risk_fraction),
                    account_rate_for=lambda ccy, m=model: m.fx.convert(1.0, ccy),
                )
            elif args.sizing == "risk":
                from risk.sizing import RiskBudget, risk_budget_sizing

                sizing = risk_budget_sizing(RiskBudget(risk_fraction=args.risk_fraction),
                                            fx=model.fx)

            result = run_backtest({symbol: bars}, strategy, model, config,
                                  sizing=sizing, gate=gate,
                                  signal_bars_by_symbol=signal_bars or None)
            trades.extend(result.trades)
            vetoes.update(result.gate_vetoes)
            checks += result.gate_checks

        runs.append((label, trades))
        if args.gate:
            all_vetoes.update(vetoes)
            all_checks += checks

    # **Report duplicate configurations explicitly.** Two variants producing byte-identical
    # trades are the same column twice in any selection statistic, which makes the winner's rank
    # degenerate — and the damage is invisible. So "this lever changed nothing" is a finding,
    # not a footnote (the D-050 lesson about a filter that rejected nothing).
    def fingerprint(trades: list) -> tuple:
        return tuple(sorted((t.symbol, t.entry_time, t.direction.value, round(t.net, 6))
                            for t in trades))

    grouped: dict[tuple, list[str]] = {}
    for label, trades in runs:
        grouped.setdefault(fingerprint(trades), []).append(label)
    duplicates = [labels for labels in grouped.values() if len(labels) > 1]

    # **Two passes, because the deflation needs a number the first pass cannot know.** The
    # benchmark is proportional to sqrt(Var(SR_trials)), so declaring trials without the variance
    # corrects for nothing at all (D-067). Score once to learn the dispersion, then re-score with
    # it — and the run says which figure it used.
    trial_variance = variance_of_trial_sharpes([
        score_candidate(label, trades, args.balance, recent_years=args.recent_years,
                        n_trials=len(VARIANTS))
        for label, trades in runs])
    results = [
        score_candidate(label, trades, args.balance, recent_years=args.recent_years,
                        n_trials=len(VARIANTS), variance_of_sharpe=trial_variance)
        for label, trades in runs]
    print(f"\n  trial variance of the deciding-window Sharpes: {trial_variance:.5f} "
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
        print("=" * 104)
        print(f"  RISK GATE: {all_checks} entries judged, {sum(all_vetoes.values())} refused")
        for reason, count in all_vetoes.most_common():
            print(f"    {reason}: {count}")
        print("  (the halt is per symbol and reduce-only, and the book-cumulative rules")
        print("   cannot bind because the engine replays one symbol at a time — D-066)")
    print("=" * 104)
    if passing:
        print(f"  {len(passing)} of {len(results)} PASS:")
        for score in passing:
            print(f"    {score.label}: {score.economics.annual_return:+.2%}/yr on "
                  f"{score.economics.capital:,.0f}")
    else:
        print(f"  NO VARIANT PASSES. {len(results)} tried.")
        print("  A cross-sectional book's edge is the DISPERSION between pairs, so a failure")
        print("  here says the pairs do not diverge predictably — not that they do not diverge.")
    print(f"\ngenerated {utcnow():%Y-%m-%d %H:%M:%S} UTC")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
