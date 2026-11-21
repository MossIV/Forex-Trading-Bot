"""Position sizing.

Spec references:
  - R-6.x  sizing from a risk budget, never from a lot guess
  - D-013  paper NZD 1,700 / live NZD 3,400
  - D-014  conservative leverage; margin <= 25% of equity

**Sizing is computed from the stop, not chosen.** The only honest inputs are the account
equity, the risk fraction, and the distance to the stop — a position is then whatever
those imply. Anything else is a lot size looking for a justification.

Two failure modes this refuses rather than absorbs:

* **A stop too tight for the size.** If the risk budget implies more than the broker's
  maximum lot, the trade is refused. Rounding *down* silently would under-risk the trade
  and quietly change the strategy's economics.
* **A stop of zero distance.** An infinite position size is not a rounding problem; it is
  a division by zero that must surface.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable

from costs.symbol_costs import SymbolCosts

__all__ = ["RiskBudget", "SizingDecision", "size_position", "risk_budget_sizing"]


@dataclass(frozen=True)
class RiskBudget:
    """How much of the account a single trade may put at risk."""

    risk_fraction: float = 0.005      # 0.5% of equity per trade
    max_lots: float = 100.0
    min_lots: float = 0.01
    lot_step: float = 0.01
    #: Hard ceiling on margin as a fraction of equity (D-014: <= 25%).
    max_margin_fraction: float = 0.25
    leverage: float = 20.0

    def __post_init__(self) -> None:
        if not 0 < self.risk_fraction <= 0.05:
            raise ValueError(
                f"risk_fraction {self.risk_fraction} is outside (0, 0.05]; risking more "
                f"than 5% of equity on one trade is not a sizing parameter"
            )


@dataclass(frozen=True)
class SizingDecision:
    approved: bool
    lots: float
    risk_amount: float               # account currency actually put at risk
    reason: str

    def describe(self) -> str:
        mark = "OK " if self.approved else "NO "
        return f"[{mark}] {self.lots:.2f} lots risking {self.risk_amount:.2f} — {self.reason}"


def risk_budget_sizing(
    budget: RiskBudget | None = None, *, fx: object | None = None
) -> "Callable[..., float]":
    """A ``Sizing`` callable that risks a fixed fraction of equity per trade.

    **Why this matters for the backtest, not just for live.** ``FixedLotSizing`` returns a
    constant and **ignores equity entirely**, so every trade risks a different amount whenever
    stops differ in distance. That makes the drawdown a consequence of the largest stop rather
    than of a risk decision — and it means "re-run at 0.20x" is a *rescaling*, not new
    evidence: the trades are identical, only the denominator changes.

    Risk-based sizing changes the trades themselves, so it is the first configuration here
    whose drawdown is actually managed rather than merely measured.

    Wraps :func:`size_position`, which already implements the budget arithmetic, the lot-step
    rounding and the margin ceiling (D-014). ``fx`` supplies the quote-to-account rate; without
    it every JPY pair is mispriced against an NZD account by roughly two orders of magnitude.
    """
    budget = budget or RiskBudget()

    def sizing(signal: object, candle: object, costs: object, equity: float) -> float:
        rate = 1.0
        if fx is not None:
            rate = float(fx.convert(1.0, costs.quote_currency))   # type: ignore[attr-defined]
        decision = size_position(
            equity=equity,
            entry_price=candle.close,          # type: ignore[attr-defined]
            stop_price=signal.suggested_sl,    # type: ignore[attr-defined]
            costs=costs,                       # type: ignore[arg-type]
            account_rate=rate,
            budget=budget,
        )
        # A refused size is zero lots, which the engine reads as "do not trade" — the same
        # convention the contract uses everywhere else.
        return decision.lots if decision.approved else 0.0

    return sizing


def size_position(
    *,
    equity: float,
    entry_price: float,
    stop_price: float,
    costs: SymbolCosts,
    account_rate: float = 1.0,
    budget: RiskBudget | None = None,
) -> SizingDecision:
    """Lots implied by the risk budget and the stop distance.

    ``account_rate`` converts one unit of the symbol's QUOTE currency into the account
    currency. Risk is measured in the account currency, so a stop distance in price has to
    be converted before it can be compared with an equity figure — skipping that step makes
    every JPY pair look arbitrarily cheap or expensive.

    ``entry_price`` and ``stop_price`` are MID prices. The real fill is worse than mid by
    half the spread on entry and half on exit, so the loss if stopped is slightly larger
    than the mid-to-mid distance; that additional cost is accounted for separately by the
    engine rather than folded in here.
    """
    budget = budget or RiskBudget()

    stop_distance = abs(entry_price - stop_price)
    if stop_distance <= 0:
        return SizingDecision(False, 0.0, 0.0,
                              "stop distance is zero — an infinite position size")

    risk_amount = equity * budget.risk_fraction
    # Loss per lot if the stop is hit, in the ACCOUNT currency.
    loss_per_lot = stop_distance * costs.base_units_per_lot * account_rate
    if loss_per_lot <= 0:
        return SizingDecision(False, 0.0, 0.0, "loss per lot computes to zero")

    raw_lots = risk_amount / loss_per_lot

    # Respect the broker's per-symbol lot bounds when present on the SymbolCosts record
    # (e.g. BlackBull SPX500/NAS100 have minVolume/lotSize = 0.10 lots; US500 = 0.001 lots),
    # falling back to budget defaults for synthetic records that omit volume limits.
    min_lots = costs.min_lots if costs.min_lots is not None else budget.min_lots
    lot_step = costs.lot_step if costs.lot_step is not None else budget.lot_step
    max_lots = (
        min(budget.max_lots, costs.max_lots)
        if costs.max_lots is not None
        else budget.max_lots
    )

    # Round DOWN to the broker's step — rounding up would oversize the risk.
    # Add 1e-12 before floor so exact decimal multiples like 0.3 / 0.1 (= 2.9999999999999996
    # in IEEE-754) do not drop a whole step due to binary representation error.
    stepped = round(math.floor((raw_lots / lot_step) + 1e-12) * lot_step, 10)
    if stepped < min_lots:
        return SizingDecision(
            False, 0.0, 0.0,
            f"{raw_lots:.4f} lots is below the {min_lots:g} minimum — the stop is "
            f"too wide for this account at this risk fraction",
        )
    if stepped > max_lots:
        return SizingDecision(
            False, 0.0, 0.0,
            f"{raw_lots:.2f} lots exceeds the {max_lots:g} maximum — the stop is too "
            f"tight for this account at this risk fraction",
        )

    # Margin ceiling (D-014).
    notional_quote = entry_price * costs.base_units_per_lot * stepped
    margin = notional_quote * account_rate / budget.leverage
    if margin > equity * budget.max_margin_fraction:
        affordable = (equity * budget.max_margin_fraction * budget.leverage
                      / (entry_price * costs.base_units_per_lot * account_rate))
        capped = round(math.floor((affordable / lot_step) + 1e-12) * lot_step, 10)
        if capped < min_lots:
            return SizingDecision(
                False, 0.0, 0.0,
                f"margin would exceed {budget.max_margin_fraction:.0%} of equity and the "
                f"capped size is below the minimum lot",
            )
        stepped = capped
        reason = (f"capped at {stepped:g} lots by the {budget.max_margin_fraction:.0%} "
                  f"margin ceiling")
    else:
        reason = (f"{stepped:g} lots at {budget.risk_fraction:.2%} risk over a "
                  f"{stop_distance / costs.pip_size:.1f}-pip stop")

    actual_risk = loss_per_lot * stepped
    return SizingDecision(True, stepped, actual_risk, reason)
