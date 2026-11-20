"""Cross-sectional momentum, scored the way every candidate now must be.

**Why this family is worth the run.** Time-series momentum bets each pair on its own merits, so
a market-wide move drives every position and the book is one bet wearing six hats. This ranks the
pairs *against each other* and holds the extremes on both sides, so a market-wide move cancels
and what is left is the dispersion between pairs. That is a different quantity, and it is the
last untested family with a documented basis.

**Executing on D1, deliberately.** Every D1 bar's close is the rollover, so a D1 fill pays the
widest spread of the day — but this family rebalances monthly and holds for months, so it pays
that spread a handful of times a year rather than a handful of times a week. The 21-year history
is worth more here than the cheaper fill.

    .venv/Scripts/python.exe scripts/xsmom_search.py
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
from validation.scoring import score_candidate  # noqa: E402

#: (label, params). The look-back and the book width are the two real levers; the deadband is
#: what stops it trading a ranking of noise.
VARIANTS: tuple[tuple[str, dict], ...] = (
    ("12mo 2v2 monthly", {"lookback": 252, "rebalance_days": 21, "n_long": 2, "n_short": 2}),
    ("12mo 2v2 daily", {"lookback": 252, "rebalance_days": 1, "n_long": 2, "n_short": 2}),
    ("6mo 2v2 monthly", {"lookback": 126, "rebalance_days": 21, "n_long": 2, "n_short": 2}),
    ("3mo 2v2 monthly", {"lookback": 63, "rebalance_days": 21, "n_long": 2, "n_short": 2}),
    ("12mo 1v1 monthly", {"lookback": 252, "rebalance_days": 21, "n_long": 1, "n_short": 1}),
    ("12mo 3v3 monthly", {"lookback": 252, "rebalance_days": 21, "n_long": 3, "n_short": 3}),
    ("12mo 2v2 deadband", {"lookback": 252, "rebalance_days": 21, "n_long": 2, "n_short": 2,
                           "min_spread": 0.02}),
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Cross-sectional momentum, D1 signals.")
    parser.add_argument("--bars", type=int, default=6000)
    parser.add_argument("--balance", type=float, default=5000.0)
    parser.add_argument("--lots", type=float, default=0.01)
    parser.add_argument("--preset", default="ecn_standard")
    parser.add_argument("--execution", default="D1", choices=["D1", "H4", "M15"])
    parser.add_argument("--recent-years", type=float, default=5.0)
    parser.add_argument("--risk-fraction", type=float, default=0.005)
    parser.add_argument("--gate", action="store_true",
                        help="run the Phase-5 risk layer inside the backtest (D-066)")
    args = parser.parse_args()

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
        for symbol in bars_by_symbol:
            rows = cache.read(symbol, Timeframe.D1)
            if rows:
                signal_bars[symbol] = rows

    config = BacktestConfig(initial_balance=args.balance, fixed_lots=args.lots,
                            exit_on_reverse=True)
    span = max(len(v) for v in bars_by_symbol.values())

    print("=" * 104)
    print("CROSS-SECTIONAL MOMENTUM — rank the pairs, long the top, short the bottom")
    print("=" * 104)
    print(f"  {args.preset}, {args.balance:,.0f} NZD, {len(bars_by_symbol)} pairs, "
          f"{span} {args.execution} bars")
    print(f"  ranking on D1, fill on {args.execution}; "
          f"risk {args.risk_fraction:.2%}/trade; gate {'ON' if args.gate else 'off'}")
    print("  windows: full sample AND the recent one — the RECENT one decides\n")

    results = []
    all_vetoes: Counter[str] = Counter()
    for label, params in VARIANTS:
        trades = []
        vetoes: Counter[str] = Counter()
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
            else:
                from risk.sizing import RiskBudget, risk_budget_sizing

                sizing = risk_budget_sizing(RiskBudget(risk_fraction=args.risk_fraction),
                                            fx=model.fx)

            result = run_backtest({symbol: bars}, strategy, model, config,
                                  sizing=sizing, gate=gate,
                                  signal_bars_by_symbol=signal_bars or None)
            trades.extend(result.trades)
            vetoes.update(result.gate_vetoes)

        score = score_candidate(label, trades, args.balance,
                                recent_years=args.recent_years, n_trials=len(VARIANTS))
        results.append(score)
        all_vetoes.update(vetoes)

    for score in results:
        print(score.report())
        print()

    passing = [s for s in results if s.passes]
    if args.gate and all_vetoes:
        print("=" * 104)
        print(f"  RISK GATE refusals: {sum(all_vetoes.values())}")
        for reason, count in all_vetoes.most_common():
            print(f"    {reason}: {count}")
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
