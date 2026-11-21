"""Bar-replay backtester — Phase 3's engine, and the thing G-3 has to prove.

**What this is, precisely:** a replay loop that walks the broker's own bars, asks a
strategy what it would do, sizes the position, fills at bid/ask, applies spread +
commission + swap, and records the result. It proves the *arithmetic*.

**What this deliberately is NOT:** a validation harness. Purged walk-forward, CPCV, PBO
and deflated Sharpe are Phase 4. Numbers out of this engine are not evidence of edge and
must not be read as such (D-001: the prior project's headline Sharpe was an artefact).

Two conventions that decide whether results are honest, both chosen to be pessimistic:

* **Intrabar ambiguity resolves to the STOP.** When one bar touches both the stop and
  the target, we cannot know from H4 data which came first. Assuming the target flatters
  every result, so the stop is taken. This is the single largest honesty lever in a
  bar-based backtest.
* **A round trip crosses the spread ONCE.** Entry fills at the ask and exit at the bid,
  which together cost exactly one full spread — not two. Charging both sides is a common
  and quiet double-count.

Sizing is a **placeholder**. The risk manager (Phase 5) owns position sizing, correlated
heat and the kill switch; until it exists this uses a fixed lot size so that Phase 3's
numbers measure the engine rather than a made-up sizing rule.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from core.contracts import Candle, Direction, Signal, Timeframe
from core.timeframe_context import HigherTimeframeSeries, closes_at
from core.trading_windows import is_rollover, is_week_open_bar
from costs.model import CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from strategies.base import Strategy
from strategies.indicators import atr as _compute_atr

__all__ = [
    "BacktestConfig",
    "Trade",
    "BacktestResult",
    "run_backtest",
    "FixedLotSizing",
    "RiskGateProtocol",
]

#: A gap longer than this is an archive hole or a holiday, not a market move. Trades
#: spanning one are recorded as suspect rather than silently scored (V30).
SUSPECT_GAP_HOURS = 60


@dataclass(frozen=True)
class BacktestConfig:
    """Everything the engine needs that is not a strategy or a cost model."""

    initial_balance: float = 1700.0
    #: Lot size per trade. A PLACEHOLDER — Phase 5's risk manager replaces this.
    fixed_lots: float = 0.01
    #: Refuse to open a trade whose stop is tighter than this many pips (a sanity rail,
    #: not risk management: a 0-pip stop produces an infinite position size).
    min_stop_pips: float = 1.0
    #: Skip a signal entirely if the bar-to-bar gap exceeds this (archival holes).
    max_entry_gap_hours: float = SUSPECT_GAP_HOURS
    #: Close a position after this many bars regardless of price. **This is a cost
    #: control, not a signal rule**: swap was measured at 40–46% of all costs on the
    #: 3,656 of 4,742 trades held overnight, so capping the holding period caps the bill
    #: directly. ``None`` means hold until the stop, the target, or the end of the series.
    max_hold_bars: int | None = None

    # ---- R-4.4 windows ------------------------------------------------- #
    #: Refuse entries inside the rollover window. The spread there is **~9× wider** than
    #: calm hours (D-046), and it is the same instant swap is charged — so the widest
    #: spread and the carry bill arrive together. Off by default so existing results stay
    #: reproducible; see D-047 for what it changes.
    avoid_rollover: bool = False
    #: Minutes after the swap time treated as inside the window.
    rollover_margin_minutes: int = 10
    #: Minutes *before* it. Separate from the margin because the widening starts earlier
    #: for crosses — EURJPY is already 2.7× by 20:00 while the USD pairs are flat (D-046).
    rollover_lead_minutes: int | None = None
    #: Refuse entries on the first bar after a weekend gap.
    avoid_weekly_open: bool = False
    week_gap_hours: float = 48.0
    #: Rather than *discard* a signal that fires inside a window, hold it and enter on the
    #: first bar outside. R-4.4 forbids sending an order in the window, not taking the trade,
    #: and discarding it is what made the filter a net loss (D-047).
    defer_rollover: bool = False
    #: How many bars a deferred signal may wait before it is abandoned. A deferred thesis
    #: goes stale — entering a week later is not the trade that was signalled.
    rollover_defer_bars: int = 2
    #: Close an open position when the strategy signals the **opposite** direction. Trend
    #: following needs this: without it the engine can only exit on price or time, so a
    #: position opened on a trend can never be closed when the trend flips. Off by default.
    exit_on_reverse: bool = False
    #: Chandelier / ATR trailing stop multiplier. When set, after each bar that does NOT stop
    #: the position out, the stop tightens in the favourable direction to
    #: ``best_price -/+ trailing_stop_atr * ATR(trailing_atr_period)``. Checked strictly AFTER
    #: intrabar stop/target touches so the current bar can never peek at its own extreme to
    #: tighten its own stop. Off (``None``) by default so all prior results stay reproducible.
    trailing_stop_atr: float | None = None
    trailing_atr_period: int = 14


@dataclass
class Trade:
    """One completed round trip, with every cost component visible."""

    symbol: str
    strategy_id: str
    direction: Direction
    lots: float
    entry_time: datetime
    entry_mid: float
    entry_fill: float
    exit_time: datetime
    exit_mid: float
    exit_fill: float
    stop_mid: float
    target_mid: float
    exit_reason: str                    # 'stop' | 'target' | 'end'
    nights_held: list[int]              # Python weekdays, one per night
    #: Cost lines. All three read the same way: **positive is money out, negative is
    #: money in**, so `net = gross - spread - commission - swap` holds uniformly and a
    #: swap credit cannot flip sign relative to the others.
    gross: float
    spread: float
    commission: float
    swap: float
    net: float
    #: The spread (in pips) that actually applied at each fill. With the flat model these
    #: are both the preset value; with a measured lookup they differ, and the pair is what
    #: makes the rollover's cost attributable rather than merely aggregate. Defaulted so
    #: every existing construction still works.
    entry_spread_pips: float = 0.0
    exit_spread_pips: float = 0.0
    #: Original protective stop at entry, preserved even when a trailing stop moves
    #: ``stop_mid``, so R-multiple diagnostics measure against true initial risk (1R).
    initial_stop_mid: float | None = None

    @property
    def round_trip_spread_pips(self) -> float:
        """The spread paid on this round trip — the mean of the two fills' moments."""
        return (self.entry_spread_pips + self.exit_spread_pips) / 2.0

    def describe(self) -> str:
        sign = "+" if self.net >= 0 else ""
        return (
            f"{self.entry_time:%Y-%m-%d %H:%M} {self.symbol:<7} "
            f"{self.direction.value:<5} {self.lots:>5.2f} lots  "
            f"{self.entry_fill:.5f} -> {self.exit_fill:.5f} ({self.exit_reason:<6}) "
            f"net {sign}{self.net:>8.2f}"
        )


@dataclass
class BacktestResult:
    preset: str
    trades: list[Trade] = field(default_factory=list)
    balance_curve: list[tuple[datetime, float]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    bars_replayed: int = 0
    signals_seen: int = 0
    signals_skipped_in_position: int = 0
    #: Bars where an entry was refused by an R-4.4 window rather than by the strategy.
    windows_blocked: int = 0
    #: Signals held out of a window and entered on the first bar outside it.
    deferred_entries: int = 0
    #: Deferred signals abandoned because they waited longer than ``rollover_defer_bars``.
    deferred_expired: int = 0
    #: Positions closed by an opposite signal (``exit_on_reverse``).
    reversals: int = 0
    #: Entries the risk gate judged, and how many it refused **by reason**. A run that trades
    #: less because of a veto is only explicable if it says which veto — "fewer trades" is not
    #: a finding, and an unlabelled refusal is indistinguishable from a bug.
    gate_checks: int = 0
    gate_vetoes: dict[str, int] = field(default_factory=dict)

    # ------------------------------------------------------------------ #
    # Metrics
    # ------------------------------------------------------------------ #

    @property
    def net(self) -> float:
        return sum(t.net for t in self.trades)

    @property
    def gross(self) -> float:
        return sum(t.gross for t in self.trades)

    @property
    def costs(self) -> float:
        return sum(t.spread + t.commission + t.swap for t in self.trades)

    @property
    def wins(self) -> int:
        return sum(1 for t in self.trades if t.net > 0)

    @property
    def win_rate(self) -> float:
        return self.wins / len(self.trades) if self.trades else float("nan")

    @property
    def final_balance(self) -> float:
        return self.balance_curve[-1][1] if self.balance_curve else float("nan")

    def summary(self) -> str:
        if not self.trades:
            return (f"{self.preset}: no trades ({self.bars_replayed} bars, "
                    f"{self.signals_seen} signals)")
        return (
            f"{self.preset:<14} trades={len(self.trades):<5} "
            f"win={self.win_rate:>5.1%}  gross={self.gross:>9.2f}  "
            f"costs={self.costs:>8.2f}  net={self.net:>9.2f}"
        )


#: Sizing is injectable so Phase 5 can drop the risk manager in without touching the engine.
Sizing = Callable[[Signal, Candle, SymbolCosts, float], float]


class RiskGateProtocol(Protocol):
    """What a risk gate must provide (see ``risk/gate.py``).

    Declared structurally on purpose: the engine calls the risk layer by duck type, so
    `backtest/` never imports `risk/`. The gate owns sizing **and** the vetoes, because a
    refusal is a refusal — whether it came from the risk budget, the kill switch or the
    rollover window is the gate's business, and the engine only needs the verdict.
    """

    def evaluate(self, *, symbol: str, direction: Direction, entry_price: float,
                 stop_price: float | None, when: datetime, equity: float,
                 costs: SymbolCosts, history: Sequence[Candle] = ...,
                 previous_bar: datetime | None = ...) -> Any: ...

    def position_opened(self, symbol: str, direction: str, lots: float,
                        risk_amount: float) -> None: ...

    def position_closed(self, symbol: str, equity: float) -> None: ...

    def equity_changed(self, equity: float) -> None: ...


def FixedLotSizing(lots: float) -> Sizing:      # noqa: N802 — reads as a constructor
    """The Phase 3 placeholder: every trade is the same size."""
    def sizing(signal: Signal, candle: Candle, costs: SymbolCosts, equity: float) -> float:
        return lots

    return sizing


def _nights_between(entry: datetime, exit: datetime, swap_minutes_utc: int) -> list[int]:
    """Every swap rollover the position is held across, as Python weekdays.

    Identified by the **rollover instant**, not by counting days: the broker charges at
    ``swapTime`` (minutes past UTC midnight, measured as 1260 = 21:00 UTC), so a night is
    the rollover that falls strictly after entry and no later than exit. Which weekday
    that lands on is what decides whether the triple multiplier applies — getting this
    wrong moves the tripled night to the wrong day while still producing a plausible total.
    """
    from datetime import timedelta

    if exit <= entry:
        return []
    midnight = entry.replace(hour=0, minute=0, second=0, microsecond=0)
    cursor = midnight + timedelta(minutes=swap_minutes_utc)
    if cursor <= entry:
        cursor += timedelta(days=1)
    nights: list[int] = []
    while cursor <= exit:
        nights.append(cursor.weekday())
        cursor += timedelta(days=1)
    return nights


def run_backtest(
    candles_by_symbol: Mapping[str, Sequence[Candle]],
    strategy: Strategy,
    costs: CostModel,
    config: BacktestConfig | None = None,
    *,
    sizing: Sizing | None = None,
    fx: FxRates | None = None,
    signal_bars_by_symbol: Mapping[str, Sequence[Candle]] | None = None,
    gate: "RiskGateProtocol | None" = None,
) -> BacktestResult:
    """Replay bars and simulate fills. One position per symbol at a time.

    **``signal_bars_by_symbol`` decouples the signal timeframe from the execution timeframe.**
    Normally the strategy is driven by the execution bars themselves. When a signal series is
    supplied, the strategy is driven by *that* — fed only bars that had already **closed**, via
    :class:`~core.timeframe_context.HigherTimeframeSeries` — and its latest view is applied to
    every execution bar until it changes. Fills still happen on the execution bars.

    This exists because of a hard problem with D1. Every D1 bar's stamp sits at **NY hour 17**,
    the rollover, so entering at a D1 close means entering at the worst spread of the day; and
    the *next* D1 bar opens at that same instant, so no reordering of D1 bars avoids it. The
    only way to a sane entry moment is to execute on a shorter bar, which is what this does.

    **``gate`` is the Phase-5 risk layer's seat**, and it is **OFF by default** so every
    existing result stays reproducible. When supplied, every candidate entry is judged by it
    (sizing *and* the vetoes) and refusals are counted by reason in
    :attr:`BacktestResult.gate_vetoes`; the gate is also told what the book did, so its
    position and equity state stay true. One symbol is replayed at a time, so the book-cumulative
    rules (correlated heat, the cross-symbol position count) cannot bind here — see `risk/gate.py`.
    """
    config = config or BacktestConfig()
    sizing = sizing or FixedLotSizing(config.fixed_lots)
    fx = fx or costs.fx
    result = BacktestResult(preset=costs.preset.name)
    balance = config.initial_balance
    if gate is not None:
        gate.equity_changed(balance)

    for symbol in sorted(candles_by_symbol):
        bars = list(candles_by_symbol[symbol])
        if symbol not in costs.symbols:
            result.warnings.append(f"{symbol}: no cost parameters; skipped entirely")
            continue
        symbol_costs = costs.symbols[symbol]
        required = strategy.get_required_history_length()

        # ---- where signals come from ----------------------------------- #
        execution_tf = bars[0].timeframe if bars else Timeframe.H4
        signal_series: HigherTimeframeSeries | None = None
        if signal_bars_by_symbol is not None:
            raw = list(signal_bars_by_symbol.get(symbol) or [])
            if raw:
                signal_series = HigherTimeframeSeries.build(raw, raw[0].timeframe)

        fed = 0
        live_signals: list[Signal] = []

        def signals_for(bar: Candle, history: list[Candle]) -> tuple[list[Signal], bool]:
            """``(signals, freshly_emitted)`` for this execution bar.

            The second element matters: with a signal series the strategy's view is *reused*
            across every execution bar inside a signal period, so counting it each time would
            inflate ``signals_seen`` by the ratio of the two timeframes.
            """
            nonlocal fed, live_signals
            if signal_series is None:
                return strategy.on_bar(bar, history), True
            target = signal_series.count_closed_by(closes_at(bar, execution_tf))
            fresh = False
            while fed < target:
                live_signals = strategy.on_bar(
                    signal_series.bars[fed], list(signal_series.bars[: fed + 1]))
                fed += 1
                fresh = True
            return live_signals, fresh

        open_trade: dict | None = None
        # A signal refused by a window, held for entry on the first bar outside it. Only
        # populated when `defer_rollover` is on; otherwise a window veto drops the signal.
        pending_signal = None
        pending_age = 0

        def settle(exit_mid: float, reason: str, exit_bar: Candle) -> None:
            """Close the open trade, move the balance, and tell the gate the book changed.

            One place rather than four, because the gate's book state has to be updated on
            **every** exit path — stop, target, time, reversal, end of series. A hook attached
            to three of the four is the shape that makes a heat or position count wrong by an
            amount nobody can see.
            """
            nonlocal balance, open_trade
            _close_trade(open_trade, exit_bar, exit_mid, reason, costs, fx, result)
            balance += open_trade["trade"].net
            result.balance_curve.append((exit_bar.timestamp, balance))
            open_trade = None
            if gate is not None:
                gate.position_closed(symbol, balance)

        for index in range(len(bars)):
            bar = bars[index]
            result.bars_replayed += 1

            # ---- manage an open position ---------------------------------- #
            # The strategy is evaluated at most ONCE per bar and the result reused by the
            # entry path below. A reversal exit needs a signal while a position is open, and
            # calling `on_bar` twice in one bar would double-advance any internal state a
            # strategy keeps (the compression-pullback pattern counts bars while waiting).
            signals: list[Signal] | None = None

            if open_trade is not None:
                hit_stop, hit_target = _touches(bar, open_trade)
                if hit_stop or hit_target:
                    # Pessimistic: if BOTH are touched on the same bar, take the stop.
                    if hit_stop:
                        trailed = open_trade.get("trailed", False)
                        reason = "trailing_stop" if trailed else "stop"
                        exit_mid = open_trade["stop_mid"]
                    else:
                        reason = "target"
                        exit_mid = open_trade["target_mid"]
                    settle(exit_mid, reason, bar)
                elif config.max_hold_bars is not None \
                        and (index - open_trade["entry_index"]) >= config.max_hold_bars:
                    # The time stop. Checked AFTER the price levels so a bar that also
                    # hit a stop or target is still resolved by price.
                    settle(bar.close, "time", bar)
                elif config.exit_on_reverse and index >= required - 1:
                    # **A trend system has to leave when the trend flips**, and without this
                    # the engine could only exit on price or time — which is why no
                    # trend-following family could be expressed at all. Off by default, so
                    # every existing result is unchanged.
                    if signals is None:
                        signals, fresh = signals_for(bar, bars[: index + 1])
                        if fresh:
                            result.signals_seen += len(signals)
                    if signals and _is_reversal(signals[0], open_trade):
                        settle(bar.close, "reverse", bar)
                        result.reversals += 1
                        # Falls through: the same signal may open the opposite position,
                        # which is what makes this a flip rather than a flat exit.

                if open_trade is not None and config.trailing_stop_atr is not None:
                    _advance_trailing_stop(
                        open_trade, bar, bars, index,
                        multiplier=config.trailing_stop_atr,
                        period=config.trailing_atr_period,
                    )

            # ---- look for a new entry ------------------------------------- #
            if open_trade is not None:
                continue
            if index < required - 1:
                continue
            history = bars[: index + 1]

            if index > 0:
                gap_hours = (bar.timestamp - bars[index - 1].timestamp).total_seconds() / 3600
                if gap_hours > config.max_entry_gap_hours:
                    continue        # archival hole / holiday: do not enter across it

            in_window = _in_window(bar, index, bars, symbol_costs, config)

            # A deferred signal enters on the first bar OUTSIDE the window. This is R-4.4
            # read literally: the rule forbids *sending an order* in the window, and the
            # natural remedy is to send it just after — not to abandon the trade. Cancelling
            # instead is what made the filter a net loss (D-047).
            if pending_signal is not None and not in_window:
                signal, pending_signal, pending_age = pending_signal, None, 0
                result.deferred_entries += 1
            else:
                if pending_signal is not None and pending_age >= config.rollover_defer_bars:
                    pending_signal = None       # the thesis is stale; let it go
                    result.deferred_expired += 1
                elif pending_signal is not None:
                    pending_age += 1

                if signals is None:
                    signals, fresh = signals_for(bar, history)
                    if fresh:
                        result.signals_seen += len(signals)
                if not signals:
                    continue
                signal = signals[0]

                if in_window:
                    result.windows_blocked += 1
                    # The signal is only stashed if deferral is on. Without it the veto means
                    # exactly what it looks like: no order, and the trade is missed.
                    if config.defer_rollover and pending_signal is None:
                        pending_signal, pending_age = signal, 0
                    continue
            if signal.direction not in (Direction.LONG, Direction.SHORT):
                continue
            if signal.suggested_sl is None or signal.suggested_tp is None:
                result.warnings.append(
                    f"{symbol} {bar.timestamp:%Y-%m-%d}: signal without SL/TP; skipped"
                )
                continue

            stop_pips = abs(bar.close - signal.suggested_sl) / symbol_costs.pip_size
            if stop_pips < config.min_stop_pips:
                result.warnings.append(
                    f"{symbol} {bar.timestamp:%Y-%m-%d}: stop {stop_pips:.2f} pips is "
                    f"tighter than min_stop_pips; skipped"
                )
                continue

            # The spread is crossed once per round trip, split across the two fills, and
            # each side pays what applied AT THAT MOMENT. Asking for the spread here — rather
            # than at close — is what makes a 21:00 entry pay the rollover spread (D-046).
            entry_spread_pips = costs.spread_pips(symbol, bar.timestamp)

            # ---- the risk layer's verdict, when one is wired in ----------- #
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
                    previous_bar=bars[index - 1].timestamp if index else None,
                )
                result.gate_checks += 1
                if not outcome.approved:
                    # Counted by reason: a run that trades less must say which veto did it.
                    result.gate_vetoes[outcome.code] = \
                        result.gate_vetoes.get(outcome.code, 0) + 1
                    continue
                lots, risk_amount = outcome.lots, outcome.risk_amount
            else:
                lots = sizing(signal, bar, symbol_costs, balance)
                if lots <= 0:
                    continue

            half_spread = entry_spread_pips * symbol_costs.pip_size / 2.0
            is_long = signal.direction is Direction.LONG
            entry_fill = bar.close + half_spread if is_long else bar.close - half_spread
            open_trade = {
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

        # ---- close anything still open at the end of the series ----------- #
        if open_trade is not None and bars:
            settle(bars[-1].close, "end", bars[-1])

    return result


def _is_reversal(signal: Signal, state: dict) -> bool:
    """Whether a signal points the opposite way to the open position.

    A flat signal is **not** a reversal: it is the absence of an opinion, and treating it as
    one would turn "no view" into an exit and quietly close every position a strategy stopped
    talking about.
    """
    if signal.direction not in (Direction.LONG, Direction.SHORT):
        return False
    return (signal.direction is Direction.LONG) != state["is_long"]


def _in_window(
    bar: Candle, index: int, bars: Sequence[Candle],
    symbol_costs: SymbolCosts, config: BacktestConfig,
) -> bool:
    """Whether an ORDER at this bar falls inside an R-4.4 window.

    Delegated to :mod:`core.trading_windows`, which the live risk manager also uses — if the
    two had separate definitions they would drift, and the backtest would trade through a
    window live refuses.
    """
    if config.avoid_rollover and is_rollover(
        bar.timestamp, symbol_costs,
        margin_minutes=config.rollover_margin_minutes,
        lead_minutes=config.rollover_lead_minutes,
    ):
        return True
    if config.avoid_weekly_open and is_week_open_bar(
        bar.timestamp, bars[index - 1].timestamp if index else None,
        gap_hours=config.week_gap_hours,
    ):
        return True
    return False


def _touches(bar: Candle, state: dict) -> tuple[bool, bool]:
    """Which of the stop and target this bar reached."""
    if state["is_long"]:
        return bar.low <= state["stop_mid"], bar.high >= state["target_mid"]
    return bar.high >= state["stop_mid"], bar.low <= state["target_mid"]


def _advance_trailing_stop(
    state: dict,
    bar: Candle,
    bars: Sequence[Candle],
    index: int,
    *,
    multiplier: float,
    period: int,
) -> None:
    """Ratchet the stop in the favourable direction using a bounded ATR window.

    Called strictly AFTER `_touches` so the current bar is judged against the stop
    that existed at the close of the previous bar (no intrabar look-ahead).
    """
    if multiplier <= 0 or period <= 0:
        return
    start = max(0, index - period - 1)
    window = bars[start: index + 1]
    if len(window) < period + 1:
        return
    atr_values = _compute_atr(
        [c.high for c in window],
        [c.low for c in window],
        [c.close for c in window],
        period,
    )
    atr_now = atr_values[-1]
    if atr_now is None or atr_now <= 0:
        return

    distance = multiplier * atr_now
    if state["is_long"]:
        state["best_price"] = max(state["best_price"], bar.high)
        candidate = state["best_price"] - distance
        if candidate > state["stop_mid"]:
            state["stop_mid"] = candidate
            state["trailed"] = True
    else:
        state["best_price"] = min(state["best_price"], bar.low)
        candidate = state["best_price"] + distance
        if candidate < state["stop_mid"]:
            state["stop_mid"] = candidate
            state["trailed"] = True


def _close_trade(
    state: dict,
    bar: Candle,
    exit_mid: float,
    reason: str,
    costs: CostModel,
    fx: FxRates,
    result: BacktestResult,
) -> None:
    """Compute the full P&L breakdown and append the trade.

    The arithmetic, spelled out so it can be checked by hand (G-3):

        gross_quote = (exit_mid - entry_mid) * base_units_per_lot * lots     [long]
        spread      = spread_pips * pip_value_per_lot * lots
        net         = fx(gross_quote) - fx(spread) - commission - swap

    Entry fills at the ask and exit at the bid, so the two fills differ from the mids by
    exactly one full spread — which is why `spread` is subtracted once, not twice.
    """
    symbol = state["signal"].symbol
    symbol_costs = costs.symbols[symbol]
    lots = state["lots"]
    is_long = state["is_long"]

    direction_sign = 1.0 if is_long else -1.0
    units = symbol_costs.base_units_per_lot * lots

    # A round trip crosses the spread ONCE, split across the two fills — so the round trip's
    # cost is the mean of the spread at entry and the spread at exit. Each half is charged at
    # the moment it actually happened, which is the whole point: an entry at 21:00 UTC pays
    # the rollover spread, an exit at 21:00 pays it too, and holding straight through pays
    # neither (only swap, which is billed separately below).
    entry_pips = state.get("entry_spread_pips", costs.spread_pips(symbol))
    exit_pips = costs.spread_pips(symbol, bar.timestamp)
    round_trip_pips = (entry_pips + exit_pips) / 2.0

    # `gross` is the TRUE gross, before any cost — so that `net = gross - spread -
    # commission - swap` holds exactly, and `result.gross - result.costs == result.net`.
    # Folding the spread into gross would make that identity false and invite a
    # double-count by whoever reads it next.
    gross_quote = (exit_mid - state["entry_mid"]) * direction_sign * units
    spread_quote = round_trip_pips * symbol_costs.pip_value_per_lot * lots
    gross_account = fx.convert(gross_quote, symbol_costs.quote_currency)
    spread_account = fx.convert(spread_quote, symbol_costs.quote_currency)

    exit_half = exit_pips * symbol_costs.pip_size / 2.0
    exit_fill = exit_mid - exit_half if is_long else exit_mid + exit_half
    notional_quote = state["entry_mid"] * units

    commission = costs.commission_round_trip(symbol, lots, notional_quote)
    nights = _nights_between(state["entry_time"], bar.timestamp,
                             symbol_costs.swap_time_minutes_utc)
    # `CostModel.swap_cost` returns a SIGNED cashflow (negative = money out). It is
    # negated here so that every cost line on a Trade reads the same way — positive is
    # money out, negative is money in — which makes `net = gross - spread - commission -
    # swap` uniform and keeps a swap CREDIT (e.g. a USDJPY long) from arriving with the
    # opposite sign to the other two and inflating the result.
    swap = (
        -costs.swap_cost(
            symbol, lots, is_long=is_long, weekdays=nights, notional_quote=notional_quote
        )
        if nights
        else 0.0
    )
    net = gross_account - spread_account - commission - swap

    trade = Trade(
        symbol=symbol,
        strategy_id=state["signal"].strategy_id,
        direction=state["signal"].direction,
        lots=lots,
        entry_time=state["entry_time"],
        entry_mid=state["entry_mid"],
        entry_fill=state["entry_fill"],
        exit_time=bar.timestamp,
        exit_mid=exit_mid,
        exit_fill=exit_fill,
        stop_mid=state["stop_mid"],
        target_mid=state["target_mid"],
        exit_reason=reason,
        nights_held=nights,
        gross=gross_account,
        spread=spread_account,
        commission=commission,
        swap=swap,
        net=net,
        entry_spread_pips=entry_pips,
        exit_spread_pips=exit_pips,
        initial_stop_mid=state.get("initial_stop_mid", state["stop_mid"]),
    )
    result.trades.append(trade)

    held_hours = (bar.timestamp - state["entry_time"]).total_seconds() / 3600
    if held_hours > SUSPECT_GAP_HOURS:
        result.warnings.append(
            f"{symbol} {state['entry_time']:%Y-%m-%d}: trade held {held_hours:.0f}h — "
            f"check it does not span an archival gap (V30)"
        )
    state["trade"] = trade
