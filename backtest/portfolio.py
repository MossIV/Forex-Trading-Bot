"""Time-interleaved multi-symbol / multi-leg portfolio replay.

**Why this module exists (closing D-066's open gap).** ``backtest/engine.py`` replays
one symbol at a time, so the Phase-5 book-cumulative rules — ``max_positions``,
correlation-adjusted ``max_heat_fraction`` (D-016), cross-symbol ``max_margin_fraction``
and a portfolio-wide ``KillSwitch`` — could never bind. A strategy that looked safe
per-symbol could still breach the 2% correlated-heat cap or 4-position limit in live
trading when four USD pairs fire on the same H4 bar.

This module walks the **unified chronological timeline** of all execution bars across
all symbols (and optionally multiple strategy legs), sharing one account ``balance``
and one ``RiskGate`` — while reusing the exact fill, cost, window, reversal and trailing
stop primitives from :mod:`backtest.engine` so there is zero duplicated P&L math.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping, Sequence

from backtest.engine import (
    BacktestConfig,
    BacktestResult,
    FixedLotSizing,
    RiskGateProtocol,
    Sizing,
    _advance_trailing_stop,
    _close_trade,
    _in_window,
    _is_reversal,
    _touches,
)
from core.contracts import Candle, Direction, Signal, Timeframe
from core.timeframe_context import HigherTimeframeSeries, closes_at
from costs.model import CostModel, FxRates
from strategies.base import Strategy

__all__ = ["PortfolioLeg", "run_portfolio_backtest"]


@dataclass
class PortfolioLeg:
    """One `(symbol, strategy, execution_bars, optional signal_bars)` stream in a portfolio."""

    symbol: str
    strategy: Strategy
    bars: Sequence[Candle]
    signal_bars: Sequence[Candle] | None = None
    leg_id: str = ""
    config: BacktestConfig | None = None

    @property
    def key(self) -> str:
        return self.leg_id or f"{self.strategy.name}:{self.symbol}"


class _LegCursor:
    """Per-leg replay state advanced in lockstep with the portfolio clock."""

    def __init__(self, leg: PortfolioLeg, default_config: BacktestConfig) -> None:
        self.leg = leg
        self.symbol = leg.symbol
        self.strategy = leg.strategy
        self.bars = list(leg.bars)
        self.config = leg.config or default_config
        self.required = leg.strategy.get_required_history_length()
        self.execution_tf = self.bars[0].timeframe if self.bars else Timeframe.H4
        self.signal_series: HigherTimeframeSeries | None = None
        if leg.signal_bars:
            raw = list(leg.signal_bars)
            if raw:
                self.signal_series = HigherTimeframeSeries.build(raw, raw[0].timeframe)
        self.fed = 0
        self.live_signals: list[Signal] = []
        self.open_trade: dict | None = None
        self.pending_signal: Signal | None = None
        self.pending_age = 0
        self.bar_by_ts: dict[datetime, int] = {b.timestamp: i for i, b in enumerate(self.bars)}

    def signals_for(self, bar: Candle, history: list[Candle]) -> tuple[list[Signal], bool]:
        if self.signal_series is None:
            return self.strategy.on_bar(bar, history), True
        target = self.signal_series.count_closed_by(closes_at(bar, self.execution_tf))
        fresh = False
        while self.fed < target:
            self.live_signals = self.strategy.on_bar(
                self.signal_series.bars[self.fed],
                list(self.signal_series.bars[: self.fed + 1]),
            )
            self.fed += 1
            fresh = True
        return self.live_signals, fresh


def run_portfolio_backtest(
    legs: Sequence[PortfolioLeg],
    costs: CostModel,
    config: BacktestConfig | None = None,
    *,
    sizing: Sizing | None = None,
    fx: FxRates | None = None,
    gate: RiskGateProtocol | None = None,
) -> BacktestResult:
    """Replay all ``legs`` interleaved in chronological order under one shared book.

    At each timestamp ``t``:
      1. Manage open positions across all legs (stop/target/time/reversal/trailing),
         settling closures into the shared ``balance`` and notifying ``gate`` first so
         freed heat/slots are available to new entries at ``t``.
      2. Evaluate candidate entries at ``t`` in deterministic leg order against the
         shared ``balance`` and ``gate``.
    """
    config = config or BacktestConfig()
    sizing = sizing or FixedLotSizing(config.fixed_lots)
    fx = fx or costs.fx
    result = BacktestResult(preset=costs.preset.name)
    balance = config.initial_balance
    if gate is not None:
        gate.equity_changed(balance)

    cursors: list[_LegCursor] = []
    for leg in sorted(legs, key=lambda item: (item.symbol, item.key)):
        if leg.symbol not in costs.symbols:
            result.warnings.append(f"{leg.symbol}: no cost parameters; skipped entirely")
            continue
        cursors.append(_LegCursor(leg, config))

    timeline = sorted({b.timestamp for c in cursors for b in c.bars})

    def settle(cursor: _LegCursor, exit_mid: float, reason: str, exit_bar: Candle) -> None:
        nonlocal balance
        assert cursor.open_trade is not None
        _close_trade(cursor.open_trade, exit_bar, exit_mid, reason, costs, fx, result)
        balance += cursor.open_trade["trade"].net
        result.balance_curve.append((exit_bar.timestamp, balance))
        cursor.open_trade = None
        if gate is not None:
            gate.position_closed(cursor.symbol, balance)

    for ts in timeline:
        # Cached signals computed during the exit pass so `on_bar` is called at most once
        # per leg per bar (preserving stateful strategies and O(n) behaviour).
        step_signals: dict[str, list[Signal] | None] = {}

        # ---- Pass 1: manage all open positions at timestamp `ts` -------- #
        for cursor in cursors:
            index = cursor.bar_by_ts.get(ts)
            if index is None:
                continue
            bar = cursor.bars[index]
            result.bars_replayed += 1
            signals: list[Signal] | None = None

            if cursor.open_trade is not None:
                hit_stop, hit_target = _touches(bar, cursor.open_trade)
                if hit_stop or hit_target:
                    if hit_stop:
                        trailed = cursor.open_trade.get("trailed", False)
                        reason = "trailing_stop" if trailed else "stop"
                        exit_mid = cursor.open_trade["stop_mid"]
                    else:
                        reason = "target"
                        exit_mid = cursor.open_trade["target_mid"]
                    settle(cursor, exit_mid, reason, bar)
                elif cursor.config.max_hold_bars is not None \
                        and (index - cursor.open_trade["entry_index"]) >= cursor.config.max_hold_bars:
                    settle(cursor, bar.close, "time", bar)
                elif cursor.config.exit_on_reverse and index >= cursor.required - 1:
                    signals, fresh = cursor.signals_for(bar, cursor.bars[: index + 1])
                    if fresh:
                        result.signals_seen += len(signals)
                    if signals and _is_reversal(signals[0], cursor.open_trade):
                        settle(cursor, bar.close, "reverse", bar)
                        result.reversals += 1

                if cursor.open_trade is not None and cursor.config.trailing_stop_atr is not None:
                    _advance_trailing_stop(
                        cursor.open_trade, bar, cursor.bars, index,
                        multiplier=cursor.config.trailing_stop_atr,
                        period=cursor.config.trailing_atr_period,
                    )

            step_signals[cursor.leg.key] = signals

        # ---- Pass 2: evaluate candidate entries at timestamp `ts` ------- #
        for cursor in cursors:
            index = cursor.bar_by_ts.get(ts)
            if index is None:
                continue
            if cursor.open_trade is not None:
                continue
            if index < cursor.required - 1:
                continue

            bar = cursor.bars[index]
            cfg = cursor.config
            symbol = cursor.symbol
            symbol_costs = costs.symbols[symbol]
            history = cursor.bars[: index + 1]

            if index > 0:
                gap_hours = (bar.timestamp - cursor.bars[index - 1].timestamp).total_seconds() / 3600
                if gap_hours > cfg.max_entry_gap_hours:
                    continue

            in_window = _in_window(bar, index, cursor.bars, symbol_costs, cfg)
            signals = step_signals.get(cursor.leg.key)

            if cursor.pending_signal is not None and not in_window:
                signal = cursor.pending_signal
                cursor.pending_signal, cursor.pending_age = None, 0
                result.deferred_entries += 1
            else:
                if cursor.pending_signal is not None and cursor.pending_age >= cfg.rollover_defer_bars:
                    cursor.pending_signal = None
                    result.deferred_expired += 1
                elif cursor.pending_signal is not None:
                    cursor.pending_age += 1

                if signals is None:
                    signals, fresh = cursor.signals_for(bar, history)
                    if fresh:
                        result.signals_seen += len(signals)
                if not signals:
                    continue
                signal = signals[0]

                if in_window:
                    result.windows_blocked += 1
                    if cfg.defer_rollover and cursor.pending_signal is None:
                        cursor.pending_signal, cursor.pending_age = signal, 0
                    continue

            if signal.direction not in (Direction.LONG, Direction.SHORT):
                continue
            if signal.suggested_sl is None or signal.suggested_tp is None:
                result.warnings.append(
                    f"{symbol} {bar.timestamp:%Y-%m-%d}: signal without SL/TP; skipped"
                )
                continue

            stop_pips = abs(bar.close - signal.suggested_sl) / symbol_costs.pip_size
            if stop_pips < cfg.min_stop_pips:
                result.warnings.append(
                    f"{symbol} {bar.timestamp:%Y-%m-%d}: stop {stop_pips:.2f} pips is "
                    f"tighter than min_stop_pips; skipped"
                )
                continue

            entry_spread_pips = costs.spread_pips(symbol, bar.timestamp)
            risk_amount = 0.0
            if gate is not None:
                outcome = gate.evaluate(
                    symbol=symbol,
                    direction=signal.direction,
                    entry_price=bar.close,
                    stop_price=signal.suggested_sl,
                    when=bar.timestamp,
                    equity=balance,
                    costs=symbol_costs,
                    history=history,
                    previous_bar=cursor.bars[index - 1].timestamp if index else None,
                )
                result.gate_checks += 1
                if not outcome.approved:
                    result.gate_vetoes[outcome.code] = (
                        result.gate_vetoes.get(outcome.code, 0) + 1
                    )
                    continue
                lots, risk_amount = outcome.lots, outcome.risk_amount
            else:
                lots = sizing(signal, bar, symbol_costs, balance)
                if lots <= 0:
                    continue

            half_spread = entry_spread_pips * symbol_costs.pip_size / 2.0
            is_long = signal.direction is Direction.LONG
            entry_fill = bar.close + half_spread if is_long else bar.close - half_spread
            cursor.open_trade = {
                "signal": signal,
                "is_long": is_long,
                "lots": lots,
                "entry_index": index,
                "entry_time": bar.timestamp,
                "entry_mid": bar.close,
                "entry_fill": entry_fill,
                "stop_mid": signal.suggested_sl,
                "initial_stop_mid": signal.suggested_sl,
                "best_price": bar.close,
                "trailed": False,
                "target_mid": signal.suggested_tp,
                "half_spread": half_spread,
                "entry_spread_pips": entry_spread_pips,
            }
            if gate is not None:
                gate.position_opened(symbol, signal.direction.value, lots, risk_amount)

    # ---- Close anything still open at the end of each leg's series ------ #
    for cursor in cursors:
        if cursor.open_trade is not None and cursor.bars:
            settle(cursor, cursor.bars[-1].close, "end", cursor.bars[-1])

    return result
