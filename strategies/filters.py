"""Signal filters: the levers that attack a measured cost problem.

Phase 3 measured three things that define the search:

* **Costs are 115–132% of gross P&L.** The strategies have a real positive edge and still
  lose. So the problem is not signal quality — it is that each signal is too small to pay
  for itself.
* **Swap is 40–46% of all costs**, on 3,656 of 4,742 trades held overnight.
* **Turnover is 4,742 trades** over 5.5 years across six pairs.

Three filters follow directly, each answering one of those numbers:

``MinimumOpportunityFilter``
    Reject a signal whose target is not a large enough multiple of what the round trip
    costs. This is the direct test of "the edge is real but too small to pay for itself".

``CarryFilter``
    Reject a signal whose direction pays negative carry, since carry is the largest single
    cost. A carry-positive side is not a *better* signal — it is the same signal without a
    bill attached.

``MaxHoldFilter``
    Reject signals in a strategy that would otherwise sit through many rollovers. Paired
    with a time stop in the engine, this caps the swap bill directly.

**On discipline.** Every configuration tested raises the deflated-Sharpe bar for every other
one. A large grid is therefore self-defeating: it cannot manufacture a pass, only make one
harder. These filters are structural changes with a stated reason, not a sweep — and each
one is recorded in the trial ledger whether it helps or not.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from core.contracts import Candle, Direction, Signal, Timeframe
from costs.model import CostModel
from costs.symbol_costs import SymbolCosts
from strategies.base import Strategy

__all__ = [
    "FilterVerdict",
    "StrategyFilter",
    "MinimumOpportunityFilter",
    "CarryFilter",
    "FilteredStrategy",
]


@dataclass(frozen=True)
class FilterVerdict:
    allowed: bool
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)


class StrategyFilter(ABC):
    """Decides whether a signal survives. Must explain itself either way."""

    name = "filter"

    @abstractmethod
    def judge(self, signal: Signal, candle: Candle) -> FilterVerdict:
        ...

    def describe(self) -> str:
        return self.name


class MinimumOpportunityFilter(StrategyFilter):
    """Reject a signal whose reward is too small a multiple of its round-trip cost.

    Everything is expressed **in pips**, which is what makes it comparable across pairs:

        cost_pips   = spread_pips + commission_pips + expected_swap_pips
        reward_pips = |target - entry| / pip_size

    ``commission_pips`` comes from converting the commission into pips via the pip value,
    so a JPY pair and a USD pair are measured on the same scale. This is what makes the
    filter pair-agnostic rather than needing a different threshold per symbol.
    """

    name = "minimum_opportunity"

    def __init__(
        self,
        costs: CostModel,
        *,
        min_reward_cost_ratio: float = 8.0,
        expected_nights: float = 1.0,
    ) -> None:
        self.costs = costs
        self.ratio = min_reward_cost_ratio
        self.expected_nights = expected_nights

    def cost_pips(self, symbol: str, *, lots: float = 0.01, notional_quote: float = 0.0) -> float:
        """Round-trip cost in pips: spread + commission + expected carry.

        Converting commission into pips via the pip value is what makes the threshold
        pair-agnostic: a JPY pair and a USD pair end up on the same scale, so one ratio
        works for both.
        """
        symbol_costs: SymbolCosts = self.costs.symbols[symbol]
        spread = self.costs.spread_pips(symbol)

        # Commission in account currency, then back into pips through the pip value (also
        # converted to the account currency, so the units cancel).
        commission_account = self.costs.commission_round_trip(
            symbol, lots, notional_quote=notional_quote
        )
        pip_value_account = symbol_costs.pip_value_per_lot * self.costs.fx.rates.get(
            symbol_costs.quote_currency, 1.0
        )
        commission_pips = commission_account / pip_value_account if pip_value_account else 0.0

        # Carry: the size of the overnight charge, whichever side is worse.
        carry = max(abs(symbol_costs.swap_long), abs(symbol_costs.swap_short))
        return spread + commission_pips + carry * self.expected_nights

    def judge(self, signal: Signal, candle: Candle) -> FilterVerdict:
        symbol_costs = self.costs.symbols.get(signal.symbol)
        if symbol_costs is None:
            return FilterVerdict(False, f"no cost parameters for {signal.symbol}")

        entry = candle.close
        target = signal.suggested_tp
        if target is None:
            return FilterVerdict(False, "signal has no target")

        reward_pips = abs(target - entry) / symbol_costs.pip_size
        notional_quote = entry * symbol_costs.base_units_per_lot * 0.01
        cost = self.cost_pips(signal.symbol, notional_quote=notional_quote)
        required = self.ratio * cost

        verdict = reward_pips >= required
        return FilterVerdict(
            verdict,
            (f"reward {reward_pips:.1f} pips vs required {required:.1f} "
             f"({self.ratio:.0f}x cost of {cost:.2f})"),
            {"reward_pips": reward_pips, "cost_pips": cost, "required_pips": required},
        )


class CarryFilter(StrategyFilter):
    """Reject a signal whose direction pays negative carry.

    Carry was measured at **40–46% of all costs**. This is the same signal with the bill
    removed, not a different signal — so if the edge is real, removing 40% of the cost
    should move net P&L towards positive without changing the gross distribution much.

    A ``min_swap_pips`` of 0 keeps only the carry-positive side. A small negative tolerance
    allows a signal that pays a trivial amount of carry, which matters for pairs whose
    *both* sides are negative (AUDUSD: −0.05 / −0.29 — the long side is nearly free).
    """

    name = "carry"

    def __init__(self, costs: CostModel, *, min_swap_pips: float = 0.0) -> None:
        self.costs = costs
        self.min_swap_pips = min_swap_pips

    def judge(self, signal: Signal, candle: Candle) -> FilterVerdict:
        symbol_costs = self.costs.symbols.get(signal.symbol)
        if symbol_costs is None:
            return FilterVerdict(False, f"no cost parameters for {signal.symbol}")

        is_long = signal.direction is Direction.LONG
        swap = symbol_costs.swap_equivalent_pips(is_long=is_long, price=candle.close)
        allowed = swap >= self.min_swap_pips
        side = "long" if is_long else "short"
        return FilterVerdict(
            allowed,
            f"{side} carry {swap:+.2f} pips vs floor {self.min_swap_pips:+.2f}",
            {"swap_pips": swap, "direction": side},
        )


class FilteredStrategy(Strategy):
    """Wraps a strategy and applies filters to everything it emits.

    The wrapper reports WHY it dropped a signal rather than silently returning nothing. A
    filter that quietly rejects 99% of signals is indistinguishable from a broken strategy,
    and the prior project lost time to exactly that.
    """

    def __init__(self, base: Strategy, filters: list[StrategyFilter], **kwargs: Any) -> None:
        super().__init__(symbols=base.symbols, timeframe=base.timeframe, params=kwargs or None)
        self.base = base
        self.filters = filters
        self.name = f"{base.name}+{'+'.join(f.name for f in filters)}"
        self.rejected: dict[str, int] = {}

    def get_required_history_length(self) -> int:
        return self.base.get_required_history_length()

    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        out: list[Signal] = []
        for signal in self.base.on_bar(candle, history):
            blocked = None
            for strategy_filter in self.filters:
                verdict = strategy_filter.judge(signal, candle)
                if not verdict.allowed:
                    blocked = (strategy_filter.name, verdict)
                    break
            if blocked is None:
                out.append(signal)
            else:
                key = f"{blocked[0]}: {blocked[1].reason.split(' vs ')[0]}"
                self.rejected[key] = self.rejected.get(key, 0) + 1
        return out

    def on_init(self, context: Any) -> None:
        self.base.on_init(context)

    def describe(self) -> str:
        return (f"{self.name} over {self.base.name}; rejected: "
                f"{dict(sorted(self.rejected.items(), key=lambda kv: -kv[1])[:5])}")
