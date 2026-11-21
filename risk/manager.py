"""The risk manager: every veto, in one place, each with a reason.

Spec references:
  - R-4.4  spread filter (reject when spread exceeds ~2x the trailing median) and no market
           orders during the rollover window or the first 30 minutes of the weekly open
  - R-6.x  correlated-book heat, margin ceiling, graduated kill-switch
  - D-014  margin <= 25% of equity
  - D-016  the universe was pruned for correlation; the survivors are still correlated

**A veto with no reason is indistinguishable from a bug.** Every rejection carries a
machine-readable code and a sentence, so a run that never trades can be diagnosed instead
of guessed at — the prior project lost time to exactly that.

Heat is *correlation-adjusted*. Four positions in four correlated pairs is not four
independent bets; treating it as such is how a book takes 4x the intended risk while every
per-trade limit looks satisfied.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Mapping

from costs.model import CostModel
from costs.symbol_costs import SymbolCosts
from core.trading_windows import is_rollover, is_week_open_bar
from risk.killswitch import KillDecision, KillSwitch

__all__ = [
    "VetoCode",
    "Approval",
    "OpenPosition",
    "RiskLimits",
    "RiskManager",
    "DEFAULT_CORRELATIONS",
]

#: Correlations between the surviving universe (D-016). The pruned pairs were dropped for
#: being worse than these, so the same mechanism that justified the prune is what must
#: police it. Unlisted pairs default to 0.0 and that default is *optimistic*, which is why
#: :meth:`RiskManager.heat` reports which pairs it had no figure for.
DEFAULT_CORRELATIONS: dict[tuple[str, str], float] = {
    ("EURUSD", "GBPUSD"): 0.80,     # D-016: measured
    ("EURUSD", "EURJPY"): 0.45,     # EUR leg
    ("GBPUSD", "EURJPY"): 0.40,
    ("AUDUSD", "USDCAD"): 0.35,     # both USD-commodity
    ("USDJPY", "EURJPY"): 0.55,     # JPY leg
}


class VetoCode(str, Enum):
    KILL_SWITCH = "kill_switch"
    SPREAD_TOO_WIDE = "spread_too_wide"
    ROLLOVER_WINDOW = "rollover_window"
    WEEKLY_OPEN = "weekly_open"
    MAX_POSITIONS = "max_positions"
    HEAT_EXCEEDED = "heat_exceeded"
    MARGIN_EXCEEDED = "margin_exceeded"
    SIZING_REFUSED = "sizing_refused"
    DUPLICATE_SYMBOL = "duplicate_symbol"


@dataclass(frozen=True)
class Approval:
    approved: bool
    reason: str
    code: VetoCode | None = None
    size_factor: float = 1.0
    kill_state: str = "normal"

    def describe(self) -> str:
        mark = "APPROVE" if self.approved else "VETO   "
        tag = f" [{self.code.value}]" if self.code else ""
        return f"{mark}{tag} {self.reason}"


@dataclass(frozen=True)
class OpenPosition:
    symbol: str
    direction: str                # 'long' | 'short'
    lots: float
    risk_amount: float            # account currency at risk if the stop is hit


@dataclass(frozen=True)
class RiskLimits:
    """Every cap, in one place, so the book's constraints are readable at a glance."""

    max_positions: int = 4
    #: Total correlation-adjusted heat, as a fraction of equity.
    max_heat_fraction: float = 0.02
    max_margin_fraction: float = 0.25          # D-014
    #: The assumed account leverage, used to turn notional into margin. **One definition,**
    #: shared with `RiskBudget.leverage` in `risk/sizing.py`: when the two disagreed — this
    #: layer hardcoded 20.0 while the sizer's was configurable — the sizer would cap at one
    #: ceiling and the manager would veto against another, so whichever ran first decided the
    #: outcome and the other was dead code. `test_the_two_margin_ceilings_agree` pins them.
    leverage: float = 20.0
    max_positions_per_symbol: int = 1
    #: Reject when the live spread exceeds this multiple of its trailing median (R-4.4).
    spread_multiple: float = 2.0
    trailing_spread_window: int = 60           # bars
    #: No market orders within this many minutes either side of the swap rollover (R-4.4).
    rollover_minutes: int = 10
    weekly_open_minutes: int = 30
    #: A gap longer than this marks a week boundary rather than an intraday pause.
    week_gap_hours: float = 48.0


class RiskManager:
    """Sizes, caps and vetoes. The only component allowed to approve an order."""

    def __init__(
        self,
        *,
        cost_model: CostModel,
        limits: RiskLimits | None = None,
        kill_switch: KillSwitch | None = None,
        correlations: Mapping[tuple[str, str], float] | None = None,
        account_rate: float = 1.0,
    ) -> None:
        self.costs = cost_model
        self.limits = limits or RiskLimits()
        self.kill_switch = kill_switch or KillSwitch()
        self.correlations = dict(correlations or DEFAULT_CORRELATIONS)
        self.account_rate = account_rate
        self.open_positions: list[OpenPosition] = []

    # ------------------------------------------------------------------ #
    # Correlation-adjusted heat
    # ------------------------------------------------------------------ #

    def correlation(self, a: str, b: str) -> float:
        return self.correlations.get((a, b), self.correlations.get((b, a), 0.0))

    def heat(self, positions: list[OpenPosition], equity: float,
             candidate: OpenPosition | None = None) -> tuple[float, float]:
        """Return ``(heat, correlated_extra)`` as fractions of equity.

        Base heat is the sum of per-position risk. The extra term adds, for each *pair* of
        positions, ``corr x min(risk_i, risk_j)`` — so two highly correlated positions at
        0.5% each count as substantially more than two independent ones. Without this, the
        per-trade limit is satisfied while the book carries far more than intended.
        """
        book = list(positions) + ([candidate] if candidate else [])
        base = sum(p.risk_amount for p in book) / equity if equity > 0 else 0.0
        extra = 0.0
        for i in range(len(book)):
            for j in range(i + 1, len(book)):
                corr = self.correlation(book[i].symbol, book[j].symbol)
                if corr:
                    extra += corr * min(book[i].risk_amount, book[j].risk_amount)
        extra = extra / equity if equity > 0 else 0.0
        return base, extra

    def missing_correlations(self, positions: list[OpenPosition]) -> list[tuple[str, str]]:
        """Pairs the heat calculation had no figure for — the optimistic default."""
        gaps: list[tuple[str, str]] = []
        for i in range(len(positions)):
            for j in range(i + 1, len(positions)):
                a, b = positions[i].symbol, positions[j].symbol
                if (a, b) not in self.correlations and (b, a) not in self.correlations:
                    gaps.append((a, b))
        return gaps

    # ------------------------------------------------------------------ #
    # Time-based rules (R-4.4)
    # ------------------------------------------------------------------ #

    def in_rollover_window(self, when: datetime, costs: SymbolCosts) -> bool:
        """True within ``rollover_minutes`` of the symbol's swap time.

        Delegates to :mod:`core.trading_windows` so the backtester and live cannot drift
        apart — a backtest that trades through a window live refuses would overstate what
        the system can achieve. The swap time itself is a **fixed** minutes-past-UTC-midnight
        (measured as 1260 = 21:00 UTC), while the broker's *day boundary* moves with New York
        DST (D-034); D-040 records that tension, and the fixed field is what the broker
        charges on, so the window follows it.
        """
        return is_rollover(when, costs, margin_minutes=self.limits.rollover_minutes)

    def in_weekly_open_window(self, when: datetime, previous: datetime | None) -> bool:
        """True on the first bar after a weekend-scale gap.

        Detected from the **data** rather than a hardcoded weekday, because the week opens at
        the broker's rollover (Sunday 17:00 New York) and that instant moves with DST.
        """
        return is_week_open_bar(when, previous, gap_hours=self.limits.week_gap_hours)

    # ------------------------------------------------------------------ #
    # The decision
    # ------------------------------------------------------------------ #

    def evaluate(
        self,
        *,
        symbol: str,
        direction: str,
        equity: float,
        lots: float,
        risk_amount: float,
        entry_price: float,
        when: datetime,
        previous_bar: datetime | None = None,
        live_spread_pips: float | None = None,
        trailing_spread_pips: float | None = None,
        account_rate: float | None = None,
    ) -> Approval:
        """Approve or veto one proposed entry. Order of checks is deliberate."""
        symbol = symbol.upper()
        costs = self.costs.symbols.get(symbol)
        if costs is None:
            return Approval(False, f"{symbol} has no cost parameters", VetoCode.SIZING_REFUSED)

        # 1. The kill-switch outranks everything: if the book is being wound down, no
        #    argument about a good-looking setup is relevant.
        kill: KillDecision = self.kill_switch.evaluate(equity)
        if not kill.allow_new_entries:
            return Approval(False, kill.reason, VetoCode.KILL_SWITCH,
                            kill.size_factor, kill.state.value)

        # 2. Never trade a blown-out spread (R-4.4).
        if live_spread_pips is not None and trailing_spread_pips:
            if live_spread_pips > self.limits.spread_multiple * trailing_spread_pips:
                return Approval(
                    False,
                    f"spread {live_spread_pips:.2f} pips exceeds "
                    f"{self.limits.spread_multiple:.1f}x the trailing median "
                    f"({trailing_spread_pips:.2f})",
                    VetoCode.SPREAD_TOO_WIDE, kill.size_factor, kill.state.value,
                )

        # 3. The rollover window, and the weekly open (R-4.4).
        if self.in_rollover_window(when, costs):
            return Approval(False, f"{when:%H:%M} UTC is inside the rollover window",
                            VetoCode.ROLLOVER_WINDOW, kill.size_factor, kill.state.value)
        if self.in_weekly_open_window(when, previous_bar):
            return Approval(False, "first bars of the weekly open",
                            VetoCode.WEEKLY_OPEN, kill.size_factor, kill.state.value)

        # 4. One position per symbol.
        same_symbol = [p for p in self.open_positions if p.symbol == symbol]
        if len(same_symbol) >= self.limits.max_positions_per_symbol:
            return Approval(False, f"already holding {symbol}",
                            VetoCode.DUPLICATE_SYMBOL, kill.size_factor, kill.state.value)

        # 5. Position count.
        if len(self.open_positions) >= self.limits.max_positions:
            return Approval(
                False,
                f"{len(self.open_positions)} open positions is the "
                f"{self.limits.max_positions} maximum",
                VetoCode.MAX_POSITIONS, kill.size_factor, kill.state.value,
            )

        # 6. Correlation-adjusted heat.
        candidate = OpenPosition(symbol, direction, lots, risk_amount)
        base, extra = self.heat(self.open_positions, equity, candidate)
        total = base + extra
        if total > self.limits.max_heat_fraction:
            gaps = self.missing_correlations(self.open_positions + [candidate])
            note = (f"; no correlation figure for {gaps}" if gaps else "")
            return Approval(
                False,
                f"heat {total:.2%} (base {base:.2%} + correlation {extra:.2%}) exceeds "
                f"{self.limits.max_heat_fraction:.2%}{note}",
                VetoCode.HEAT_EXCEEDED, kill.size_factor, kill.state.value,
            )

        # 7. Margin (D-014).
        rate = self.account_rate if account_rate is None else float(account_rate)
        notional = entry_price * costs.base_units_per_lot * lots
        margin = notional * rate / self.limits.leverage
        if equity > 0 and margin > equity * self.limits.max_margin_fraction:
            return Approval(
                False,
                f"margin {margin:.2f} exceeds {self.limits.max_margin_fraction:.0%} of "
                f"equity {equity:.2f}",
                VetoCode.MARGIN_EXCEEDED, kill.size_factor, kill.state.value,
            )

        return Approval(True, f"cleared; heat {total:.2%}, state {kill.state.value}",
                        None, kill.size_factor * 1.0, kill.state.value)

    # ------------------------------------------------------------------ #
    # Book maintenance
    # ------------------------------------------------------------------ #

    def add(self, position: OpenPosition) -> None:
        self.open_positions.append(position)

    def remove(self, symbol: str) -> None:
        self.open_positions = [p for p in self.open_positions if p.symbol != symbol.upper()]

    def book_summary(self, equity: float) -> str:
        base, extra = self.heat(self.open_positions, equity)
        gaps = self.missing_correlations(self.open_positions)
        return (f"{len(self.open_positions)} positions, heat {base:.2%} "
                f"(+{extra:.2%} correlation)"
                + (f", UNCORRELATED ASSUMPTION for {gaps}" if gaps else ""))
