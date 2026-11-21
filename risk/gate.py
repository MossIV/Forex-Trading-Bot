"""The risk layer, running inside the backtest — the Phase-5 integration point.

**Why this module exists (D-066).** `risk/manager.py` and `risk/killswitch.py` were built and
unit-tested, and then nothing used them: the engine took a `sizing` callable and only one
script ever injected one. So every published result was produced with **no kill switch, no
margin veto, no spread veto and no rollover veto in force** — the 10%/15% halts were *measured*
by the worst-case gate (D-062) but never enforced, which means a 57% drawdown (D-065) is a path
the live system would have halted on long before. A limit that runs only in a unit test is not
a limit.

**What it can and cannot police, stated plainly.** The engine replays **one symbol at a time**
(and the scripts call it once per symbol, merging trades afterwards), so the *book-cumulative*
rules cannot be exercised here: correlated heat and `max_positions` need a time-interleaved
replay that does not exist yet, and with one position per symbol allowed, the engine's own
one-position rule already binds first. This gate therefore covers the rules that are decidable
from a single symbol's path:

* position sizing from the stop (a refusal is a veto, not a smaller trade)
* the graduated kill switch, including its size reduction
* the margin ceiling
* the rollover and weekly-open windows (R-4.4)
* the spread veto, against a **trailing** median
* one position per symbol, and the maximum-position count within the run

Interleaving the replay is the prerequisite for the book rules, and it changes every published
result, so it is deliberately not smuggled into this change.

**Default OFF.** `run_backtest(..., gate=None)` behaves exactly as before, so prior results stay
reproducible; a run opts in by constructing a gate.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Sequence

from costs.symbol_costs import SymbolCosts
from core.contracts import Candle, Direction
from risk.manager import Approval, OpenPosition, RiskManager, VetoCode
from risk.sizing import RiskBudget, size_position

__all__ = ["EntryRequest", "EntryOutcome", "RiskGate"]


@dataclass(frozen=True)
class EntryRequest:
    """Everything the risk layer may use to judge one proposed entry.

    A named dataclass rather than a positional tuple: five of these fields are floats or
    similar-typed values, and a positional signature of that length invites the silent
    mis-unpacking this project has already paid for (the `moments()` bug, D-061).
    """

    symbol: str
    direction: Direction
    entry_price: float
    stop_price: float | None
    when: datetime
    equity: float
    costs: SymbolCosts
    #: Bars up to and including the one being judged. The gate uses the tail of it for the
    #: trailing spread median, and excludes the current bar so the lookback is genuinely
    #: trailing rather than partly self-referential.
    history: Sequence[Candle] = ()
    previous_bar: datetime | None = None


@dataclass(frozen=True)
class EntryOutcome:
    """The verdict on one entry. ``lots`` is meaningful only when ``approved``."""

    approved: bool
    lots: float
    risk_amount: float
    code: str
    reason: str

    @classmethod
    def refuse(cls, code: VetoCode | str, reason: str) -> "EntryOutcome":
        return cls(False, 0.0, 0.0, code.value if isinstance(code, VetoCode) else code, reason)

    def describe(self) -> str:
        mark = "OK " if self.approved else "NO "
        return f"[{mark}] {self.lots:.2f} lots {self.risk_amount:+.2f} — {self.reason}"


class RiskGate:
    """Sizing plus every veto the manager knows, with the veto reasons counted.

    Counted, not merely applied: a run that trades less because of a veto is only explicable
    if the run says *which* veto and how often. "It made fewer trades" is not a finding.
    """

    def __init__(
        self,
        manager: RiskManager,
        *,
        budget: RiskBudget | None = None,
        trailing_window: int = 60,
        account_rate_for: "callable | None" = None,
    ) -> None:
        self.manager = manager
        self.budget = budget or RiskBudget()
        self.trailing_window = trailing_window
        self._account_rate_for = account_rate_for
        self.counts: Counter[str] = Counter()
        self.approved = 0
        self.positions = 0
        self._risk_by_symbol: dict[str, float] = {}

    # ------------------------------------------------------------------ #
    # Book maintenance — the engine telling us what it did
    # ------------------------------------------------------------------ #

    def equity_changed(self, equity: float) -> None:
        """Observe equity without advancing the kill switch's decision state.

        Observation only, deliberately: the peak must track every equity change (the engine
        calls this on each close), while the halt tiers should advance once per decision.
        """
        self.manager.kill_switch.drawdown(equity)

    def position_opened(self, symbol: str, direction: str, lots: float,
                        risk_amount: float) -> None:
        self.manager.add(OpenPosition(symbol, direction, lots, risk_amount))
        self._risk_by_symbol[symbol] = risk_amount
        self.positions += 1

    def position_closed(self, symbol: str, equity: float) -> None:
        self.manager.remove(symbol)
        self._risk_by_symbol.pop(symbol, None)
        self.equity_changed(equity)

    # ------------------------------------------------------------------ #
    # The decision
    # ------------------------------------------------------------------ #

    def evaluate(
        self,
        *,
        symbol: str,
        direction: Direction,
        entry_price: float,
        stop_price: float | None,
        when: datetime,
        equity: float,
        costs: SymbolCosts,
        history: Sequence[Candle] = (),
        previous_bar: datetime | None = None,
    ) -> EntryOutcome:
        """The engine-facing entry point: named arguments in, a verdict out.

        The engine passes plain ``core``/``costs`` values, so `backtest/engine.py` needs no
        import from `risk/` at all — it calls this by duck type. Keeping that boundary is why
        `EntryRequest` is built here rather than by the caller.
        """
        return self._decide(EntryRequest(
            symbol=symbol, direction=direction, entry_price=entry_price,
            stop_price=stop_price, when=when, equity=equity, costs=costs,
            history=history, previous_bar=previous_bar,
        ))

    def _decide(self, request: EntryRequest) -> EntryOutcome:
        """Size the position, then run it past every veto. Returns a refusal, never raises.

        **Sizing first, so the vetoes see real numbers.** Passing placeholder zeros to
        `evaluate` and sizing afterwards would make the margin and heat checks structurally
        unable to fire — a check that always passes, which is the defect this project keeps
        finding. The kill switch's own tier is decided inside `evaluate`, so it still outranks
        everything; the only cost of the ordering is a sizing calculation on an entry that is
        about to be refused.
        """
        if request.stop_price is None:
            self.counts[VetoCode.SIZING_REFUSED.value] += 1
            return EntryOutcome.refuse(VetoCode.SIZING_REFUSED,
                                       "no stop distance — sizing is undefined")

        # Sizing is derived from the stop, never chosen. `size_position` refuses a stop the
        # account cannot express, and a refusal here must stay a refusal: rounding up to the
        # 0.01-lot minimum to "make the trade happen" multiplies the risk by 3-9x.
        rate = self._rate(request)
        decision = size_position(
            equity=request.equity,
            entry_price=request.entry_price,
            stop_price=request.stop_price,
            costs=request.costs,
            account_rate=rate,
            budget=self.budget,
        )
        if not decision.approved:
            self.counts[VetoCode.SIZING_REFUSED.value] += 1
            return EntryOutcome.refuse(VetoCode.SIZING_REFUSED, decision.reason)

        parsed = self.manager.evaluate(
            symbol=request.symbol,
            direction=request.direction.value,
            equity=request.equity,
            lots=decision.lots,
            risk_amount=decision.risk_amount,
            entry_price=request.entry_price,
            when=request.when,
            previous_bar=request.previous_bar,
            live_spread_pips=self._live_spread(request),
            trailing_spread_pips=self._trailing_spread(request),
            account_rate=rate,
        )
        if not parsed.approved:
            self.counts[parsed.code.value if parsed.code else "vetoed"] += 1
            return EntryOutcome.refuse(parsed.code or "vetoed", parsed.reason)

        # **The kill switch's size factor must be applied, not merely carried.** A `caution`
        # tier that returns 0.75 and is then ignored is the "accepted and ignored parameter"
        # failure: the veto log would show a reduction that never reached a position.
        eff_min = request.costs.min_lots if request.costs.min_lots is not None else self.budget.min_lots
        eff_step = request.costs.lot_step if request.costs.lot_step is not None else self.budget.lot_step
        lots = self._stepped(decision.lots * parsed.size_factor, step=eff_step)
        if lots < eff_min:
            self.counts[VetoCode.SIZING_REFUSED.value] += 1
            return EntryOutcome.refuse(
                VetoCode.SIZING_REFUSED,
                f"kill switch is {parsed.kill_state} (x{parsed.size_factor:.2f}), which puts "
                f"{decision.lots:g} lots below the {eff_min:g} minimum",
            )

        risk_amount = decision.risk_amount * (lots / decision.lots) if decision.lots else 0.0
        self.approved += 1
        return EntryOutcome(True, lots, risk_amount, "",
                            f"{decision.reason}; state {parsed.kill_state}")

    # ------------------------------------------------------------------ #
    # Inputs
    # ------------------------------------------------------------------ #

    def _stepped(self, lots: float, *, step: float | None = None) -> float:
        """Round DOWN to the broker's lot step. Rounding up oversizes the risk."""
        lot_step = self.budget.lot_step if step is None else step
        return round(math.floor((lots / lot_step) + 1e-12) * lot_step, 10)

    def _rate(self, request: EntryRequest) -> float:
        """Units of account currency per unit of the symbol's QUOTE currency.

        Without a conversion the risk layer compares a stop distance in JPY against an NZD
        equity figure, which changes the size by two orders of magnitude rather than by a few
        percent. ``RiskManager`` carries a single ``account_rate``; pass ``account_rate_for``
        to do it per currency, which is what a live fx table needs.
        """
        if self._account_rate_for is not None:
            return float(self._account_rate_for(request.costs.quote_currency))
        return float(self.manager.account_rate)

    def _live_spread(self, request: EntryRequest) -> float:
        return self.manager.costs.spread_pips(request.symbol, request.when)

    def _trailing_spread(self, request: EntryRequest) -> float | None:
        """Median spread over the trailing window, EXCLUDING the bar being judged.

        Excluding the current bar is what makes this a comparison against history rather than
        against itself. Returns ``None`` when there is not enough history to have an opinion —
        and the manager treats ``None`` as "no spread rule", which is honest: a median of two
        bars is not a trailing median.
        """
        window = list(request.history[: -1])[-self.trailing_window:]
        if len(window) < 2:
            return None
        return statistics.median(
            self.manager.costs.spread_pips(request.symbol, bar.timestamp) for bar in window
        )

    # ------------------------------------------------------------------ #
    # Reporting
    # ------------------------------------------------------------------ #

    def report(self) -> str:
        total = sum(self.counts.values())
        if not total:
            return (f"risk gate: {self.approved} entries approved, 0 refused, "
                    f"{self.positions} positions opened")
        lines = [f"risk gate: {self.approved} approved, {total} refused "
                 f"({self.positions} positions opened)"]
        for code, count in self.counts.most_common():
            lines.append(f"    {count:>5}  {code}")
        return "\n".join(lines)
