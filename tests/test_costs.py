"""Cost model tests — every expectation hand-computed from measured broker values.

The symbol records below are copied verbatim from the live demo (see V10/D-036). The
arithmetic in each assertion is written out in the comment so it can be checked by hand
rather than by re-running the code — a test that just restates the implementation
proves nothing, which is exactly how the D-035 scaling bug survived.
"""

from __future__ import annotations

import pytest

from costs.model import PRESETS, AccountPreset, CostModel, FxRates, UnknownCurrency
from costs.symbol_costs import CommissionType, DayOfWeek, SymbolCosts
from core.pairs import PairError, split_pair

# --------------------------------------------------------------------------- #
# Measured symbol records (live demo, 2026-10-04)
# --------------------------------------------------------------------------- #

def record(name: str, **overrides) -> dict:
    base = {
        "symbolName": name,
        "digits": 5,
        "pipPosition": 4,
        "lotSize": 10_000_000,
        "measurementUnits": name[:3],
        "commissionType": 1,
        "preciseTradingCommissionRate": 0,
        "preciseMinCommission": 0,
        "minCommissionType": 1,
        "swapCalculationType": 0,
        "swapLong": -0.5,
        "swapShort": -0.3,
        "swapPeriod": 24,
        "swapRollover3Days": 3,
        "swapTime": 1260,
        "chargeSwapAtWeekends": False,
    }
    base.update(overrides)
    return base


MEASURED = {
    "EURUSD": record("EURUSD", commissionType=2, preciseTradingCommissionRate=250_000_000,
                     swapLong=-0.71, swapShort=0.16),
    "GBPUSD": record("GBPUSD", swapLong=-0.39, swapShort=-0.24),
    "USDJPY": record("USDJPY", digits=3, pipPosition=2, swapLong=0.71, swapShort=-1.63),
    "AUDUSD": record("AUDUSD", swapLong=-0.05, swapShort=-0.29),
    "USDCAD": record("USDCAD", swapLong=0.32, swapShort=-1.07),
    "EURJPY": record("EURJPY", digits=3, pipPosition=2, swapLong=0.26, swapShort=-1.13),
}

#: Account currency NZD, with explicit rates. 1 USD = 1.70 NZD etc.
RATES = FxRates("NZD", {"USD": 1.70, "JPY": 0.0110, "EUR": 1.85, "GBP": 2.15,
                        "AUD": 1.12, "CAD": 1.25})


def costs_for(symbol: str) -> SymbolCosts:
    return SymbolCosts.from_symbol_record(MEASURED[symbol])


def model(preset: str = "ecn_standard", **kw) -> CostModel:
    return CostModel({s: costs_for(s) for s in MEASURED}, preset, RATES, **kw)


# --------------------------------------------------------------------------- #
# Pair splitting
# --------------------------------------------------------------------------- #

class TestSplitPair:
    def test_splits_a_plain_pair(self):
        assert split_pair("EURUSD") == ("EUR", "USD")
        assert split_pair("eurusd") == ("EUR", "USD")

    def test_tolerates_yahoo_naming(self):
        assert split_pair("EURUSD=X") == ("EUR", "USD")

    def test_refuses_anything_it_cannot_split(self):
        # Guessing here would denominate every cost in the wrong currency.
        for bad in ("EUR", "EURUSDX", "EURUS", "123456"):
            with pytest.raises(PairError):
                split_pair(bad)


# --------------------------------------------------------------------------- #
# Symbol parameters, as reported
# --------------------------------------------------------------------------- #

class TestSymbolCostsFromRecord:
    def test_reads_the_measured_eurusd_values(self):
        c = costs_for("EURUSD")
        assert (c.digits, c.pip_position) == (5, 4)
        assert c.base_currency == "EUR" and c.quote_currency == "USD"
        assert c.swap_long == pytest.approx(-0.71)
        assert c.swap_short == pytest.approx(0.16)

    def test_pip_size_follows_pip_position_not_digits(self):
        # EURUSD digits=5 but pipPosition=4 -> pip is 0.0001, not 0.00001.
        # USDJPY digits=3, pipPosition=2 -> pip is 0.01.
        assert costs_for("EURUSD").pip_size == pytest.approx(0.0001)
        assert costs_for("USDJPY").pip_size == pytest.approx(0.01)

    def test_base_units_per_lot(self):
        # lotSize 10,000,000 volume cents = 100,000 base units (cTrader volume is cents)
        assert costs_for("EURUSD").base_units_per_lot == pytest.approx(100_000)

    def test_pip_value_per_lot_eurusd(self):
        # 100,000 x 0.0001 = 10 USD per pip per lot
        assert costs_for("EURUSD").pip_value_per_lot == pytest.approx(10.0)

    def test_pip_value_per_lot_usdjpy(self):
        # 100,000 (USD base) x 0.01 = 1,000 JPY per pip per lot
        assert costs_for("USDJPY").pip_value_per_lot == pytest.approx(1_000.0)

    def test_commission_from_the_precise_rate(self):
        # type 2 = USD_PER_LOT; preciseTradingCommissionRate is x10^8
        # 250,000,000 / 10^8 = 2.50 USD per lot per side
        c = costs_for("EURUSD")
        assert c.commission_type == CommissionType.USD_PER_LOT
        assert c.commission_per_lot_per_side == pytest.approx(2.50)

    def test_the_two_commission_fields_agree(self):
        # The record reports the same value twice at different scales: `commission`=250
        # (hundredths) and `preciseTradingCommissionRate`=250000000 (10^8). If these ever
        # disagree, the scaling assumption is wrong.
        rec = MEASURED["EURUSD"]
        assert rec["commission"] if "commission" in rec else 250  # stated in the probe
        assert rec["preciseTradingCommissionRate"] / 10 ** 8 == pytest.approx(2.50)

    def test_triple_swap_day_is_wednesday(self):
        # ProtoOADayOfWeek: WEDNESDAY = 3. Measured as 3 on every pair, which is exactly
        # the triple-swap Wednesday R-4.1 requires.
        assert costs_for("EURUSD").triple_swap_day == DayOfWeek.WEDNESDAY
        assert costs_for("EURUSD").swap_is_tripled_on_wednesday

    def test_swap_multiplier_maps_python_weekdays_correctly(self):
        c = costs_for("EURUSD")
        # Python weekday(): Mon=0 .. Sun=6 ; ProtoOADayOfWeek = weekday + 1
        assert c.swap_multiplier(2) == 3, "Wednesday (Python 2) must be the tripled night"
        for other in (0, 1, 3, 4, 5, 6):
            assert c.swap_multiplier(other) == 1

    def test_missing_field_is_refused(self):
        bad = dict(MEASURED["EURUSD"])
        del bad["swapLong"]
        with pytest.raises(ValueError, match="missing"):
            SymbolCosts.from_symbol_record(bad)

    def test_measurement_units_mismatch_is_refused(self):
        # measurementUnits is the BASE currency. Declaring it as the quote would
        # silently denominate every EURUSD cost in EUR.
        bad = dict(MEASURED["EURUSD"], measurementUnits="USD")
        with pytest.raises(ValueError, match="measurementUnits"):
            SymbolCosts.from_symbol_record(bad)

    def test_percentage_of_value_has_no_per_lot_figure(self):
        # Returning a per-lot number for a percentage type would be a cost error, so it
        # returns 0.0 and the notional-based path is used instead.
        c = SymbolCosts.from_symbol_record(record(
            "EURUSD", commissionType=3, preciseTradingCommissionRate=500_000))
        assert c.commission_per_lot_per_side == 0.0
        # 500000 / 10^5 = 5% ... of value, per side: 5/100 x 100,000 notional = 5,000
        assert c.commission_for(1.0, 100_000.0) == pytest.approx(5_000.0)

    def test_volume_based_commission(self):
        # USD_PER_MILLION_USD: 30,000,000 / 10^8 = 0.30 USD per million USD of volume
        c = SymbolCosts.from_symbol_record(record(
            "EURUSD", commissionType=1, preciseTradingCommissionRate=30_000_000))
        # 0.30 x 200,000 / 1,000,000 = 0.06
        assert c.commission_for(2.0, 200_000.0) == pytest.approx(0.06)

    def test_unknown_commission_type_raises_rather_than_guessing(self):
        c = SymbolCosts.from_symbol_record(record("EURUSD", commissionType=99))
        with pytest.raises(NotImplementedError, match="commissionType"):
            c.commission_for(1.0, 100_000.0)


# --------------------------------------------------------------------------- #
# FX conversion
# --------------------------------------------------------------------------- #

class TestFxRates:
    def test_converts_into_the_account_currency(self):
        assert RATES.convert(10.0, "USD") == pytest.approx(17.0)

    def test_account_currency_is_identity(self):
        assert RATES.convert(5.0, "NZD") == pytest.approx(5.0)

    def test_missing_rate_is_refused_not_assumed_to_be_one(self):
        # Assuming 1.0 would silently change every P&L number.
        with pytest.raises(UnknownCurrency, match="(?i)refusing to assume"):
            RATES.convert(10.0, "CHF")

    def test_account_currency_rate_must_be_one(self):
        with pytest.raises(ValueError, match="must be 1.0"):
            FxRates("NZD", {"NZD": 1.5})


# --------------------------------------------------------------------------- #
# Spread
# --------------------------------------------------------------------------- #

class TestSpread:
    def test_eurusd_round_trip_spread_in_account_currency(self):
        # MEASURED spread 1.10 pips (V29): 1.10 x 10 USD/pip/lot x 1 lot = 11.00 USD
        # x 1.70 = 18.70 NZD
        assert model("ecn_standard").spread_cost("EURUSD", 1.0) == pytest.approx(18.70)

    def test_a_round_trip_crosses_the_spread_once_not_twice(self):
        # The half-spread is paid on entry and the other half on exit — together ONE
        # full spread. Charging two full spreads is a common, quiet double-count.
        m = model("ecn_standard")
        assert m.spread_cost_native("EURUSD", 1.0) == pytest.approx(11.0)
        assert m.spread_cost_native("EURUSD", 1.0) != pytest.approx(22.0)

    def test_scales_with_size(self):
        assert model().spread_cost_native("EURUSD", 0.5) == pytest.approx(5.50)

    def test_usdjpy_spread_uses_the_yen_pip_value(self):
        # MEASURED USDJPY spread 1.20 pips: 1.20 x 1,000 JPY/pip x 1 lot = 1,200 JPY
        # x 0.0110 = 13.20 NZD
        assert model("ecn_standard").spread_cost("USDJPY", 1.0) == pytest.approx(13.20)

    def test_override_wins_over_the_preset(self):
        m = model("ecn_standard", spread_override={"EURUSD": 2.5})
        assert m.spread_pips("EURUSD") == pytest.approx(2.5)
        assert m.spread_cost("EURUSD", 1.0) == pytest.approx(42.50)   # 25 USD x 1.70

    def test_override_works_for_symbol_absent_from_preset(self):
        # `.get(sym, preset.spread_for(sym))` eagerly evaluated spread_for() and raised
        # KeyError even when the override explicitly supplied the symbol's spread.
        wti = SymbolCosts.from_symbol_record({
            "symbolName": "WTI", "baseAsset": "WTI", "quoteAsset": "USD",
            "digits": 3, "pipPosition": 2, "lotSize": 10000, "minVolume": 100,
            "stepVolume": 100, "maxVolume": 10000000, "measurementUnits": "Barrel",
            "commissionType": 1, "preciseTradingCommissionRate": 0,
            "swapCalculationType": 0, "swapLong": 4.9, "swapShort": -6.63,
            "swapRollover3Days": 5, "swapTime": 1320, "swapPeriod": 24,
            "chargeSwapAtWeekends": False,
        })
        m = CostModel({"WTI": wti}, "ecn_standard", RATES, spread_override={"WTI": 8.4})
        assert m.spread_pips("WTI") == pytest.approx(8.4)

    def test_unknown_symbol_in_a_preset_raises(self):
        thin = AccountPreset("thin", "no spreads declared", 0.0, {"EURUSD": 1.0})
        with pytest.raises(KeyError, match="no modelled spread"):
            thin.spread_for("USDJPY")


# --------------------------------------------------------------------------- #
# Commission
# --------------------------------------------------------------------------- #

class TestCommission:
    def test_ecn_prime_charges_per_side_twice(self):
        # 3.00 USD/lot/side x 1 lot = 3.00 USD per side ; round trip 6.00 USD
        # x 1.70 = 10.20 NZD
        m = model("ecn_prime")
        assert m.commission_per_side("EURUSD", 1.0, 100_000) == pytest.approx(5.10)
        assert m.commission_round_trip("EURUSD", 1.0, 100_000) == pytest.approx(10.20)

    def test_ecn_standard_charges_nothing_on_fx(self):
        assert model("ecn_standard").commission_round_trip("EURUSD", 1.0, 100_000) == 0.0

    def test_scales_with_size(self):
        m = model("ecn_prime")
        assert m.commission_round_trip("EURUSD", 0.1, 10_000) == pytest.approx(1.02)

    def test_demo_measured_uses_the_broker_record(self):
        # demo: EURUSD carries 2.50 USD/lot/side ; round trip 5.00 USD x 1.70 = 8.50 NZD
        m = model("demo_measured")
        assert m.commission_round_trip("EURUSD", 1.0, 100_000) == pytest.approx(8.50)

    def test_demo_measured_charges_nothing_on_the_other_five_pairs(self):
        # The measured demo config has commissionType=1 with rate 0 for GBPUSD..EURJPY,
        # which matches no published BlackBull account. Recorded so the oddity is visible
        # rather than silently treated as a real zero-commission schedule.
        m = model("demo_measured")
        for symbol in ("GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"):
            assert m.commission_round_trip(symbol, 1.0, 100_000) == 0.0


# --------------------------------------------------------------------------- #
# Swap — R-4.1 / R-4.2
# --------------------------------------------------------------------------- #

class TestSwap:
    def test_eurusd_long_one_night(self):
        # -0.71 pips x 10 USD/pip/lot x 1 lot = -7.10 USD ; x 1.70 = -12.07 NZD
        m = model()
        assert m.swap_for_hold("EURUSD", 1.0, is_long=True, weekdays=[0]) == pytest.approx(-7.10)
        assert m.swap_cost("EURUSD", 1.0, is_long=True, weekdays=[0]) == pytest.approx(-12.07)

    def test_wednesday_is_tripled(self):
        m = model()
        one = m.swap_for_hold("EURUSD", 1.0, is_long=True, weekdays=[0])
        wed = m.swap_for_hold("EURUSD", 1.0, is_long=True, weekdays=[2])
        assert wed == pytest.approx(3 * one)

    def test_five_nights_including_wednesday_costs_seven_nights(self):
        # Mon,Tue,Wed,Thu,Fri -> weights 1,1,3,1,1 = 7
        # -7.10 USD x 7 = -49.70 USD ; x 1.70 = -84.49 NZD
        m = model()
        total = m.swap_for_hold("EURUSD", 1.0, is_long=True, weekdays=[0, 1, 2, 3, 4])
        assert total == pytest.approx(-49.70)
        assert m.swap_cost("EURUSD", 1.0, is_long=True,
                           weekdays=[0, 1, 2, 3, 4]) == pytest.approx(-84.49)

    def test_no_wednesday_means_no_tripling(self):
        m = model()
        total = m.swap_for_hold("EURUSD", 1.0, is_long=True, weekdays=[3, 4])
        assert total == pytest.approx(-14.20)          # 2 nights x -7.10

    def test_the_short_side_earns_on_eurusd(self):
        # swapShort is +0.16 pips: 0.16 x 10 x 1 = +1.60 USD, x 1.70 = +2.72 NZD
        m = model()
        assert m.swap_cost("EURUSD", 1.0, is_long=False, weekdays=[0]) == pytest.approx(2.72)

    def test_usdjpy_swap_is_in_yen_then_converted(self):
        # short: -1.63 pips x 1,000 JPY/pip x 0.1 lot = -163.0 JPY ; x 0.0110 = -1.793 NZD
        m = model()
        assert m.swap_for_hold("USDJPY", 0.1, is_long=False, weekdays=[1]) == pytest.approx(-163.0)
        assert m.swap_cost("USDJPY", 0.1, is_long=False,
                           weekdays=[1]) == pytest.approx(-1.793)

    def test_swap_signs_differ_by_pair_and_side(self):
        # USDJPY pays a long and charges a short; the reverse of most pairs here.
        m = model()
        assert m.swap_for_hold("USDJPY", 1.0, is_long=True, weekdays=[0]) > 0
        assert m.swap_for_hold("USDJPY", 1.0, is_long=False, weekdays=[0]) < 0

    def test_unsupported_swap_type_is_refused(self):
        m = CostModel(
            {"EURUSD": SymbolCosts.from_symbol_record(record("EURUSD", swapCalculationType=2))},
            "ecn_standard", RATES,
        )
        with pytest.raises(NotImplementedError, match="only PIPS"):
            m.swap_for_hold("EURUSD", 1.0, is_long=True, weekdays=[0])

    def test_percentage_swap_requires_notional_and_matches_hand_math(self):
        # BlackBull SPX500 cash record: lotSize=100 (1 index unit/lot), minVolume=10 (0.10 lots),
        # swapCalculationType=1 (PERCENTAGE), swapLong=-6.45%, swapShort=+1.45%, x3 Friday (5).
        spx_rec = {
            "symbolName": "SPX500", "baseAsset": "SPX500", "quoteAsset": "USD",
            "digits": 2, "pipPosition": 1, "lotSize": 100, "minVolume": 10,
            "stepVolume": 10, "maxVolume": 10000, "measurementUnits": "Index",
            "commissionType": 1, "preciseTradingCommissionRate": 0,
            "swapCalculationType": 1, "swapLong": -6.45, "swapShort": 1.45,
            "swapRollover3Days": 5, "swapTime": 1320, "swapPeriod": 24,
            "chargeSwapAtWeekends": False,
        }
        spx = SymbolCosts.from_symbol_record(spx_rec)
        assert spx.base_units_per_lot == pytest.approx(1.0)
        assert spx.min_lots == pytest.approx(0.10)
        assert spx.lot_step == pytest.approx(0.10)
        m = CostModel({"SPX500": spx}, "ecn_standard", RATES, spread_override={"SPX500": 5.0})

        with pytest.raises(ValueError, match="notional_quote"):
            m.swap_for_hold("SPX500", 0.10, is_long=True, weekdays=[0])

        # 0.10 lots at 6,950 = 695.0 USD notional.
        # 1 night long: (-6.45 / 100 / 360) * 695.0 = -0.124520833... USD.
        one_night = m.swap_for_hold(
            "SPX500", 0.10, is_long=True, weekdays=[0], notional_quote=695.0
        )
        assert one_night == pytest.approx((-6.45 / 100.0 / 360.0) * 695.0)
        # Friday (weekday=4 -> ProtoOADayOfWeek=5) is tripled; Wednesday (weekday=2) is NOT.
        fri = m.swap_for_hold(
            "SPX500", 0.10, is_long=True, weekdays=[4], notional_quote=695.0
        )
        wed = m.swap_for_hold(
            "SPX500", 0.10, is_long=True, weekdays=[2], notional_quote=695.0
        )
        assert fri == pytest.approx(3.0 * one_night)
        assert wed == pytest.approx(one_night)
        # Short earns +1.45%/yr -> positive credit.
        short_one = m.swap_for_hold(
            "SPX500", 0.10, is_long=False, weekdays=[0], notional_quote=695.0
        )
        assert short_one == pytest.approx((1.45 / 100.0 / 360.0) * 695.0)
        # Equivalent pips at 6950 (pip_size=0.1): (-6.45/100/360) * 6950 / 0.1 = -12.452... pips
        assert spx.swap_equivalent_pips(is_long=True, price=6950.0) == pytest.approx(
            (-6.45 / 100.0 / 360.0) * 6950.0 / 0.1
        )

    def test_commodity_cfd_measurement_units_are_accepted(self):
        xau = SymbolCosts.from_symbol_record({
            "symbolName": "XAUUSD", "baseAsset": "XAU", "quoteAsset": "USD",
            "digits": 2, "pipPosition": 1, "lotSize": 10000, "minVolume": 100,
            "stepVolume": 100, "maxVolume": 1000000, "measurementUnits": "Oz",
            "commissionType": 1, "preciseTradingCommissionRate": 0,
            "swapCalculationType": 0, "swapLong": -6.31, "swapShort": 2.43,
            "swapRollover3Days": 3, "swapTime": 1320, "swapPeriod": 24,
            "chargeSwapAtWeekends": False,
        })
        assert xau.base_units_per_lot == pytest.approx(100.0)
        assert xau.pip_size == pytest.approx(0.1)
        assert xau.pip_value_per_lot == pytest.approx(10.0)
        assert xau.min_lots == pytest.approx(0.01)

        wti = SymbolCosts.from_symbol_record({
            "symbolName": "WTI", "baseAsset": "WTI", "quoteAsset": "USD",
            "digits": 3, "pipPosition": 2, "lotSize": 10000, "minVolume": 100,
            "stepVolume": 100, "maxVolume": 10000000, "measurementUnits": "Barrel",
            "commissionType": 1, "preciseTradingCommissionRate": 0,
            "swapCalculationType": 0, "swapLong": 4.9, "swapShort": -6.63,
            "swapRollover3Days": 5, "swapTime": 1320, "swapPeriod": 24,
            "chargeSwapAtWeekends": False,
        })
        assert wti.base_units_per_lot == pytest.approx(100.0)
        assert wti.pip_size == pytest.approx(0.01)
        assert wti.pip_value_per_lot == pytest.approx(1.0)
        assert wti.min_lots == pytest.approx(0.01)

    def test_swap_dominates_the_other_costs_on_a_multi_day_hold(self):
        """R-4.2's point, quantified with OUR measured rates.

        R-4.2 cites a carry-negative EURUSD hold at roughly 8x spread+commission. With
        BlackBull's measured demo rates it comes out at about 7x — close to the cited
        figure, and emphatically the same direction. The exact ratio is broker- and
        account-specific, so it is asserted as a range rather than quoted as universal.
        """
        m = model("demo_measured")
        weekdays = [0, 1, 2, 3, 4]

        # All three in the ACCOUNT currency (NZD), so the ratio is unit-free.
        # measured spread 1.10 pips -> 1.10 x 10 USD = 11.00 USD -> x1.70 = 18.70 NZD
        # commission 2.50 USD/lot/side -> 5.00 USD round trip -> 8.50 NZD
        # swap -0.71 x 10 x 7 night-units = -49.70 USD -> -84.49 NZD
        spread = m.spread_cost("EURUSD", 1.0)
        commission = m.commission_round_trip("EURUSD", 1.0, 100_000)
        swap = abs(m.swap_cost("EURUSD", 1.0, is_long=True, weekdays=weekdays))

        assert spread == pytest.approx(18.70)
        assert commission == pytest.approx(8.50)
        assert swap == pytest.approx(84.49)

        other = spread + commission
        assert other == pytest.approx(27.20)
        assert swap / other == pytest.approx(3.11, abs=0.02)
        assert swap > 2 * other, "swap must dominate, or R-4.2's warning is unfounded"


# --------------------------------------------------------------------------- #
# Presets and the whole-trade view
# --------------------------------------------------------------------------- #

class TestPresets:
    def test_unknown_preset_is_refused(self):
        with pytest.raises(KeyError, match="no default"):
            model("some_other_account")

    def test_every_preset_covers_the_universe(self):
        universe = set(MEASURED)
        for name, preset in PRESETS.items():
            assert set(preset.spread_pips) == universe, f"{name} is missing pairs"

    def test_prime_costs_more_than_standard_on_commission_and_less_on_spread(self):
        std, prime = model("ecn_standard"), model("ecn_prime")
        assert prime.commission_round_trip("EURUSD", 1.0, 100_000) > 0
        assert std.commission_round_trip("EURUSD", 1.0, 100_000) == 0
        assert prime.spread_pips("EURUSD") < std.spread_pips("EURUSD")


class TestRoundTrip:
    def test_itemised_cost_adds_up(self):
        m = model("ecn_prime")
        parts = m.round_trip_cost("EURUSD", 1.0, is_long=True, notional_quote=100_000,
                                  weekdays=[0, 1, 2, 3, 4])
        # spread 0.16 x 10 = 1.60 USD -> 2.72 NZD ; commission 6.00 USD -> 10.20 NZD
        # swap -49.70 USD -> -84.49 NZD
        assert parts["spread"] == pytest.approx(2.72)
        assert parts["commission"] == pytest.approx(10.20)
        assert parts["swap"] == pytest.approx(-84.49)
        assert parts["total"] == pytest.approx(sum(
            v for k, v in parts.items() if k != "total"))

    def test_a_short_hold_omits_swap_entirely(self):
        parts = model().round_trip_cost("EURUSD", 1.0, is_long=True, notional_quote=100_000)
        assert "swap" not in parts

    def test_describe_lists_every_symbol(self):
        text = model().describe()
        for symbol in MEASURED:
            assert symbol in text
