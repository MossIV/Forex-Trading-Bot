"""Tests for time-interleaved portfolio replay: parity with run_backtest & book-level vetoes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from backtest.engine import BacktestConfig, run_backtest
from backtest.portfolio import PortfolioLeg, run_portfolio_backtest
from core.contracts import Candle, Direction, Signal, Timeframe
from costs.model import CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from risk.gate import RiskGate
from risk.manager import RiskLimits, RiskManager, VetoCode
from risk.sizing import RiskBudget
from strategies.base import Strategy


def _make_symbol_costs(symbol: str, quote: str = "USD") -> SymbolCosts:
    return SymbolCosts(
        symbol=symbol,
        digits=3 if quote == "JPY" else 5,
        pip_position=2 if quote == "JPY" else 4,
        lot_size=10_000_000,
        base_currency=symbol[:3],
        quote_currency=quote,
        commission_type=2,
        precise_commission_rate=0,
        precise_min_commission=0,
        min_commission_type=1,
        swap_calculation_type=0,
        swap_long=0.0,
        swap_short=0.0,
        triple_swap_day=3,
        swap_time_minutes_utc=1260,
        swap_period_hours=24,
        charge_swap_at_weekends=False,
    )


def _cost_model() -> CostModel:
    symbols = {
        "EURUSD": _make_symbol_costs("EURUSD", "USD"),
        "GBPUSD": _make_symbol_costs("GBPUSD", "USD"),
        "USDJPY": _make_symbol_costs("USDJPY", "JPY"),
        "AUDUSD": _make_symbol_costs("AUDUSD", "USD"),
        "USDCAD": _make_symbol_costs("USDCAD", "CAD"),
    }
    fx = FxRates("NZD", {"NZD": 1.0, "USD": 1.7, "JPY": 0.011, "CAD": 1.25})
    return CostModel(symbols, "ecn_standard", fx)


def _bars(symbol: str, n: int, base: float = 1.1000, step: float = 0.0002) -> list[Candle]:
    out = []
    for i in range(n):
        # Use 09:00 UTC + 4h steps avoiding 21:00 rollover for clean entry bars
        ts = datetime(2024, 1, 2, 9, 0, tzinfo=timezone.utc) + timedelta(hours=4 * i)
        p = base + i * step
        out.append(Candle(symbol=symbol, timeframe=Timeframe.H4, timestamp=ts,
                          open=p, high=p + 0.0010, low=p - 0.0010, close=p, volume=100.0))
    return out


class _AlwaysLong(Strategy):
    name = "always_long"

    def __init__(self, symbol: str, stop_dist: float = 0.0030, tp_dist: float = 0.0500) -> None:
        super().__init__(symbols=[symbol], timeframe=Timeframe.H4)
        self.stop_dist = stop_dist
        self.tp_dist = tp_dist

    def get_required_history_length(self) -> int:
        return 1

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        return [self.signal(
            symbol=candle.symbol, direction=Direction.LONG, strength=1.0,
            timestamp=candle.timestamp,
            suggested_sl=candle.close - self.stop_dist,
            suggested_tp=candle.close + self.tp_dist,
        )]


def test_single_symbol_portfolio_matches_run_backtest_exactly() -> None:
    model = _cost_model()
    bars = _bars("EURUSD", 20)
    strat = _AlwaysLong("EURUSD")
    cfg = BacktestConfig(initial_balance=5000.0, fixed_lots=0.01)

    r1 = run_backtest({"EURUSD": bars}, strat, model, cfg)
    r2 = run_portfolio_backtest([PortfolioLeg("EURUSD", strat, bars)], model, cfg)

    assert len(r1.trades) == len(r2.trades) == 1
    assert abs(r1.net - r2.net) < 1e-12
    assert r1.trades[0].entry_time == r2.trades[0].entry_time
    assert r1.trades[0].exit_time == r2.trades[0].exit_time


def test_interleaved_replay_enforces_max_positions_and_correlated_heat() -> None:
    """Book-cumulative rules that could never bind in single-symbol replay MUST fire here."""
    model = _cost_model()
    # Five symbols all signalling simultaneously on bar 0
    legs = [
        PortfolioLeg("AUDUSD", _AlwaysLong("AUDUSD"), _bars("AUDUSD", 10)),
        PortfolioLeg("EURUSD", _AlwaysLong("EURUSD"), _bars("EURUSD", 10)),
        PortfolioLeg("GBPUSD", _AlwaysLong("GBPUSD"), _bars("GBPUSD", 10)),
        PortfolioLeg("USDCAD", _AlwaysLong("USDCAD"), _bars("USDCAD", 10)),
        PortfolioLeg("USDJPY", _AlwaysLong("USDJPY", 0.30, 5.0), _bars("USDJPY", 10, base=150.0, step=0.02)),
    ]
    # Tight cap: max 2 positions -> at least 3 symbols must be vetoed by max_positions
    limits = RiskLimits(max_positions=2, max_heat_fraction=0.05)
    gate = RiskGate(
        RiskManager(cost_model=model, limits=limits),
        budget=RiskBudget(risk_fraction=0.005),
        account_rate_for=lambda ccy: model.fx.convert(1.0, ccy),
    )
    res = run_portfolio_backtest(legs, model, BacktestConfig(initial_balance=10_000.0), gate=gate)
    assert res.gate_vetoes.get(VetoCode.MAX_POSITIONS.value, 0) > 0
    assert len(res.trades) == 2

    # Tight correlated heat cap: EURUSD + GBPUSD (corr 0.80) at 0.5% each = 1.4% > 1.2% cap
    heat_limits = RiskLimits(max_positions=4, max_heat_fraction=0.012)
    heat_gate = RiskGate(
        RiskManager(cost_model=model, limits=heat_limits),
        budget=RiskBudget(risk_fraction=0.005),
        account_rate_for=lambda ccy: model.fx.convert(1.0, ccy),
    )
    res_heat = run_portfolio_backtest(
        [
            PortfolioLeg("EURUSD", _AlwaysLong("EURUSD"), _bars("EURUSD", 10)),
            PortfolioLeg("GBPUSD", _AlwaysLong("GBPUSD"), _bars("GBPUSD", 10)),
        ],
        model,
        BacktestConfig(initial_balance=10_000.0),
        gate=heat_gate,
    )
    assert res_heat.gate_vetoes.get(VetoCode.HEAT_EXCEEDED.value, 0) > 0
    assert len(res_heat.trades) == 1


def test_jpy_margin_uses_jpy_account_rate_not_default_usd_rate() -> None:
    """USDJPY notional is ~150x EURUSD in quote units; using rate=1.0 would falsely veto margin."""
    model = _cost_model()
    jpy_bars = _bars("USDJPY", 10, base=150.0, step=0.02)
    # Manager's default account_rate is 1.0 (wrong for JPY); account_rate_for supplies 0.011.
    gate = RiskGate(
        RiskManager(cost_model=model, limits=RiskLimits(max_margin_fraction=0.25), account_rate=1.0),
        budget=RiskBudget(risk_fraction=0.005),
        account_rate_for=lambda ccy: model.fx.convert(1.0, ccy),
    )
    res = run_portfolio_backtest(
        [PortfolioLeg("USDJPY", _AlwaysLong("USDJPY", 0.30, 5.0), jpy_bars)],
        model,
        BacktestConfig(initial_balance=10_000.0),
        gate=gate,
    )
    assert res.gate_vetoes.get(VetoCode.MARGIN_EXCEEDED.value, 0) == 0
    assert len(res.trades) == 1
