"""Cross-asset macro + FX portfolio study under interleaved RiskGate & D-070 EconomicsPolicy.

Tests our four existing strategy families (``tsmom``, ``donchian``, ``ma_crossover``, ``carry``)
plus a multi-family portfolio on a genuinely diversified cross-asset universe using BlackBull's
own broker H4/D1 bars, real symbol records (including percentage swaps and per-symbol minimum
lots), Friday-close measured spreads (conservative), and measured empirical cross-asset
correlations inside ``RiskManager``.

Runs three disciplined suites:
  Suite 1 — 3,400 NZD Live Retail Basis (D-013), 0.5% risk:
      Universe A (7 sleeves ALL expressible at 3,400 NZD on H4 @ 0.5%):
        SPX500, WTI, EURUSD, USDJPY, AUDJPY, EURGBP, USDCAD
      Window: strict common cross-asset window (2023-05-15 .. common end, ~3.4y).
  Suite 2 — 15,000 NZD Basis (matching D-069), 0.5% risk, Universe A (common window).
      Allows D1-stop strategies (tsmom, carry) to express across the full 7-sleeve book.
  Suite 3 — 30,000 NZD Full Macro Cross-Asset Basis, 0.5% risk:
      Universe B (9 sleeves, adding XAUUSD [needs 25.5k] + NAS100 [needs 14.6k] + USDCHF):
        SPX500, NAS100, XAUUSD, WTI, EURUSD, USDJPY, AUDJPY, USDCHF, EURGBP
      Window: strict common cross-asset window (2023-05-15 .. common end, ~3.4y).

Every suite uses:
  - Time-interleaved replay (``backtest/portfolio.py``) with Phase-5 ``RiskGate`` ON.
  - Measured empirical cross-asset correlations (|r| >= 0.25) so correlated heat binds honestly.
  - Two-pass ``variance_of_trial_sharpes`` so DSR deflation is LIVE (D-067).
  - Updated D-070 ``EconomicsPolicy()`` (DD-matched 5.07%/yr hurdle at 10% DD), with 10%/15%
    halts and DSR >= 0.95 intact.
  - Duplicate configuration fingerprinting, veto breakdown, and per-symbol P&L attribution.

    .venv/Scripts/python.exe scripts/cross_asset_study.py
"""
from __future__ import annotations

import argparse
import math
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backtest.engine import BacktestConfig  # noqa: E402
from backtest.portfolio import PortfolioLeg, run_portfolio_backtest  # noqa: E402
from core.contracts import Candle, Timeframe  # noqa: E402
from costs.measured_spread import MeasuredSpreadLookup  # noqa: E402
from costs.model import CostModel, FxRates  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from data.symbol_cache import DEFAULT_SYMBOL_CACHE_PATH, SymbolRecordCache  # noqa: E402
from risk.gate import RiskGate  # noqa: E402
from risk.manager import RiskLimits, RiskManager  # noqa: E402
from risk.sizing import RiskBudget  # noqa: E402
from scripts.market_session import ACCOUNT_CURRENCY, DEFAULT_PROFILE_PATH  # noqa: E402
from strategies.carry import CarryStrategy  # noqa: E402
from strategies.donchian import DonchianBreakout  # noqa: E402
from strategies.filters import CarryFilter, FilteredStrategy  # noqa: E402
from strategies.ma_crossover import MaCrossover  # noqa: E402
from strategies.tsmom import TimeSeriesMomentum  # noqa: E402
from validation.scoring import (  # noqa: E402
    EconomicsPolicy,
    score_candidate,
    variance_of_trial_sharpes,
)

#: Universe A: 7 low-redundancy cross-asset sleeves ALL expressible at 3,400 NZD on H4 @ 0.5%.
UNIVERSE_3400 = ["SPX500", "WTI", "EURUSD", "USDJPY", "AUDJPY", "EURGBP", "USDCAD"]

#: Universe B: 9-sleeve full macro cross-asset book (adds XAUUSD [25.5k min] & NAS100 [14.6k min]).
UNIVERSE_MACRO = ["SPX500", "NAS100", "XAUUSD", "WTI", "EURUSD", "USDJPY", "AUDJPY", "USDCHF", "EURGBP"]

ALL_STUDY_SYMBOLS = sorted(set(UNIVERSE_3400) | set(UNIVERSE_MACRO))

#: Friday-close spot spreads measured from BlackBull Open API (2026-11-21 05:50 UTC, D-070).
#: Conservatively wide (weekend-close snapshot, not calm mid-week London/NY medians).
#: Core D-016 FX pairs also use the NY-hour MeasuredSpreadLookup when available.
MEASURED_EXPANDED_SPREADS: dict[str, float] = {
    "EURUSD": 1.10,
    "GBPUSD": 1.20,
    "USDJPY": 1.20,
    "AUDUSD": 1.20,
    "USDCAD": 1.30,
    "EURJPY": 1.60,
    "AUDJPY": 3.60,
    "USDCHF": 1.20,
    "EURGBP": 1.80,
    "XAUUSD": 2.20,
    "SPX500": 5.00,
    "NAS100": 12.00,
    "WTI": 8.40,
    "BRENT": 8.40,
}


def _pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 20:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return num / (dx * dy) if dx > 0 and dy > 0 else 0.0


def compute_empirical_correlations(
    d1_bars: dict[str, list[Candle]],
    symbols: list[str],
    *,
    start: datetime,
    threshold: float = 0.25,
) -> dict[tuple[str, str], float]:
    """Empirical |r| >= threshold on D1 returns so RiskManager heat uses measured cross-asset deps."""
    rets: dict[str, dict] = {}
    for s in symbols:
        bars = [b for b in d1_bars.get(s, []) if b.timestamp >= start]
        r_map = {}
        for i in range(1, len(bars)):
            if bars[i - 1].close > 0:
                r_map[bars[i].timestamp.date()] = bars[i].close / bars[i - 1].close - 1.0
        rets[s] = r_map

    corrs: dict[tuple[str, str], float] = {}
    for i, a in enumerate(symbols):
        for j in range(i + 1, len(symbols)):
            b = symbols[j]
            common = sorted(set(rets[a]) & set(rets[b]))
            r = _pearson([rets[a][d] for d in common], [rets[b][d] for d in common])
            if abs(r) >= threshold:
                # Conservative unsigned magnitude: treats high anti-correlation (e.g. EURUSD/USDCHF
                # -0.79) as shared risk rather than assuming offsetting directions.
                corrs[(a, b)] = round(abs(r), 2)
    return corrs


def _make_gate(
    model: CostModel,
    risk_fraction: float,
    correlations: dict[tuple[str, str], float],
    *,
    max_positions: int = 5,
    max_heat: float = 0.02,
    max_per_sym: int = 1,
) -> RiskGate:
    limits = RiskLimits(
        max_positions=max_positions,
        max_heat_fraction=max_heat,
        max_positions_per_symbol=max_per_sym,
    )
    return RiskGate(
        RiskManager(cost_model=model, limits=limits, correlations=correlations),
        budget=RiskBudget(risk_fraction=risk_fraction),
        account_rate_for=lambda ccy, m=model: m.fx.convert(1.0, ccy),
    )


def _fingerprint(trades: list) -> tuple:
    return tuple(sorted(
        (t.symbol, t.entry_time, t.direction.value, round(t.net, 6)) for t in trades
    ))


def load_cross_asset_market(symbols: list[str]):
    store = SymbolRecordCache(DEFAULT_SYMBOL_CACHE_PATH)
    records = store.load()
    rates = store.load_fx()
    missing = [s for s in symbols if s not in records]
    if missing:
        raise RuntimeError(
            f"Missing symbol records in {DEFAULT_SYMBOL_CACHE_PATH}: {missing}. "
            f"Run scripts/cross_asset_audit.py first."
        )
    sym_costs = {s: SymbolCosts.from_symbol_record(records[s]) for s in symbols}
    fx = FxRates(ACCOUNT_CURRENCY, rates)

    profile = DEFAULT_PROFILE_PATH
    if not Path(profile).exists():
        local_prof = Path(__file__).resolve().parent.parent / "reports" / "spread_profile.sqlite"
        profile = str(local_prof) if local_prof.exists() else None
    lookup = MeasuredSpreadLookup.from_store(profile, min_samples=5) if profile else None

    spread_override = {s: MEASURED_EXPANDED_SPREADS[s] for s in symbols}
    model = CostModel(
        sym_costs,
        "ecn_standard",
        fx,
        spread_override=spread_override,
        spread_lookup=lookup,
    )

    h4_bars: dict[str, list[Candle]] = {}
    d1_bars: dict[str, list[Candle]] = {}
    with OHLCVCache(DEFAULT_CACHE_PATH) as cache:
        for s in symbols:
            h4_bars[s] = cache.read(s, Timeframe.H4)
            d1_bars[s] = cache.read(s, Timeframe.D1)

    return model, h4_bars, d1_bars


def run_suite(
    title: str,
    symbols: list[str],
    model: CostModel,
    h4_bars: dict[str, list[Candle]],
    d1_bars: dict[str, list[Candle]],
    correlations: dict[tuple[str, str], float],
    balance: float,
    risk_fraction: float,
    *,
    window_start: datetime,
    window_end: datetime,
) -> None:
    h4_win = {
        s: [b for b in h4_bars[s] if window_start <= b.timestamp <= window_end]
        for s in symbols
    }
    # Keep full D1 history up to window_end so D1 indicators (e.g. 126d TSMOM) warm up properly
    # where history exists, while H4 execution strictly starts at window_start.
    d1_win = {
        s: [b for b in d1_bars[s] if b.timestamp <= window_end]
        for s in symbols
    }

    print("=" * 104)
    print(f"{title}")
    print(f"  universe ({len(symbols)}): {', '.join(symbols)}")
    print(f"  window   : {window_start:%Y-%m-%d} -> {window_end:%Y-%m-%d}  |  "
          f"preset={model.preset.name}  balance={balance:,.0f} NZD  risk={risk_fraction:.2%}")
    print(f"  hurdle   : D-070 DD-matched {EconomicsPolicy().hurdle:.2%}/yr at 10% DD  |  "
          f"corr pairs={len(correlations)}")
    print("=" * 104)

    variants = [
        (
            "F1: tsmom(126) D1->H4 [price-only, rev]",
            [PortfolioLeg(
                s,
                TimeSeriesMomentum(
                    symbols=[s], timeframe=Timeframe.D1,
                    params={"lookback": 126, "rebalance_days": 21, "stop_atr": 4.0, "target_atr": 12.0},
                ),
                h4_win[s],
                signal_bars=d1_win[s],
            ) for s in symbols],
            BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            False,
        ),
        (
            "F2: tsmom(63) D1->H4 + trail(3ATR) [price-only]",
            [PortfolioLeg(
                s,
                TimeSeriesMomentum(
                    symbols=[s], timeframe=Timeframe.D1,
                    params={"lookback": 63, "rebalance_days": 21, "stop_atr": 4.0, "target_atr": 12.0},
                ),
                h4_win[s],
                signal_bars=d1_win[s],
            ) for s in symbols],
            BacktestConfig(
                initial_balance=balance, exit_on_reverse=True,
                trailing_stop_atr=3.0, trailing_atr_period=14,
            ),
            False,
        ),
        (
            "F3: donchian(55) H4 [price-only, rev]",
            [PortfolioLeg(
                s, DonchianBreakout(symbols=[s], timeframe=Timeframe.H4), h4_win[s],
            ) for s in symbols],
            BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            False,
        ),
        (
            "F4: donchian(55) H4 + trail(3ATR) [price-only]",
            [PortfolioLeg(
                s, DonchianBreakout(symbols=[s], timeframe=Timeframe.H4), h4_win[s],
            ) for s in symbols],
            BacktestConfig(
                initial_balance=balance, exit_on_reverse=True,
                trailing_stop_atr=3.0, trailing_atr_period=14,
            ),
            False,
        ),
        (
            "F5: ma(12,26) H4 + trail(3ATR) [price-only]",
            [PortfolioLeg(
                s,
                MaCrossover(
                    symbols=[s], timeframe=Timeframe.H4,
                    params={"atr_target_multiple": 12.0},
                ),
                h4_win[s],
            ) for s in symbols],
            BacktestConfig(
                initial_balance=balance, exit_on_reverse=True,
                trailing_stop_atr=3.0, trailing_atr_period=14,
            ),
            False,
        ),
        (
            "F6: carry(3ATR) D1->H4 [static-2026-swap]",
            [PortfolioLeg(
                s,
                CarryStrategy(
                    model, symbols=[s], timeframe=Timeframe.D1,
                    params={"rebalance_days": 21, "min_carry_pips": 0.05, "stop_atr": 3.0},
                ),
                h4_win[s],
                signal_bars=d1_win[s],
            ) for s in symbols],
            BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            False,
        ),
        (
            "F7: donchian(55)+carry H4 [static-2026-swap, rev]",
            [PortfolioLeg(
                s,
                FilteredStrategy(
                    DonchianBreakout(symbols=[s], timeframe=Timeframe.H4),
                    [CarryFilter(model)],
                ),
                h4_win[s],
            ) for s in symbols],
            BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            False,
        ),
        (
            "F8: PORTFOLIO donchian+trail(3ATR) H4 + carry(3ATR) D1->H4",
            [PortfolioLeg(
                s,
                DonchianBreakout(symbols=[s], timeframe=Timeframe.H4),
                h4_win[s],
                leg_id=f"donchian:{s}",
                config=BacktestConfig(
                    initial_balance=balance, exit_on_reverse=True,
                    trailing_stop_atr=3.0, trailing_atr_period=14,
                ),
            ) for s in symbols]
            + [PortfolioLeg(
                s,
                CarryStrategy(
                    model, symbols=[s], timeframe=Timeframe.D1,
                    params={"rebalance_days": 21, "min_carry_pips": 0.05, "stop_atr": 3.0},
                ),
                h4_win[s],
                signal_bars=d1_win[s],
                leg_id=f"carry:{s}",
                config=BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            ) for s in symbols],
            BacktestConfig(initial_balance=balance, exit_on_reverse=True),
            True,
        ),
    ]

    runs = []
    for label, legs, cfg, is_portfolio in variants:
        gate = _make_gate(
            model,
            risk_fraction,
            correlations,
            max_positions=8 if is_portfolio else 5,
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

    old_policy = EconomicsPolicy(risk_free=0.035, hurdle_multiple=2.0,
                                 equity_benchmark=0.09, equity_drawdown=None)
    passing_new = []
    passing_old = []
    for label, res in runs:
        score = score_candidate(
            label, res.trades, balance, recent_years=5.0,
            n_trials=len(runs), variance_of_sharpe=trial_var,
        )
        score_old = score_candidate(
            label, res.trades, balance, recent_years=5.0,
            n_trials=len(runs), variance_of_sharpe=trial_var,
            economics_policy=old_policy,
        )
        gross = sum(t.gross for t in res.trades)
        spr = sum(t.spread for t in res.trades)
        comm = sum(t.commission for t in res.trades)
        swap = sum(t.swap for t in res.trades)
        exits = Counter(t.exit_reason for t in res.trades)
        by_sym: dict[str, list[float]] = defaultdict(list)
        for t in res.trades:
            by_sym[t.symbol].append(t.net)
        sym_str = "  ".join(
            f"{s}:{len(by_sym[s])}t/{sum(by_sym[s]):+.0f}"
            for s in symbols if s in by_sym
        )
        print(score.report())
        print(f"    breakdown: gross={gross:+.1f}  spread={spr:.1f}  comm={comm:.1f}  "
              f"swap={swap:+.1f}  exits={dict(exits)}")
        print(f"    per-sym  : {sym_str or '(none)'}")
        print(f"    gate     : {res.gate_checks} checks, {sum(res.gate_vetoes.values())} vetoes "
              f"{dict(res.gate_vetoes)}")
        print()
        if score.passes:
            passing_new.append(score)
        if score_old.passes:
            passing_old.append(score_old)

    print(f"  SUMMARY: {len(passing_new)} of {len(runs)} PASS all 5 gates under D-070 (5.07% hurdle) "
          f"| {len(passing_old)} of {len(runs)} under legacy 9.00% hurdle.\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Cross-asset interleaved portfolio study (D-070).")
    parser.add_argument("--risk-fraction", type=float, default=0.005)
    args = parser.parse_args()

    model, h4_bars, d1_bars = load_cross_asset_market(ALL_STUDY_SYMBOLS)

    # Common window where ALL asset classes (FX, Gold, SPX500, NAS100, WTI) overlap simultaneously.
    # End at the earliest last H4 bar across all study symbols so no symbol runs solo at the tail.
    common_start = datetime(2023, 5, 15, tzinfo=timezone.utc)
    common_end = min(h4_bars[s][-1].timestamp for s in ALL_STUDY_SYMBOLS if h4_bars[s])

    corrs_a = compute_empirical_correlations(d1_bars, UNIVERSE_3400, start=common_start)
    corrs_b = compute_empirical_correlations(d1_bars, UNIVERSE_MACRO, start=common_start)

    # Suite 1: 3,400 NZD retail capital (D-013) on the 7-sleeve expressible cross-asset universe
    run_suite(
        "SUITE 1 — 3,400 NZD RETAIL BASIS (D-013) — 7-SLEEVE CROSS-ASSET (H4-EXPRESSIBLE)",
        UNIVERSE_3400, model, h4_bars, d1_bars, corrs_a,
        balance=3400.0, risk_fraction=args.risk_fraction,
        window_start=common_start, window_end=common_end,
    )

    # Suite 2: 15,000 NZD basis (matching D-069) on Universe A so D1-stop families also express
    run_suite(
        "SUITE 2 — 15,000 NZD BASIS (D-069 PARITY) — 7-SLEEVE CROSS-ASSET",
        UNIVERSE_3400, model, h4_bars, d1_bars, corrs_a,
        balance=15000.0, risk_fraction=args.risk_fraction,
        window_start=common_start, window_end=common_end,
    )

    # Suite 3: 30,000 NZD Full Macro Cross-Asset (adds XAUUSD + NAS100 + USDCHF)
    run_suite(
        "SUITE 3 — 30,000 NZD FULL MACRO CROSS-ASSET (ADDS XAUUSD + NAS100 + USDCHF)",
        UNIVERSE_MACRO, model, h4_bars, d1_bars, corrs_b,
        balance=30000.0, risk_fraction=args.risk_fraction,
        window_start=common_start, window_end=common_end,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
