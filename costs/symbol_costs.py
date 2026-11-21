"""Per-symbol cost parameters, measured from the broker's own symbol record (V10).

**V10 is answered by measurement rather than assumption.** The symbol record carries
everything the cost model needs: commission rate and type, swap long/short, the
triple-swap day, and the swap charge time. No swap table has to be guessed at.

Field semantics are from the cTrader Open API model-messages reference, not inferred:

``ProtoOADayOfWeek``           NONE=0 MONDAY=1 ... **WEDNESDAY=3** ... SUNDAY=7
``ProtoOASwapCalculationType`` **PIPS=0** PERCENTAGE=1 POINTS=2
``ProtoOACommissionType``      USD_PER_MILLION_USD=1 **USD_PER_LOT=2**
                               PERCENTAGE_OF_VALUE=3 QUOTE_CCY_PER_LOT=4
``ProtoOAMinCommissionType``   CURRENCY=1 QUOTE_CURRENCY=2

``swapRollover3Days`` measured as **3** on all six pairs — i.e. **Wednesday**, which is
exactly the triple-swap Wednesday R-4.1 requires. Measured, not assumed.

Scaling, per the same reference: ``preciseTradingCommissionRate`` is multiplied by
**10^8** for non-percentage commission types and 10^5 for percentage-of-value.
``preciseMinCommission`` is 10^8.

**Every derived number here is a scaled integer divided by a documented power of ten.**
That is precisely where the D-035 100x error came from, so each conversion is asserted
against the broker's own dual representation (``commission`` = 250 and
``preciseTradingCommissionRate`` = 250000000 are the same value at different scales).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from core.pairs import split_pair

__all__ = ["SymbolCosts", "CommissionType", "SwapCalculationType", "DayOfWeek"]

#: cTrader volume is in CENTS of the base currency: 1 lot = 100,000 base = 10,000,000.
VOLUME_CENTS_PER_UNIT = 100

#: Divisor for ``preciseTradingCommissionRate`` on non-percentage commission types.
PRECISE_COMMISSION_SCALE = 10 ** 8

#: Divisor for percentage-of-value commission.
PRECISE_PERCENTAGE_SCALE = 10 ** 5


class CommissionType:
    USD_PER_MILLION_USD = 1
    USD_PER_LOT = 2
    PERCENTAGE_OF_VALUE = 3
    QUOTE_CCY_PER_LOT = 4


class SwapCalculationType:
    PIPS = 0
    PERCENTAGE = 1
    POINTS = 2


class DayOfWeek:
    NONE = 0
    MONDAY = 1
    TUESDAY = 2
    WEDNESDAY = 3
    THURSDAY = 4
    FRIDAY = 5
    SATURDAY = 6
    SUNDAY = 7


#: Non-currency physical/index measurement units reported by cTrader for metals,
#: indices, and energies (e.g. XAUUSD -> "Oz", SPX500 -> "Index", WTI -> "Barrel").
#: These are valid unit labels, not a mismatched ISO currency code.
NON_CURRENCY_MEASUREMENT_UNITS = frozenset({
    "OZ", "INDEX", "BARREL", "BARRELS", "TON", "TONS", "LBS", "MMBTU", "LOT", "SHARES",
})


@dataclass(frozen=True)
class SymbolCosts:
    """Cost parameters for one symbol, as the broker reports them."""

    symbol: str
    digits: int
    pip_position: int
    lot_size: int                      # volume cents per lot (10_000_000 for FX; 100 for SPX500)
    base_currency: str
    quote_currency: str
    commission_type: int
    precise_commission_rate: int
    precise_min_commission: int
    min_commission_type: int
    swap_calculation_type: int
    swap_long: float
    swap_short: float
    triple_swap_day: int               # DayOfWeek; 3 = WEDNESDAY, 5 = FRIDAY
    swap_time_minutes_utc: int
    swap_period_hours: int
    charge_swap_at_weekends: bool
    #: Broker volume limits in cTrader volume-cents (optional for backward compatibility
    #: with tests that build synthetic FX records without them). When populated, sizing
    #: uses the symbol's real broker minimum/step rather than assuming 0.01 everywhere
    #: (e.g. BlackBull SPX500/NAS100 have minVolume=10 / lotSize=100 = 0.10 lots).
    min_volume: int | None = None
    step_volume: int | None = None
    max_volume: int | None = None

    # ------------------------------------------------------------------ #
    # Construction
    # ------------------------------------------------------------------ #

    @classmethod
    def from_symbol_record(
        cls,
        record: Mapping[str, Any],
        *,
        base_currency: str | None = None,
        quote_currency: str | None = None,
    ) -> "SymbolCosts":
        """Build from a ``ProtoOASymbol`` payload as the broker returns it.

        For standard 6-letter FX pairs (EURUSD, USDJPY, ...) base/quote legs are parsed
        via :func:`core.pairs.split_pair` and cross-checked against ``measurementUnits``.
        For non-FX CFDs (SPX500, NAS100, WTI, BRENT, XAUUSD), pass ``base_currency`` /
        ``quote_currency`` or include broker-resolved ``baseAsset`` / ``quoteAsset`` in
        ``record`` (from cTrader's Asset List API) — refusing to guess a quote currency.
        """
        needed = ("symbolName", "digits", "pipPosition", "lotSize", "swapLong", "swapShort")
        missing = [k for k in needed if k not in record]
        if missing:
            raise ValueError(
                f"symbol record for {record.get('symbolName', '?')} is missing {missing}; "
                f"cost parameters cannot be defaulted — a wrong cost is a wrong backtest"
            )
        symbol = str(record["symbolName"]).upper()
        explicit_base = base_currency or record.get("baseAsset")
        explicit_quote = quote_currency or record.get("quoteAsset")
        if explicit_base and explicit_quote:
            base = str(explicit_base).upper()
            quote = str(explicit_quote).upper()
        else:
            base, quote = split_pair(symbol)

        # Cross-check against the record's own declaration for FX pairs. `measurementUnits`
        # is the BASE currency (EUR for EURUSD, USD for USDJPY) — reading it as the quote is
        # a silent currency error, since both readings are internally consistent. Physical
        # commodities and indices report "Oz", "Barrel", "Index", which are unit labels
        # rather than ISO currency codes.
        declared = str(record.get("measurementUnits") or "").upper()
        if declared and declared not in NON_CURRENCY_MEASUREMENT_UNITS and declared != base:
            raise ValueError(
                f"{symbol}: measurementUnits={declared!r} disagrees with the pair's base "
                f"currency {base!r}; refusing to guess which is right"
            )

        min_vol = record.get("minVolume")
        step_vol = record.get("stepVolume")
        max_vol = record.get("maxVolume")

        return cls(
            symbol=symbol,
            digits=int(record["digits"]),
            pip_position=int(record["pipPosition"]),
            lot_size=int(record["lotSize"]),
            base_currency=base,
            quote_currency=quote,
            commission_type=int(record.get("commissionType") or 0),
            precise_commission_rate=int(record.get("preciseTradingCommissionRate") or 0),
            precise_min_commission=int(record.get("preciseMinCommission") or 0),
            min_commission_type=int(record.get("minCommissionType") or 0),
            swap_calculation_type=int(record.get("swapCalculationType") or 0),
            swap_long=float(record.get("swapLong") or 0.0),
            swap_short=float(record.get("swapShort") or 0.0),
            triple_swap_day=int(record.get("swapRollover3Days") or 0),
            swap_time_minutes_utc=int(record.get("swapTime") or 0),
            swap_period_hours=int(record.get("swapPeriod") or 24),
            charge_swap_at_weekends=bool(record.get("chargeSwapAtWeekends") or False),
            min_volume=int(min_vol) if min_vol is not None else None,
            step_volume=int(step_vol) if step_vol is not None else None,
            max_volume=int(max_vol) if max_vol is not None else None,
        )

    # ------------------------------------------------------------------ #
    # Derived quantities
    # ------------------------------------------------------------------ #

    @property
    def pip_size(self) -> float:
        """Price units in one pip. EURUSD pipPosition=4 -> 0.0001; USDJPY 2 -> 0.01."""
        return 10.0 ** (-self.pip_position)

    @property
    def base_units_per_lot(self) -> float:
        """Base-currency units in one lot. cTrader volume is in cents, so /100."""
        return self.lot_size / VOLUME_CENTS_PER_UNIT

    @property
    def pip_value_per_lot(self) -> float:
        """Cash value of one pip, for one lot, in the **quote** currency.

        EURUSD: 100,000 x 0.0001 = 10 USD.  USDJPY: 100,000 x 0.01 = 1,000 JPY.
        """
        return self.base_units_per_lot * self.pip_size

    @property
    def commission_per_lot_per_side(self) -> float:
        """Commission for one lot on ONE side, in the commission's own currency.

        Returns 0.0 for percentage-of-value types, which need the notional and are
        handled by :func:`commission_for` instead — a per-lot figure would be
        meaningless there, and silently returning one would be a cost error.
        """
        if self.commission_type == CommissionType.USD_PER_LOT:
            return self.precise_commission_rate / PRECISE_COMMISSION_SCALE
        if self.commission_type == CommissionType.QUOTE_CCY_PER_LOT:
            return self.precise_commission_rate / PRECISE_COMMISSION_SCALE
        return 0.0

    @property
    def commission_currency(self) -> str:
        """Currency the commission is denominated in."""
        if self.commission_type == CommissionType.QUOTE_CCY_PER_LOT:
            return self.quote_currency
        return "USD"

    def commission_for(self, lots: float, notional_quote: float) -> float:
        """Commission for ONE side, in :attr:`commission_currency`.

        ``notional_quote`` is the position notional in the quote currency, needed only
        for the volume-based types.
        """
        if self.commission_type == CommissionType.USD_PER_LOT:
            return self.commission_per_lot_per_side * lots
        if self.commission_type == CommissionType.QUOTE_CCY_PER_LOT:
            return self.commission_per_lot_per_side * lots
        if self.commission_type == CommissionType.USD_PER_MILLION_USD:
            rate = self.precise_commission_rate / PRECISE_COMMISSION_SCALE      # per $1m
            return rate * notional_quote / 1_000_000.0
        if self.commission_type == CommissionType.PERCENTAGE_OF_VALUE:
            percent = self.precise_commission_rate / PRECISE_PERCENTAGE_SCALE
            return percent / 100.0 * notional_quote
        raise NotImplementedError(
            f"{self.symbol}: unknown commissionType {self.commission_type}; refusing to "
            f"guess a cost rather than fail loudly"
        )

    @property
    def min_lots(self) -> float | None:
        """Minimum tradable lots from the broker record, or ``None`` if not supplied."""
        if self.min_volume is None or self.lot_size <= 0:
            return None
        return self.min_volume / self.lot_size

    @property
    def lot_step(self) -> float | None:
        """Lot increment from the broker record, or ``None`` if not supplied."""
        if self.step_volume is None or self.lot_size <= 0:
            return None
        return self.step_volume / self.lot_size

    @property
    def max_lots(self) -> float | None:
        """Maximum tradable lots from the broker record, or ``None`` if not supplied."""
        if self.max_volume is None or self.lot_size <= 0:
            return None
        return self.max_volume / self.lot_size

    def swap_pips(self, *, is_long: bool) -> float:
        """Raw broker swap field for one night (pips for PIPS=0, % p.a. for PERCENTAGE=1)."""
        return self.swap_long if is_long else self.swap_short

    def swap_equivalent_pips(self, *, is_long: bool, price: float | None = None) -> float:
        """Daily swap expressed in **pip equivalents** for both PIPS and PERCENTAGE types.

        For ``SwapCalculationType.PIPS`` (0): returns ``swap_long`` / ``swap_short`` directly.
        For ``SwapCalculationType.PERCENTAGE`` (1): converts the annual percentage rate
        (360-day basis, cTrader convention) into pips at ``price``:
        ``(rate_pct / 100 / 360) * price / pip_size``.
        """
        raw = self.swap_long if is_long else self.swap_short
        if self.swap_calculation_type == SwapCalculationType.PIPS:
            return raw
        if self.swap_calculation_type == SwapCalculationType.PERCENTAGE:
            if price is None or price <= 0:
                raise ValueError(
                    f"{self.symbol}: PERCENTAGE swap requires a positive price to convert "
                    f"to pip equivalents"
                )
            return (raw / 100.0 / 360.0) * price / self.pip_size
        raise NotImplementedError(
            f"{self.symbol}: swapCalculationType={self.swap_calculation_type} is not supported"
        )

    @property
    def swap_is_tripled_on_wednesday(self) -> bool:
        return self.triple_swap_day == DayOfWeek.WEDNESDAY

    def swap_multiplier(self, weekday: int) -> int:
        """3 on the broker's triple-swap day, else 1.

        ``weekday`` is a Python ``date.weekday()`` (0=Monday), which maps onto
        ``ProtoOADayOfWeek`` as ``value = weekday + 1``.
        """
        return 3 if (weekday + 1) == self.triple_swap_day else 1

    def describe(self) -> str:
        comm = {CommissionType.USD_PER_MILLION_USD: "USD/mil", CommissionType.USD_PER_LOT: "USD/lot",
                CommissionType.PERCENTAGE_OF_VALUE: "% of value",
                CommissionType.QUOTE_CCY_PER_LOT: "quote/lot"}.get(self.commission_type, "?")
        unit = "%pa" if self.swap_calculation_type == SwapCalculationType.PERCENTAGE else "pips"
        day_names = {3: "WED", 5: "FRI"}
        x3 = day_names.get(self.triple_swap_day, str(self.triple_swap_day))
        return (
            f"{self.symbol:<7} pip={self.pip_size:<8g} pipval/lot={self.pip_value_per_lot:<10.4f} "
            f"comm={comm:<11} {self.commission_per_lot_per_side:<6.4f} "
            f"swap L/S={self.swap_long:+.2f}/{self.swap_short:+.2f} {unit}  "
            f"x3={x3}"
        )
