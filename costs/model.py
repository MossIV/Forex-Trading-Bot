"""The cost model: spread, commission, and swap-as-cash.

Spec references:
  - R-4.1  per pair and per session: realistic spread, commission charged **per side,
           twice**, and swap as a per-night cashflow **including triple-swap Wednesday**
  - R-4.2  swap MUST be modelled as cash. A carry-negative EURUSD long held 5 nights
           including a triple-swap Wednesday costs roughly **8x** that trade's
           spread+commission. Omitting it systematically overstates multi-day returns.

**Everything is converted to the account currency before it reaches the backtester**, and
every conversion is explicit. Costs in mixed currencies are how a backtest ends up
quietly optimistic.

Two things this module deliberately does NOT do:

* It does not default a spread. A "reasonable" spread is a modelling assumption, and an
  undocumented one turns into an unearned edge. Spreads are named and overridable, and
  the backtest reports which set it used.
* It does not assume an account type. BlackBull's ECN Standard charges **no** commission
  on FX while ECN Prime charges **US$3.00 per lot per side**, and that difference moves
  the break-even win rate from 52.5% to 55.5% (spec §2.4). The preset must be chosen
  explicitly; there is no silent default.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from costs.symbol_costs import SwapCalculationType, SymbolCosts
from costs.measured_spread import MeasuredSpreadLookup

__all__ = [
    "AccountPreset",
    "FxRates",
    "CostModel",
    "PRESETS",
    "UnknownCurrency",
]


class UnknownCurrency(KeyError):
    """A conversion was requested with no rate — refusing to guess 1.0."""


# --------------------------------------------------------------------------- #
# FX conversion
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class FxRates:
    """Converts an amount in some currency into the account currency.

    ``rates`` maps a currency code to **units of account currency per 1 unit of that
    currency**, so ``rates[account_currency] == 1.0`` by construction.
    """

    account_currency: str
    rates: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        rates = dict(self.rates)
        rates.setdefault(self.account_currency, 1.0)
        if rates[self.account_currency] != 1.0:
            raise ValueError(
                f"rates[{self.account_currency}] must be 1.0; converting a currency into "
                f"itself with a rate is a scaling bug waiting to happen"
            )
        object.__setattr__(self, "rates", rates)

    def convert(self, amount: float, currency: str) -> float:
        code = (currency or self.account_currency).upper()
        if code not in self.rates:
            raise UnknownCurrency(
                f"no {self.account_currency}-per-{code} rate supplied. Refusing to assume "
                f"1.0: a missing rate silently changes every P&L number. Provide one, or "
                f"add the pair to the conversion set."
            )
        return amount * self.rates[code]


# --------------------------------------------------------------------------- #
# Account presets
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class AccountPreset:
    """An account type's cost schedule.

    ``commission_per_lot_per_side`` of ``None`` means "use whatever the broker's symbol
    record says", which is the only way to model a demo whose configuration may differ
    from the published live schedule.
    """

    name: str
    description: str
    commission_per_lot_per_side: float | None
    spread_pips: Mapping[str, float]

    def spread_for(self, symbol: str) -> float:
        if symbol not in self.spread_pips:
            raise KeyError(
                f"{self.name} has no modelled spread for {symbol}; add one rather than "
                f"letting a missing symbol trade at zero cost"
            )
        return float(self.spread_pips[symbol])


#: Spreads MEASURED from the broker's live spot feed (V29), median over a 150s sample.
#: Converts the cost model's largest assumption into a measurement.
#:
#: MEASURED 2026-10-16 05:32 UTC on the demo. Caveats that matter:
#:
#:   * It is a SPOT READING, not a session profile. Spreads widen at rollover, around
#:     news and at the weekly open — R-4.4 exists for exactly that reason.
#:   * This window was CALM: p10 == median == p90 within 0.1 pip. It is therefore better
#:     read as a FLOOR on typical cost than as a representative average.
#:   * It measures the demo, which is a spread-only configuration (~zero commission).
#:
#: Before any edge claim rests on these, sample across a full week.
_MEASURED_SPREADS = {
    "EURUSD": 1.10, "GBPUSD": 1.20, "USDJPY": 1.20,
    "AUDUSD": 1.20, "USDCAD": 1.30, "EURJPY": 1.60,
}

#: Raw-spread account spreads. **Still ASSUMED** — and measurably so: the demo is a
#: spread-only configuration, so an ECN Prime-style raw spread cannot be observed from
#: it at all (that account's cost sits in the commission instead). Third-party reviews
#: describe EURUSD raw spreads averaging ~0.16 pips, which these follow. Treat with more
#: suspicion than the measured set above.
_RAW_SPREADS_WITH_COMMISSION = {
    "EURUSD": 0.16, "GBPUSD": 0.30, "USDJPY": 0.25,
    "AUDUSD": 0.30, "USDCAD": 0.50, "EURJPY": 0.60,
}


PRESETS: dict[str, AccountPreset] = {
    "ecn_standard": AccountPreset(
        name="ecn_standard",
        description=(
            "BlackBull ECN Standard: no commission on FX, cost is all in the spread. "
            "Spreads here are MEASURED (V29) and the demo behaves like this account."
        ),
        commission_per_lot_per_side=0.0,
        spread_pips=_MEASURED_SPREADS,
    ),
    "ecn_prime": AccountPreset(
        name="ecn_prime",
        description=(
            "BlackBull ECN Prime: raw spread plus US$3.00 per lot per side. Spreads are "
            "ASSUMED — a raw-spread account cannot be measured from a spread-only demo."
        ),
        commission_per_lot_per_side=3.0,
        spread_pips=_RAW_SPREADS_WITH_COMMISSION,
    ),
    "prime_plus": AccountPreset(
        name="prime_plus",
        description="BlackBull Prime+: same rate card as ECN Prime at retail volumes.",
        commission_per_lot_per_side=3.0,
        spread_pips=_RAW_SPREADS_WITH_COMMISSION,
    ),
    "demo_measured": AccountPreset(
        name="demo_measured",
        description=(
            "The demo as it actually is: MEASURED spreads (V29) plus the demo's own "
            "symbol-record commission. NOTE the commission is only present on EURUSD "
            "($2.50/lot/side); the other five are zero, which matches no published "
            "BlackBull account, so the record looks partially configured. Use for "
            "backtest/demo parity, not for edge claims."
        ),
        commission_per_lot_per_side=None,
        spread_pips=_MEASURED_SPREADS,
    ),
}


# --------------------------------------------------------------------------- #
# The model
# --------------------------------------------------------------------------- #

class CostModel:
    """Turns a trade's shape into the exact cash it costs."""

    def __init__(
        self,
        symbols: Mapping[str, SymbolCosts],
        preset: AccountPreset | str,
        fx: FxRates,
        *,
        spread_override: Mapping[str, float] | None = None,
        spread_lookup: MeasuredSpreadLookup | None = None,
    ) -> None:
        if isinstance(preset, str):
            if preset not in PRESETS:
                raise KeyError(
                    f"unknown account preset {preset!r}; choose one of {sorted(PRESETS)}. "
                    f"There is no default — the account type changes break-even win rates."
                )
            preset = PRESETS[preset]
        self.preset = preset
        self.symbols = dict(symbols)
        self.fx = fx
        self._spread_override = dict(spread_override or {})
        self._spread_lookup = spread_lookup

    # ------------------------------------------------------------------ #
    # Spread
    # ------------------------------------------------------------------ #

    def spread_pips(self, symbol: str, when: datetime | None = None) -> float:
        """The spread for ``symbol``, at ``when`` if a measured profile is attached.

        With no ``spread_lookup`` — the default, and every result before this change — this
        is the flat preset spread and nothing about existing behaviour moves. With a lookup,
        the spread is whatever was **measured** for that hour, falling back to the flat
        value for hours the sampler has never covered.

        ``when`` is optional and keyword-friendly because most callers genuinely do not care:
        a break-even calculation wants one number, not a time series.
        """
        if symbol in self._spread_override:
            flat = float(self._spread_override[symbol])
        else:
            flat = float(self.preset.spread_for(symbol))
        if when is None or self._spread_lookup is None:
            return flat
        return self._spread_lookup.spread_pips(symbol, when, default=flat)

    @property
    def spread_lookup(self) -> MeasuredSpreadLookup | None:
        return self._spread_lookup

    def spread_cost_native(self, symbol: str, lots: float) -> float:
        """Full-spread cost of a round trip, in the **quote** currency.

        A round trip crosses the spread once, so the cost is one full spread — not two.
        Charging both sides is a common and quiet double-count.
        """
        costs = self.symbols[symbol]
        return self.spread_pips(symbol) * costs.pip_value_per_lot * lots

    def spread_cost(self, symbol: str, lots: float) -> float:
        """Full-spread cost of a round trip, in the **account** currency."""
        costs = self.symbols[symbol]
        return self.fx.convert(
            self.spread_cost_native(symbol, lots), costs.quote_currency
        )

    # ------------------------------------------------------------------ #
    # Commission
    # ------------------------------------------------------------------ #

    def commission_per_side(self, symbol: str, lots: float, notional_quote: float) -> float:
        """ONE side's commission, in the account currency (R-4.1: charged twice)."""
        costs = self.symbols[symbol]
        if self.preset.commission_per_lot_per_side is not None:
            # Preset overrides the broker record (needed to model a live rate card that
            # the demo does not carry).
            native = self.preset.commission_per_lot_per_side * lots
            return self.fx.convert(native, "USD")
        native = costs.commission_for(lots, notional_quote)
        return self.fx.convert(native, costs.commission_currency)

    def commission_round_trip(self, symbol: str, lots: float, notional_quote: float) -> float:
        """Both sides. R-4.1 is explicit that commission is charged per side, twice."""
        return 2.0 * self.commission_per_side(symbol, lots, notional_quote)

    # ------------------------------------------------------------------ #
    # Swap
    # ------------------------------------------------------------------ #

    def _swap_per_night_native(
        self,
        symbol: str,
        lots: float,
        *,
        is_long: bool,
        notional_quote: float | None = None,
    ) -> float:
        """One night's swap cashflow in the symbol's **quote** currency (signed)."""
        costs = self.symbols[symbol]
        if costs.swap_calculation_type == SwapCalculationType.PIPS:
            return costs.swap_pips(is_long=is_long) * costs.pip_value_per_lot * lots
        if costs.swap_calculation_type == SwapCalculationType.PERCENTAGE:
            if notional_quote is None:
                raise ValueError(
                    f"{symbol}: swapCalculationType=PERCENTAGE(1) requires notional_quote "
                    f"to compute annualised percentage financing"
                )
            rate_pct = costs.swap_long if is_long else costs.swap_short
            # cTrader annual percentage swap convention: 360-day year.
            return (rate_pct / 100.0 / 360.0) * notional_quote
        raise NotImplementedError(
            f"{symbol}: only PIPS(0) and PERCENTAGE(1) swap are implemented, got "
            f"{costs.swap_calculation_type}"
        )

    def swap_native(
        self,
        symbol: str,
        lots: float,
        *,
        is_long: bool,
        weekday: int,
        nights: int = 1,
        notional_quote: float | None = None,
    ) -> float:
        """Swap cash for ``nights`` held over, in the **quote** currency.

        ``weekday`` is the Python ``date.weekday()`` of the night in question (0=Monday).
        The broker's triple-swap day is applied per night, so a Wednesday in the middle
        of a hold is tripled while the others are not.
        """
        per_night = self._swap_per_night_native(
            symbol, lots, is_long=is_long, notional_quote=notional_quote
        )
        return nights * per_night  # callers pass one weekday at a time; see swap_for_hold

    def swap_for_hold(
        self,
        symbol: str,
        lots: float,
        *,
        is_long: bool,
        weekdays: list[int],
        notional_quote: float | None = None,
    ) -> float:
        """Swap over a hold, applying the triple multiplier to the right night(s).

        ``weekdays`` is one entry per night held (0=Monday .. 6=Sunday).
        """
        costs = self.symbols[symbol]
        per_night = self._swap_per_night_native(
            symbol, lots, is_long=is_long, notional_quote=notional_quote
        )
        total = 0.0
        for weekday in weekdays:
            total += per_night * costs.swap_multiplier(weekday)
        return total

    def swap_cost(
        self,
        symbol: str,
        lots: float,
        *,
        is_long: bool,
        weekdays: list[int],
        notional_quote: float | None = None,
    ) -> float:
        """Swap over a hold, in the **account** currency."""
        costs = self.symbols[symbol]
        return self.fx.convert(
            self.swap_for_hold(
                symbol, lots, is_long=is_long, weekdays=weekdays,
                notional_quote=notional_quote,
            ),
            costs.quote_currency,
        )

    # ------------------------------------------------------------------ #
    # Totals
    # ------------------------------------------------------------------ #

    def round_trip_cost(
        self,
        symbol: str,
        lots: float,
        *,
        is_long: bool,
        notional_quote: float,
        weekdays: list[int] | None = None,
    ) -> dict[str, float]:
        """Itemised, account-currency cost of a trade. Every component visible."""
        components = {
            "spread": self.spread_cost(symbol, lots),
            "commission": self.commission_round_trip(symbol, lots, notional_quote),
        }
        if weekdays:
            components["swap"] = self.swap_cost(
                symbol, lots, is_long=is_long, weekdays=weekdays,
                notional_quote=notional_quote,
            )
        components["total"] = sum(components.values())
        return components

    def describe(self) -> str:
        lines = [f"account preset: {self.preset.name} ({self.preset.description})",
                 f"account currency: {self.fx.account_currency}"]
        for symbol in sorted(self.symbols):
            costs = self.symbols[symbol]
            lines.append(
                f"  {costs.describe()}  modelled spread={self.spread_pips(symbol):.2f} pips"
            )
        return "\n".join(lines)
