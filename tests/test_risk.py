"""Phase 5 risk tests, and **G-5**.

**G-5: every veto condition fires in a unit test; ruin tables reproduce.**

Each test here is a promise the risk layer makes. A veto that is never exercised is a veto
that does not work — and it will be discovered the first time it matters, which is the worst
possible time to find out.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from costs.model import AccountPreset, CostModel, FxRates
from costs.symbol_costs import SymbolCosts
from risk.killswitch import KillState, KillSwitch, KillSwitchConfig
from risk.manager import OpenPosition, RiskLimits, RiskManager, VetoCode
from risk.ruin import losses_to_ruin, ruin_probability, ruin_table
from risk.sizing import RiskBudget, size_position

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

def eurusd() -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": "EURUSD", "digits": 5, "pipPosition": 4, "lotSize": 10_000_000,
        "measurementUnits": "EUR", "commissionType": 2,
        "preciseTradingCommissionRate": 200_000_000, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0, "swapLong": -0.71,
        "swapShort": 0.16, "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    })


def usdjpy() -> SymbolCosts:
    return SymbolCosts.from_symbol_record({
        "symbolName": "USDJPY", "digits": 3, "pipPosition": 2, "lotSize": 10_000_000,
        "measurementUnits": "USD", "commissionType": 1,
        "preciseTradingCommissionRate": 0, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0, "swapLong": 0.71,
        "swapShort": -1.63, "swapRollover3Days": 3, "swapTime": 1260, "swapPeriod": 24,
        "chargeSwapAtWeekends": False,
    })


RATE = 1.7        # NZD per USD, for hand computation


def model() -> CostModel:
    preset = AccountPreset("t", "test", commission_per_lot_per_side=2.0,
                           spread_pips={"EURUSD": 1.1, "USDJPY": 1.2})
    return CostModel({"EURUSD": eurusd(), "USDJPY": usdjpy()}, preset,
                     FxRates("NZD", {"USD": RATE, "JPY": 0.011}))


def manager(**limit_overrides) -> RiskManager:
    return RiskManager(cost_model=model(), limits=RiskLimits(**limit_overrides),
                       account_rate=RATE)


def at(h, m=0) -> datetime:
    return datetime(2026, 6, 10, h, m, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Sizing
# --------------------------------------------------------------------------- #

class TestSizing:
    def test_hand_computed_position(self):
        """equity 1700, 0.5% risk, 20-pip stop on EURUSD.

        risk_amount   = 1700 x 0.005                     =   8.50 NZD
        loss per lot  = 0.0020 x 100,000 x 1.7           = 340.00 NZD
        raw lots      = 8.50 / 340                       =   0.025
        stepped DOWN  = 0.02 lots
        actual risk   = 340 x 0.02                       =   6.80 NZD
        """
        decision = size_position(equity=1700.0, entry_price=1.1000, stop_price=1.0980,
                                 costs=eurusd(), account_rate=RATE)
        assert decision.approved
        assert decision.lots == pytest.approx(0.02)
        assert decision.risk_amount == pytest.approx(6.80)

    def test_rounds_down_never_up(self):
        # 0.025 must become 0.02. Rounding up would risk 8.50+ instead of the budget.
        assert size_position(equity=1700.0, entry_price=1.1000, stop_price=1.0980,
                             costs=eurusd(), account_rate=RATE).lots == pytest.approx(0.02)

    def test_a_zero_stop_is_refused_not_infinite(self):
        decision = size_position(equity=1700.0, entry_price=1.1, stop_price=1.1,
                                 costs=eurusd(), account_rate=RATE)
        assert not decision.approved
        assert "infinite" in decision.reason

    def test_a_stop_too_tight_for_the_maximum_is_refused(self):
        # A 0.3-pip stop: loss/lot = 0.00003 x 100,000 x 1.7 = 5.10 NZD, so 8.50 of risk
        # wants 1.67 lots -- above the 1.0 cap. Refused rather than truncated, because
        # silently downsizing would change the strategy's economics.
        decision = size_position(equity=1700.0, entry_price=1.1000, stop_price=1.09997,
                                 costs=eurusd(), account_rate=RATE,
                                 budget=RiskBudget(max_lots=1.0))
        assert not decision.approved
        assert "exceeds" in decision.reason

    def test_a_stop_too_wide_for_the_minimum_is_refused(self):
        # A 2000-pip stop implies far below the 0.01 minimum.
        decision = size_position(equity=1700.0, entry_price=1.1000, stop_price=0.9000,
                                 costs=eurusd(), account_rate=RATE)
        assert not decision.approved
        assert "below" in decision.reason

    def test_the_margin_ceiling_caps_rather_than_refuses(self):
        # equity 1000, 5% risk, 10-pip stop -> 0.29 lots wanted.
        # notional = 1.1 x 100,000 x 0.29 = 31,900 USD -> 54,230 NZD; margin = 2,711 NZD
        # ceiling = 25% of 1000 = 250 NZD, so it caps to 0.02 lots (above the minimum).
        decision = size_position(equity=1000.0, entry_price=1.1000, stop_price=1.0990,
                                 costs=eurusd(), account_rate=RATE,
                                 budget=RiskBudget(risk_fraction=0.05, leverage=20, max_lots=100))
        assert decision.approved
        assert "margin ceiling" in decision.reason
        assert decision.lots == pytest.approx(0.02)

    def test_the_margin_ceiling_refuses_when_the_capped_size_is_untradeable(self):
        # Small equity: the capped size falls below the 0.01 minimum, so there is no
        # position to take at all.
        decision = size_position(equity=340.0, entry_price=1.1000, stop_price=1.0990,
                                 costs=eurusd(), account_rate=RATE,
                                 budget=RiskBudget(risk_fraction=0.05, leverage=20, max_lots=100))
        assert not decision.approved
        assert "below the minimum" in decision.reason

    def test_a_jpy_pair_sizes_correctly_once_the_quote_is_converted(self):
        # USDJPY quotes in JPY. loss/lot for a 0.50 JPY stop
        #   = 0.50 JPY x 100,000 x 0.011 NZD/JPY = 550 NZD
        # 1700 x 0.005 = 8.50 NZD of risk -> 8.50/550 = 0.0155 -> 0.01 lots.
        decision = size_position(equity=1700.0, entry_price=157.00, stop_price=156.50,
                                 costs=usdjpy(), account_rate=0.011)
        assert decision.approved
        assert decision.lots == pytest.approx(0.01)

    def test_a_jpy_pair_without_conversion_would_size_a_hundredfold_wrong(self):
        # The same trade with the rate omitted: loss/lot becomes 0.50 x 100,000 = 50,000,
        # so 8.50 of risk implies 0.00017 lots -- refused. Dropping the conversion does not
        # produce a slightly wrong size, it produces a different order of magnitude.
        decision = size_position(equity=1700.0, entry_price=157.00, stop_price=156.50,
                                 costs=usdjpy(), account_rate=1.0)
        assert not decision.approved

    def test_an_absurd_risk_fraction_is_rejected_at_construction(self):
        with pytest.raises(ValueError, match="risk_fraction"):
            RiskBudget(risk_fraction=0.5)


# --------------------------------------------------------------------------- #
# Kill-switch
# --------------------------------------------------------------------------- #

class TestKillSwitch:
    def test_tiers_escalate_with_drawdown(self):
        ks = KillSwitch(initial_equity=1000.0)
        assert ks.evaluate(1000.0).state is KillState.NORMAL
        assert ks.evaluate(940.0).state is KillState.CAUTION      # 6% >= 5%
        assert ks.evaluate(890.0).state is KillState.REDUCED      # 11% >= 10%
        assert ks.evaluate(840.0).state is KillState.HALTED       # 16% >= 15%

    def test_size_factors_shrink_by_tier(self):
        ks = KillSwitch(initial_equity=1000.0)
        assert ks.evaluate(1000.0).size_factor == 1.0
        assert ks.evaluate(940.0).size_factor == 0.75
        assert ks.evaluate(890.0).size_factor == 0.50
        assert ks.evaluate(840.0).size_factor == 0.0

    def test_reduced_stops_new_entries_but_does_not_flatten(self):
        ks = KillSwitch(initial_equity=1000.0)
        decision = ks.evaluate(890.0)
        assert not decision.allow_new_entries
        assert not decision.flatten

    def test_halted_flattens(self):
        assert KillSwitch(initial_equity=1000.0).evaluate(840.0).flatten

    def test_hysteresis_blocks_immediate_re_arming(self):
        """The load-bearing part: recovery needs the drawdown to FALL, not just to stop rising."""
        ks = KillSwitch(initial_equity=1000.0)
        assert ks.evaluate(840.0).state is KillState.HALTED
        # 13% is below the 15% limit but only 2% below the trigger -- not enough.
        assert ks.evaluate(870.0).state is KillState.HALTED

    def test_cooldown_blocks_re_arming_even_after_recovery(self):
        ks = KillSwitch(initial_equity=1000.0)
        ks.evaluate(840.0)                                    # halt at 16%
        # fully recovered in price terms...
        for _ in range(5):
            assert ks.evaluate(880.0).state is KillState.HALTED   # ...but not cooled down
        for _ in range(20):
            ks.evaluate(880.0)
        # after the cooldown and below (16% - 2%) it finally re-arms
        assert ks.evaluate(880.0).state is not KillState.HALTED

    def test_a_recovered_but_still_deep_drawdown_stays_halted(self):
        ks = KillSwitch(initial_equity=1000.0)
        ks.evaluate(840.0)
        for _ in range(50):
            decision = ks.evaluate(850.0)          # 15% -- above 16% - 2% = 14%
        assert decision.state is KillState.HALTED

    def test_thresholds_must_increase(self):
        with pytest.raises(ValueError, match="increase"):
            KillSwitchConfig(caution_drawdown=0.20, reduced_drawdown=0.10, halted_drawdown=0.15)

    def test_peak_tracks_the_high_water_mark(self):
        ks = KillSwitch(initial_equity=1000.0)
        ks.evaluate(1200.0)
        # a fall to 1080 is a 10% drawdown FROM THE PEAK, not from the start
        assert ks.drawdown(1080.0) == pytest.approx(0.10)

    def test_drawdown_is_measured_from_the_peak_not_the_start(self):
        ks = KillSwitch(initial_equity=1000.0)
        ks.evaluate(2000.0)
        assert ks.evaluate(1800.0).state is KillState.REDUCED     # 10% from the peak


# --------------------------------------------------------------------------- #
# G-5 — every veto fires
# --------------------------------------------------------------------------- #

class TestGateG5EveryVetoFires:
    """One test per :class:`VetoCode`. If a code has no test, it has no guarantee."""

    def _entry(self, rm: RiskManager, **overrides):
        defaults = dict(
            symbol="EURUSD", direction="long", equity=1700.0, lots=0.02,
            risk_amount=6.80, entry_price=1.1000, when=at(12),
            previous_bar=at(8), live_spread_pips=1.1, trailing_spread_pips=1.1,
        )
        defaults.update(overrides)
        return rm.evaluate(**defaults)

    def test_a_clean_entry_is_approved(self):
        assert self._entry(manager()).approved

    def test_veto_kill_switch(self):
        rm = manager()
        rm.kill_switch = KillSwitch(initial_equity=2000.0)
        approval = self._entry(rm, equity=1400.0)                  # 30% drawdown
        assert not approval.approved
        assert approval.code is VetoCode.KILL_SWITCH

    def test_veto_spread_too_wide(self):
        approval = self._entry(manager(), live_spread_pips=3.0, trailing_spread_pips=1.0)
        assert not approval.approved
        assert approval.code is VetoCode.SPREAD_TOO_WIDE

    def test_veto_spread_within_the_multiple_is_allowed(self):
        # 2.0x exactly is the boundary; the rule is "exceeds", so it passes.
        assert self._entry(manager(), live_spread_pips=2.0, trailing_spread_pips=1.0).approved

    def test_veto_rollover_window(self):
        # EURUSD swapTime is 1260 = 21:00 UTC.
        approval = self._entry(manager(), when=at(21, 5))
        assert not approval.approved
        assert approval.code is VetoCode.ROLLOVER_WINDOW

    def test_veto_weekly_open(self):
        approval = self._entry(manager(), when=at(21, 30),
                               previous_bar=at(21, 30) - timedelta(hours=52))
        assert not approval.approved
        assert approval.code is VetoCode.WEEKLY_OPEN

    def test_veto_duplicate_symbol(self):
        rm = manager()
        rm.add(OpenPosition("EURUSD", "long", 0.02, 6.80))
        approval = self._entry(rm)
        assert not approval.approved
        assert approval.code is VetoCode.DUPLICATE_SYMBOL

    def test_veto_max_positions(self):
        # max_positions=1 with a DIFFERENT symbol already open: the only reason to refuse
        # is the position count.
        rm = manager(max_positions=1, max_heat_fraction=1.0)
        rm.add(OpenPosition("USDJPY", "long", 0.02, 6.80))
        approval = self._entry(rm)
        assert not approval.approved
        assert approval.code is VetoCode.MAX_POSITIONS

    def test_veto_heat_exceeded(self):
        rm = manager(max_heat_fraction=0.005, max_positions=10)
        rm.open_positions = [OpenPosition("AUDUSD", "long", 0.02, 30.0)]
        approval = self._entry(rm)
        assert not approval.approved
        assert approval.code is VetoCode.HEAT_EXCEEDED

    def test_veto_margin_exceeded(self):
        # Tiny equity, large position: margin must bind.
        approval = self._entry(manager(max_heat_fraction=1.0), equity=20.0, lots=0.20)
        assert not approval.approved
        assert approval.code is VetoCode.MARGIN_EXCEEDED

    def test_veto_sizing_refused_for_an_unknown_symbol(self):
        approval = self._entry(manager(), symbol="NZDUSD")
        assert not approval.approved
        assert approval.code is VetoCode.SIZING_REFUSED

    def test_every_veto_code_has_a_test(self):
        """Guards against adding a code without a guarantee."""
        exercised = {
            VetoCode.KILL_SWITCH, VetoCode.SPREAD_TOO_WIDE, VetoCode.ROLLOVER_WINDOW,
            VetoCode.WEEKLY_OPEN, VetoCode.MAX_POSITIONS, VetoCode.HEAT_EXCEEDED,
            VetoCode.MARGIN_EXCEEDED, VetoCode.SIZING_REFUSED, VetoCode.DUPLICATE_SYMBOL,
        }
        assert exercised == set(VetoCode), (
            f"veto codes with no test: {set(VetoCode) - exercised}"
        )


class TestCorrelatedHeat:
    def test_correlated_positions_count_as_more_than_independent_ones(self):
        rm = manager()
        independent = [OpenPosition("AUDUSD", "long", 0.02, 8.0)]
        correlated = [OpenPosition("GBPUSD", "long", 0.02, 8.0)]
        base_i, extra_i = rm.heat(independent, 1700.0,
                                  OpenPosition("USDCAD", "long", 0.02, 8.0))
        base_c, extra_c = rm.heat(correlated, 1700.0,
                                  OpenPosition("EURUSD", "long", 0.02, 8.0))
        assert base_i == pytest.approx(base_c), "base heat must not depend on the pair"
        assert extra_c > extra_i, "EURUSD/GBPUSD at 0.80 must add correlated heat"

    def test_the_correlated_pair_from_d016_is_used(self):
        assert manager().correlation("EURUSD", "GBPUSD") == pytest.approx(0.80)

    def test_correlation_is_symmetric(self):
        rm = manager()
        assert rm.correlation("EURUSD", "GBPUSD") == rm.correlation("GBPUSD", "EURUSD")

    def test_an_unlisted_pair_is_reported_rather_than_silently_assumed(self):
        # A missing correlation defaults to 0, which is OPTIMISTIC. The gap must be visible.
        rm = manager()
        rm.add(OpenPosition("EURUSD", "long", 0.02, 8.0))
        rm.add(OpenPosition("USDCAD", "long", 0.02, 8.0))
        assert ("EURUSD", "USDCAD") in rm.missing_correlations(rm.open_positions)
        assert "UNCORRELATED ASSUMPTION" in rm.book_summary(1700.0)


# --------------------------------------------------------------------------- #
# Ruin tables
# --------------------------------------------------------------------------- #

class TestRuin:
    def test_consecutive_losses_hand_computed(self):
        # (1 - 0.02)^n <= 0.85 -> n >= ln(0.85)/ln(0.98) = 8.04 -> 9
        assert losses_to_ruin(0.02, 0.15) == 9

    def test_a_smaller_risk_survives_more_losses(self):
        assert losses_to_ruin(0.005, 0.15) > losses_to_ruin(0.02, 0.15)

    def test_all_losses_always_ruins_eventually(self):
        # With no wins the path is deterministic, so ruin is certain.
        assert ruin_probability(risk_fraction=0.02, win_rate=0.0, reward_ratio=1.5,
                                ruin_drawdown=0.15, n_trades=100, iterations=200) == 1.0

    def test_all_losses_do_not_ruin_within_the_first_few_trades(self):
        # Volatility, not direction: 9 losses are needed, so 5 cannot get there.
        assert ruin_probability(risk_fraction=0.02, win_rate=0.0, reward_ratio=1.5,
                                ruin_drawdown=0.15, n_trades=5, iterations=200) == 0.0

    def test_more_risk_ruins_more_often(self):
        low = ruin_probability(risk_fraction=0.0025, win_rate=0.40, reward_ratio=1.5,
                               ruin_drawdown=0.15, n_trades=400, iterations=1500, seed=3)
        high = ruin_probability(risk_fraction=0.02, win_rate=0.40, reward_ratio=1.5,
                                ruin_drawdown=0.15, n_trades=400, iterations=1500, seed=3)
        assert high > low

    def test_a_better_win_rate_ruins_less_often(self):
        weak = ruin_probability(risk_fraction=0.02, win_rate=0.25, reward_ratio=1.5,
                                ruin_drawdown=0.15, n_trades=400, iterations=1500, seed=3)
        strong = ruin_probability(risk_fraction=0.02, win_rate=0.55, reward_ratio=1.5,
                                  ruin_drawdown=0.15, n_trades=400, iterations=1500, seed=3)
        assert strong < weak

    def test_is_deterministic_for_a_seed(self):
        kwargs = dict(risk_fraction=0.01, win_rate=0.35, reward_ratio=1.5,
                      ruin_drawdown=0.15, n_trades=300, iterations=500, seed=42)
        assert ruin_probability(**kwargs) == ruin_probability(**kwargs)

    def test_table_shape_and_monotonicity(self):
        rows = ruin_table(risk_fractions=[0.005, 0.01, 0.02],
                          win_rates=[0.30, 0.40, 0.50],
                          n_trades=300, iterations=400, seed=5)
        assert len(rows) == 9
        for rate in (0.30, 0.40, 0.50):
            ordered = [r.ruin_probability for r in rows
                       if r.win_rate == rate and r.risk_fraction in (0.005, 0.01, 0.02)]
            assert ordered == sorted(ordered), "ruin must rise with risk at fixed win rate"

    def test_invalid_inputs_are_refused(self):
        with pytest.raises(ValueError, match="ruin_drawdown"):
            losses_to_ruin(0.02, 1.5)
        with pytest.raises(ValueError, match="win_rate"):
            ruin_probability(risk_fraction=0.01, win_rate=1.5, reward_ratio=1.0,
                             ruin_drawdown=0.15, n_trades=10)

    def test_the_d013_basis_is_survivable_at_the_stated_risk(self):
        """D-013's paper basis at 0.5% risk, against the best reference-strategy win rates.

        Phase 3 measured ma_crossover at ~35% and bollinger at ~43% win rate at 1:2 and
        1:1.5 R:R. Neither is enough: this asserts the point the ruin table exists to make.
        """
        rows = ruin_table(risk_fractions=[0.005], win_rates=[0.35, 0.43],
                          reward_ratio=1.5, ruin_drawdown=0.15,
                          n_trades=500, iterations=1500, seed=9)
        assert all(r.ruin_probability > 0 for r in rows)
        assert all(r.losses_to_ruin >= 30 for r in rows), (
            "at 0.5% risk a 15% drawdown needs ~30 consecutive losses; if this is lower, "
            "the risk fraction is not what it claims to be"
        )
