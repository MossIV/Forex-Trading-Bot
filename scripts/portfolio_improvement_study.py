"""Disciplined evaluation of structural strategy improvements under interleaved portfolio risk.

Tests a small, pre-declared set of structural hypotheses — NOT a parameter sweep:
  1. Uncapping trend winners via Donchian(55) + exit_on_reverse (price-only baseline)
  2. Chandelier ATR trailing stop (3xATR) to cut trend giveback / drawdown
  3. Carry-aligned Donchian(55) & MA(12,26) on H4 (with and without trailing stop)
  4. Multi-strategy portfolio: Carry(3ATR) D1->H4 + Donchian(55)+Carry H4

Every variant runs through **time-interleaved multi-symbol replay** (`backtest/portfolio.py`)
with the Phase-5 `RiskGate` ACTIVE so `max_positions`, correlated `heat_exceeded`,
`margin_exceeded`, `spread_too_wide`, `rollover_window`, and the portfolio `kill_switch`
all genuinely bind (closing D-066's open gap).

Every run reports:
  - Both `ecn_standard` (measured NY spread profile) and `ecn_prime` (raw preset spread +
    $3/lot/side commission — never double-charged with the spread-only demo profile).
  - Both the full H4 window (2021-04..2026-10) AND the strict post-2022-04 window so any
    static-swap CarryFilter result is checked without 2021 look-ahead.
  - Two-pass `variance_of_trial_sharpes` so DSR is genuinely deflated (D-067).
  - Duplicate configuration fingerprinting (D-067) and full veto breakdown by reason.

    .venv/Scripts/python.exe scripts/portfolio_improvement_study.py
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig  # noqa: E402
from backtest.portfolio import PortfolioLeg, run_portfolio_backtest  # noqa: E402
from core.contracts import Timeframe  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from risk.gate import RiskGate  # noqa: E402
from risk.manager import RiskLimits, RiskManager  # noqa: E402
from risk.sizing import RiskBudget  # noqa: E402
from scripts.market_session import DEFAULT_PROFILE_PATH, UNIVERSE, load_market  # noqa: E402
from strategies.carry import CarryStrategy  # noqa: E402
from strategies.donchian import DonchianBreakout  # noqa: E402
from strategies.filters import CarryFilter, FilteredStrategy  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402
from validation.scoring import score_candidate, variance_of_trial_sharpes  # noqa: E402


def _make_gate(model, risk_fraction: float, *, max_positions: int = 4,
               max_heat: float = 0.02, max_per_sym: int = 1) -> RiskGate:
    limits = RiskLimits(
        max_positions=max_positions,
        max_heat_fraction=max_heat,
        max_positions_per_symbol=max_per_sym,
    )
    return RiskGate(
        RiskManager(cost_model=model, limits=limits),
        budget=RiskBudget(risk_fraction=risk_fraction),
        account_rate_for=lambda ccy, m=model: m.fx.convert(1.0, ccy),
    )


def _fingerprint(trades: list) -> tuple:
    return tuple(sorted(
        (t.symbol, t.entry_time, t.direction.value, round(t.net, 6)) for t in trades
    ))


def run_suite(
    title: str,
    model,
    h4_bars: dict,
    d1_bars: dict,
    balance: float,
    risk_fraction: float,
) -> None:
    print("=" * 100)
    print(f"{title}  |  preset={model.preset.name}  balance={balance:,.0f} NZD  risk={risk_fraction:.2%}")
    print("=" * 100)

    # Pre-declared structural variants (8 total, including 2 baselines)
    def build_variants():
        return [
            (
                "B1: ma(12,26) H4 [baseline]",
                [PortfolioLeg(s, MaCrossover(symbols=[s], timeframe=Timeframe.H4), h4_bars[s])
                 for s in UNIVERSE if s in h4_bars],
                BacktestConfig(initial_balance=balance),
            ),
            (
                "B2: carry(3ATR) D1->H4 [baseline]",
                [PortfolioLeg(
                    s,
                    CarryStrategy(model, symbols=[s], timeframe=Timeframe.D1,
                                  params={"rebalance_days": 21, "min_carry_pips": 0.05, "stop_atr": 3.0}),
                    h4_bars[s],
                    signal_bars=d1_bars[s],
                ) for s in UNIVERSE if s in h4_bars and s in d1_bars],
                BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            ),
            (
                "V1: donchian(55) H4 [price-only, rev]",
                [PortfolioLeg(s, DonchianBreakout(symbols=[s], timeframe=Timeframe.H4), h4_bars[s])
                 for s in UNIVERSE if s in h4_bars],
                BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            ),
            (
                "V2: donchian(55) H4 + trail(3ATR) [price-only]",
                [PortfolioLeg(s, DonchianBreakout(symbols=[s], timeframe=Timeframe.H4), h4_bars[s])
                 for s in UNIVERSE if s in h4_bars],
                BacktestConfig(initial_balance=balance, exit_on_reverse=True,
                               trailing_stop_atr=3.0, trailing_atr_period=14),
            ),
            (
                "V3: donchian(55)+carry H4 [rev]",
                [PortfolioLeg(
                    s,
                    FilteredStrategy(DonchianBreakout(symbols=[s], timeframe=Timeframe.H4),
                                     [CarryFilter(model)]),
                    h4_bars[s],
                ) for s in UNIVERSE if s in h4_bars],
                BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            ),
            (
                "V4: donchian(55)+carry H4 + trail(3ATR)",
                [PortfolioLeg(
                    s,
                    FilteredStrategy(DonchianBreakout(symbols=[s], timeframe=Timeframe.H4),
                                     [CarryFilter(model)]),
                    h4_bars[s],
                ) for s in UNIVERSE if s in h4_bars],
                BacktestConfig(initial_balance=balance, exit_on_reverse=True,
                               trailing_stop_atr=3.0, trailing_atr_period=14),
            ),
            (
                "V5: ma(12,26)+carry H4 + trail(3ATR)",
                [PortfolioLeg(
                    s,
                    FilteredStrategy(
                        MaCrossover(symbols=[s], timeframe=Timeframe.H4,
                                    params={"atr_target_multiple": 12.0}),
                        [CarryFilter(model)],
                    ),
                    h4_bars[s],
                ) for s in UNIVERSE if s in h4_bars],
                BacktestConfig(initial_balance=balance, exit_on_reverse=True,
                               trailing_stop_atr=3.0, trailing_atr_period=14),
            ),
            (
                "V6: PORTFOLIO carry(3ATR) + donchian+carry(trail 3ATR)",
                [PortfolioLeg(
                    s,
                    CarryStrategy(model, symbols=[s], timeframe=Timeframe.D1,
                                  params={"rebalance_days": 21, "min_carry_pips": 0.05, "stop_atr": 3.0}),
                    h4_bars[s],
                    signal_bars=d1_bars[s],
                    leg_id=f"carry:{s}",
                    config=BacktestConfig(initial_balance=balance, exit_on_reverse=True),
                ) for s in UNIVERSE if s in h4_bars and s in d1_bars]
                + [PortfolioLeg(
                    s,
                    FilteredStrategy(DonchianBreakout(symbols=[s], timeframe=Timeframe.H4),
                                     [CarryFilter(model)]),
                    h4_bars[s],
                    leg_id=f"donchian:{s}",
                    config=BacktestConfig(initial_balance=balance, exit_on_reverse=True,
                                          trailing_stop_atr=3.0, trailing_atr_period=14),
                ) for s in UNIVERSE if s in h4_bars],
                BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            ),
        ]

    variants = build_variants()
    runs = []
    for label, legs, cfg in variants:
        # Portfolio leg V6 holds up to 2 legs per symbol (1 carry + 1 breakout), capped at 6 total
        is_portfolio = label.startswith("V6:")
        gate = _make_gate(
            model,
            risk_fraction,
            max_positions=6 if is_portfolio else 4,
            max_heat=0.02,
            max_per_sym=2 if is_portfolio else 1,
        )
        res = run_portfolio_backtest(legs, model, cfg, gate=gate)
        runs.append((label, res))

    # Duplicate check (D-067)
    grouped: dict[tuple, list[str]] = {}
    for label, res in runs:
        grouped.setdefault(_fingerprint(res.trades), []).append(label)
    duplicates = [labels for labels in grouped.values() if len(labels) > 1]
    if duplicates:
        print("  DUPLICATE CONFIGURATIONS:")
        for labels in duplicates:
            print(f"    {' == '.join(labels)}")

    # Two-pass variance for genuine DSR deflation (D-067)
    first_pass = [
        score_candidate(label, res.trades, balance, recent_years=5.0, n_trials=len(runs))
        for label, res in runs
    ]
    trial_var = variance_of_trial_sharpes(first_pass)
    print(f"  n_trials={len(runs)}  trial_variance={trial_var:.5f}  (non-zero => deflation LIVE)\n")

    passing = []
    for label, res in runs:
        score = score_candidate(label, res.trades, balance, recent_years=5.0,
                                n_trials=len(runs), variance_of_sharpe=trial_var)
        gross = sum(t.gross for t in res.trades)
        spr = sum(t.spread for t in res.trades)
        comm = sum(t.commission for t in res.trades)
        swap = sum(t.swap for t in res.trades)
        exits = Counter(t.exit_reason for t in res.trades)
        print(score.report())
        print(f"    breakdown: gross={gross:+.1f}  spread={spr:.1f}  comm={comm:.1f}  "
              f"swap={swap:+.1f}  exits={dict(exits)}")
        print(f"    gate: {res.gate_checks} checks, {sum(res.gate_vetoes.values())} vetoes "
              f"{dict(res.gate_vetoes)}")
        print()
        if score.passes:
            passing.append(score)

    print(f"  SUMMARY: {len(passing)} of {len(runs)} PASS all 5 gates.")
    print()


def main() -> int:
    parser = argparse.ArgumentParser(description="Interleaved portfolio improvement study.")
    parser.add_argument("--balance", type=float, default=15000.0)
    parser.add_argument("--risk-fraction", type=float, default=0.005)
    args = parser.parse_args()

    profile = DEFAULT_PROFILE_PATH
    if not Path(profile).exists():
        local_prof = Path(__file__).resolve().parent.parent / "reports" / "spread_profile.sqlite"
        profile = str(local_prof) if local_prof.exists() else None

    _, model_std, h4_bars = load_market(
        preset="ecn_standard", profile_path=profile, bars=60000,
        offline=True, timeframe=Timeframe.H4,
    )
    # ECN Prime: use flat preset raw spreads + $3/lot/side commission (do NOT attach the
    # spread-only demo's MeasuredSpreadLookup on top of Prime commission — that double-charges).
    model_prm_flat, _, _ = load_market(
        preset="ecn_prime", profile_path=None, bars=60000,
        offline=True, quiet=True, timeframe=Timeframe.H4,
    )
    with OHLCVCache(DEFAULT_CACHE_PATH) as cache:
        d1_bars = {s: cache.read(s, Timeframe.D1) for s in UNIVERSE}

    cutoff_2022 = datetime(2022, 4, 1, tzinfo=timezone.utc)
    h4_post22 = {s: [b for b in bs if b.timestamp >= cutoff_2022] for s, bs in h4_bars.items()}

    # 1. Full H4 window (2021-04..2026-10) on ECN Standard (measured) and ECN Prime (assumed raw)
    run_suite("FULL H4 WINDOW (2021-04..2026-10) — ECN Standard (measured spreads)",
              model_std, h4_bars, d1_bars, args.balance, args.risk_fraction)
    run_suite("FULL H4 WINDOW (2021-04..2026-10) — ECN Prime (assumed raw spreads + $3/side)",
              model_prm_flat, h4_bars, d1_bars, args.balance, args.risk_fraction)

    # 2. Strict post-2022-04 window (removes 2021 static-swap look-ahead)
    run_suite("STRICT POST-2022-04 WINDOW (no 2021 swap look-ahead) — ECN Standard",
              model_std, h4_post22, d1_bars, args.balance, args.risk_fraction)
    run_suite("STRICT POST-2022-04 WINDOW (no 2021 swap look-ahead) — ECN Prime",
              model_prm_flat, h4_post22, d1_bars, args.balance, args.risk_fraction)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
