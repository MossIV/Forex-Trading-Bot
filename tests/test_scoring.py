"""Two-window scoring, and the inert-lookup check.

The tests that matter most here are the ones that would have caught D-056. That result was
positive over twenty-one years and badly negative over the last five and a half, and it was
reported as a finding because only the full sample was looked at. So: a candidate profitable
over the full sample and losing recently **must be rejected**, and there is a test that says so
in exactly those words.

The second theme is that a label must not name the wrong thing. A "measured" cost model that
falls back to flat on every bar is not measured, and ``coverage_over`` is what makes that
visible rather than silent.
"""

from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from costs.measured_spread import MeasuredSpreadLookup
from validation.scoring import (
    DEFLATED_SHARPE_BAR,
    SOFT_HALT,
    CandidateScore,
    WindowScore,
    drawdown_fraction,
    score_candidate,
    variance_of_trial_sharpes,
)

UTC = timezone.utc
BALANCE = 1700.0


@dataclass
class FakeTrade:
    """Only the fields the scorer reads.

    ``entry_time`` defaults to the exit, so a fixture written before holding-period
    attribution behaves exactly as it did — a same-instant hold lands in one month either way.
    """

    net: float
    exit_time: datetime
    entry_time: datetime | None = None

    def __post_init__(self) -> None:
        if self.entry_time is None:
            object.__setattr__(self, "entry_time", self.exit_time)


def month_trades(start: str, months: int, per_month: float,
                 n_per_month: int = 1) -> list[FakeTrade]:
    """One or more trades per calendar month, each worth ``per_month / n_per_month``."""
    base = datetime.fromisoformat(start).replace(tzinfo=UTC)
    out: list[FakeTrade] = []
    for m in range(months):
        when = base + timedelta(days=31 * m)
        for k in range(n_per_month):
            out.append(FakeTrade(net=per_month / n_per_month,
                                 exit_time=when + timedelta(days=k)))
    return out


class TestTheD056Signature:
    def test_profitable_over_the_full_sample_but_losing_recently_is_rejected(self):
        """**The exact shape of the withdrawn result.**

        Twenty-one years of profit followed by five and a half years of loss. Judged on the
        full sample it looks positive; judged on the recent window it is a loss, and the recent
        window is the one that decides.
        """
        old = month_trades("2005-01-01", 190, per_month=+12.0)      # ~16 years of profit
        recent = month_trades("2021-04-01", 60, per_month=-23.0)    # ~5 years of loss
        score = score_candidate("withdrawn-result", old + recent, BALANCE, recent_years=5.0)

        assert score.full.net > 0, "premise: the full sample is positive"
        assert score.recent.net < 0, "premise: the recent window is negative"
        assert not score.passes, "a recent loss must reject, however good the history"
        assert "positive in only" in " ".join(score.recent.failures())

    def test_the_report_names_the_signature(self):
        old = month_trades("2005-01-01", 190, per_month=+12.0)
        recent = month_trades("2021-04-01", 60, per_month=-23.0)
        report = score_candidate("x", old + recent, BALANCE, recent_years=5.0).report()
        assert "D-056 signature" in report

    def test_the_decay_is_reported(self):
        old = month_trades("2005-01-01", 190, per_month=+12.0)
        recent = month_trades("2021-04-01", 60, per_month=-23.0)
        score = score_candidate("x", old + recent, BALANCE, recent_years=5.0)
        assert score.decay is not None
        assert score.decay < 0, "a weaker recent period is a negative decay"


class TestTheDecidingWindow:
    def test_a_candidate_good_in_both_passes(self):
        trades = month_trades("2021-01-01", 60, per_month=+8.0)
        score = score_candidate("good", trades, BALANCE, recent_years=5.0)
        assert score.full.net > 0 and score.recent.net > 0
        # A small, steady gain: no drawdown breach, majority of months positive.
        assert score.recent.majority_positive
        assert score.recent.inside_halt

    def test_a_candidate_good_recently_but_bad_historically_still_reports_both(self):
        """The reverse of the D-056 shape: the full sample must not be hidden either."""
        old = month_trades("2005-01-01", 190, per_month=-5.0)
        recent = month_trades("2021-04-01", 60, per_month=+15.0)
        score = score_candidate("recovering", old + recent, BALANCE, recent_years=5.0)
        assert score.full.net < 0
        assert score.recent.net > 0
        assert score.decay > 0

    def test_only_the_recent_window_votes(self):
        old = month_trades("2005-01-01", 190, per_month=+12.0)
        recent = month_trades("2021-04-01", 60, per_month=-23.0)
        score = score_candidate("x", old + recent, BALANCE, recent_years=5.0)
        assert score.full.passes != score.passes or not score.full.passes
        assert score.passes == score.recent.passes


class TestTheWorstCaseGate:
    """The second question: has this survived its own worst episode, at the size tested?

    The recent-window rule catches **decay** — an edge that existed and no longer does. It is
    blind to **crash risk**, because a crash-prone family looks *better* recently when no crash
    has occurred. Carry passed on eight trades over a five-year window that had not yet
    contained the event defining its risk (D-061).
    """

    def test_a_strategy_already_inside_the_halt_is_survivable(self):
        trades = month_trades("2021-01-01", 60, per_month=+8.0)
        score = score_candidate("calm", trades, BALANCE, recent_years=5.0)
        assert score.worst_case is not None
        assert score.worst_case.already_inside
        assert score.worst_case.survivable
        assert score.worst_case.scaling == pytest.approx(1.0)

    def test_a_breach_is_reported_with_the_scaling_to_fix_it(self):
        """The gate refuses, and says what to re-test at — an actionable rejection."""
        crash = [FakeTrade(net=-900.0, exit_time=datetime(2006, 1, 1, tzinfo=UTC))]
        calm = month_trades("2021-01-01", 60, per_month=+8.0)
        score = score_candidate("crashed", crash + calm, BALANCE, recent_years=5.0)
        wc = score.worst_case
        assert wc is not None
        assert wc.worst_drawdown > SOFT_HALT
        assert not wc.survivable
        assert 0 < wc.scaling < 1.0, "a breach must imply a scaling below 1"
        assert wc.account_needed > BALANCE, "the fix is a larger account or a smaller position"

    def test_a_pass_on_the_recent_window_is_NOT_enough(self):
        """**The D-061 case, pinned.** This is the test the old gate would have failed.

        A calm recent window and a crash buried in the history: the deciding window passes and
        the strategy is still refused, because its own worst episode breaches the halt.
        """
        crash = [FakeTrade(net=-900.0, exit_time=datetime(2006, 1, 1, tzinfo=UTC))]
        # Alternating around a positive mean, so the recent window has a real spread and
        # passes cleanly on every recent-window criterion.
        calm = [FakeTrade(net=8.0 + (4.0 if i % 2 else -4.0),
                          exit_time=datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=31 * i))
                for i in range(60)]
        score = score_candidate("looks-fine-recently", crash + calm, BALANCE, recent_years=5.0)

        assert score.recent.passes, "premise: the deciding window passes on its own"
        assert not score.worst_case.survivable, "premise: the history breaches the halt"
        assert not score.passes, "the recent window alone must not be sufficient"

    def test_the_gate_is_not_vacuous(self):
        """Guard against the version I nearly shipped.

        `scaling > 0 and scaled_net > 0` is vacuously true whenever the deciding window passes,
        because a positive net stays positive under a positive multiplier. A check that cannot
        fail is worse than none — it implies protection that is not there.
        """
        crash = [FakeTrade(net=-900.0, exit_time=datetime(2006, 1, 1, tzinfo=UTC))]
        calm = [FakeTrade(net=8.0 + (4.0 if i % 2 else -4.0),
                          exit_time=datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=31 * i))
                for i in range(60)]
        wc = score_candidate("x", crash + calm, BALANCE, recent_years=5.0).worst_case
        assert wc.scaled_net > 0, "the vacuous condition would have been satisfied here"
        assert not wc.survivable, "and yet the strategy must still be refused"

    def test_scaling_reduces_the_drawdown_to_the_halt(self):
        crash = [FakeTrade(net=-900.0, exit_time=datetime(2006, 1, 1, tzinfo=UTC))]
        calm = month_trades("2021-01-01", 60, per_month=+8.0)
        wc = score_candidate("x", crash + calm, BALANCE, recent_years=5.0).worst_case
        assert wc.worst_drawdown * wc.scaling == pytest.approx(SOFT_HALT)

    def test_a_strategy_with_no_drawdown_needs_no_scaling(self):
        from validation.scoring import compute_worst_case

        wc = compute_worst_case(0.0, 500.0, BALANCE)
        assert wc.scaling == pytest.approx(1.0)
        assert wc.survivable


class TestTheMomentsConvention:
    """``moments`` returns ``(mean, skew, kurt)`` — the FIRST element is the mean.

    Four call sites unpacked it as ``(skew, kurt, _)``, feeding the **mean** in as skewness and
    the **skewness** in as kurtosis. The deflated Sharpe's denominator is
    ``1 - skew*sr + (kurt-1)/4*sr^2``, so a mean of 26 entered as a skew of 26 drove it to
    ``-3.1`` and every correction came back ``nan``.

    That is why carry's "the deflated Sharpe is undefined" was blamed on a spiky distribution
    (D-060). The distribution was fine; the arguments were in the wrong order.
    """

    def test_moments_puts_the_mean_first(self):
        from validation.metrics import moments

        mean, skew, kurt = moments([1.0, 2.0, 3.0, 4.0, 5.0])
        assert mean == pytest.approx(3.0), "the first element is the MEAN, not the skewness"
        assert kurt >= 1.0, "non-excess kurtosis is at least 1 by definition"

    def test_a_realistic_series_yields_a_FINITE_deflated_sharpe(self):
        """**The guard that would have caught the swap.**

        A plausible monthly series — a positive drift with ordinary variation — must produce a
        number. Under the swapped unpacking this came back `nan`, because a mean of ~40 was
        used as a skewness.
        """
        # Alternating +-30 around a +40 drift: a finite mean, a real spread, near-zero skew.
        # Deterministic rather than random so the test cannot flake.
        trades = [
            FakeTrade(net=40.0 + (30.0 if i % 2 else -30.0),
                      exit_time=datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=31 * i))
            for i in range(60)
        ]
        score = score_candidate("realistic", trades, BALANCE, recent_years=5.0)
        assert score.recent.periods > 2
        assert score.recent.sharpe == score.recent.sharpe, \
            "premise: the series must have a spread, or the Sharpe is nan before the DSR"
        assert score.recent.deflated_sharpe == score.recent.deflated_sharpe, \
            "the deflated Sharpe must be a number, not nan — check the moments order"
        assert 0.0 <= score.recent.deflated_sharpe <= 1.0

    def test_a_skewed_series_still_produces_a_number(self):
        """Negative skew is the carry signature and must not, on its own, make it undefined."""
        # Many small gains, a few large losses: negative skew, fat left tail.
        series = [FakeTrade(net=8.0, exit_time=datetime(2021, 1, 1, tzinfo=UTC)
                            + timedelta(days=31 * i)) for i in range(30)]
        series.append(FakeTrade(net=-200.0,
                                exit_time=datetime(2024, 1, 1, tzinfo=UTC)))
        score = score_candidate("skewed", series, BALANCE, recent_years=5.0)
        assert score.recent.deflated_sharpe == score.recent.deflated_sharpe, \
            "a negatively skewed series is a normal input, not an undefined one"


class TestHoldingPeriodAttribution:
    """P&L is spread over the months a position was OPEN, not lumped at its exit.

    Exit-bucketing puts a six-month hold's entire P&L into one month, which turns "months
    positive" into a measure of *exit clustering*. Carry holds for months, so its exit months
    are sparse by construction — which is why `tight stop` read as positive in only 7 of 21
    recent months while earning +1,688 over that window.
    """

    def test_a_hold_is_spread_across_its_months(self):
        from validation.scoring import attribute_by_hold

        trade = FakeTrade(net=300.0, exit_time=datetime(2026, 4, 15, tzinfo=UTC),
                          entry_time=datetime(2026, 2, 1, tzinfo=UTC))
        buckets = attribute_by_hold([trade])
        assert set(buckets) == {(2026, 2), (2026, 3), (2026, 4)}
        assert all(v == pytest.approx(100.0) for v in buckets.values())

    def test_a_within_month_hold_lands_in_one_month(self):
        from validation.scoring import attribute_by_hold

        trade = FakeTrade(net=50.0, exit_time=datetime(2026, 4, 20, tzinfo=UTC),
                          entry_time=datetime(2026, 4, 2, tzinfo=UTC))
        assert attribute_by_hold([trade]) == {(2026, 4): 50.0}

    def test_the_total_is_preserved(self):
        from validation.scoring import attribute_by_hold

        trades = [FakeTrade(net=n, exit_time=datetime(2026, 6, 1, tzinfo=UTC),
                            entry_time=datetime(2026, 1, 1, tzinfo=UTC))
                  for n in (10.0, -5.0, 20.0)]
        assert sum(attribute_by_hold(trades).values()) == pytest.approx(25.0)

    def test_a_year_boundary_is_handled(self):
        from validation.scoring import attribute_by_hold

        trade = FakeTrade(net=100.0, exit_time=datetime(2026, 1, 10, tzinfo=UTC),
                          entry_time=datetime(2025, 11, 1, tzinfo=UTC))
        assert set(attribute_by_hold([trade])) == {(2025, 11), (2025, 12), (2026, 1)}

    def test_a_long_hold_raises_the_months_positive_count(self):
        """**The effect this exists for.** One trade open for six months reports six months of
        activity rather than one, so a profitable hold stops looking like a single lucky exit.
        """
        # One trade held across six months, closing in the recent window.
        trade = FakeTrade(net=600.0, exit_time=datetime(2025, 6, 1, tzinfo=UTC),
                          entry_time=datetime(2025, 1, 1, tzinfo=UTC))
        score = score_candidate("one-long-hold", [trade], BALANCE, recent_years=5.0)
        assert score.recent.periods == 6, "a six-month hold touches six months"
        assert score.recent.periods_positive == 6, "and all six carry a positive share"


class TestTheEconomicsGate:
    """Is the return worth the capital? The question the other gates never ask.

    Carry passed four gates and returned under 1% a year against a term deposit's 3.5–4% with
    no drawdown and no work (D-064). A harness that cannot say *"this is real and pointless"*
    is incomplete, and this is the gate that says it.
    """

    def test_the_hurdle_is_the_higher_of_the_two_alternatives(self):
        """Taking drawdown risk has TWO alternatives: hold cash, or hold DD-matched equities."""
        from validation.scoring import EconomicsPolicy

        # Default (D-070): DD-matched passive blend of 3.5% cash + 9.0% NZX 50 (at 35% DD)
        # capped to the 10% soft halt = 3.5% + (10/35)*(9.0 - 3.5)% = 5.0714%/yr (~5.1%/yr).
        default = EconomicsPolicy()
        assert default.hurdle == pytest.approx(0.035 + (0.10 / 0.35) * (0.09 - 0.035))
        assert default.hurdle == pytest.approx(0.050714, abs=1e-4)

        # Unadjusted raw equity bar (equity_drawdown=None) recovers the pre-D-070 9.0% bar.
        raw_eq = EconomicsPolicy(risk_free=0.035, hurdle_multiple=2.0,
                                 equity_benchmark=0.09, equity_drawdown=None)
        assert raw_eq.hurdle == pytest.approx(0.09), "unadjusted equities are the higher bar here"

        # With a high risk-free multiple the risk-free floor wins over the equity bar.
        high = EconomicsPolicy(risk_free=0.06, hurdle_multiple=2.0,
                               equity_benchmark=0.09, equity_drawdown=None)
        assert high.hurdle == pytest.approx(0.12)

        # And the equity bar can be switched off.
        cash_only = EconomicsPolicy(risk_free=0.035, hurdle_multiple=2.0,
                                    equity_benchmark=None)
        assert cash_only.hurdle == pytest.approx(0.07)

    def test_invalid_drawdown_parameters_are_refused(self):
        from validation.scoring import EconomicsPolicy

        with pytest.raises(ValueError):
            EconomicsPolicy(equity_drawdown=0.0)
        with pytest.raises(ValueError):
            EconomicsPolicy(target_drawdown=-0.05)

    def test_a_return_below_the_hurdle_is_not_worth_it(self):
        from validation.scoring import compute_economics

        e = compute_economics(net=464.04, years=5.0, capital=9_600.0)
        assert e.annual_return == pytest.approx(0.0095, abs=0.001)
        assert not e.worth_it

    def test_a_return_above_the_hurdle_is_worth_it(self):
        from validation.scoring import compute_economics

        # +70% over five years on 10k is ~11.2%/yr, clear of a 9% hurdle.
        e = compute_economics(net=7_000.0, years=5.0, capital=10_000.0)
        assert e.annual_return > e.hurdle
        assert e.worth_it

    def test_the_return_is_compounded_not_summed(self):
        """Summing would flatter a long window; compounding is the honest figure."""
        from validation.scoring import compute_economics

        ten = compute_economics(net=10_000.0, years=10.0, capital=10_000.0)
        assert ten.annual_return == pytest.approx(2 ** 0.1 - 1, rel=1e-9)   # 100% over 10y
        assert ten.annual_return < 0.10, "not the naive 10% a year"

    def test_an_undefined_case_reports_rather_than_crashing(self):
        from validation.scoring import compute_economics

        e = compute_economics(net=100.0, years=0.0, capital=1_000.0)
        assert e.annual_return != e.annual_return       # nan
        assert not e.worth_it
        assert "undefined" in e.describe()

    def test_a_hurdle_multiple_below_one_is_refused(self):
        from validation.scoring import EconomicsPolicy

        with pytest.raises(ValueError):
            EconomicsPolicy(hurdle_multiple=0.5)


class TestTheEconomicsGateInTheVerdict:
    def test_a_candidate_that_passes_everything_else_can_still_be_refused(self):
        """**The D-064 case, pinned.**

        Profitable, calm, no crash, clears the deciding window and the worst case — and earns
        too little on the capital it needs. This is the test the old two-gate harness would
        have passed.
        """
        # 60 months of +3 on 1,700: +180 over 5 years = ~2.1%/yr, below the 5.07% DD-matched hurdle.
        trades = [FakeTrade(net=3.0 + (1.5 if i % 2 else -1.5),
                            exit_time=datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=31 * i))
                  for i in range(60)]
        score = score_candidate("real-but-pointless", trades, BALANCE, recent_years=5.0)

        assert score.recent.passes, "premise: the deciding window passes"
        assert score.worst_case.survivable, "premise: no crash"
        assert not score.economics.worth_it, "premise: the return is too small"
        assert not score.passes, "a statistically real but uneconomic result must be refused"

    def test_the_rejection_names_the_alternative(self):
        trades = [FakeTrade(net=3.0 + (1.5 if i % 2 else -1.5),
                            exit_time=datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=31 * i))
                  for i in range(60)]
        report = score_candidate("x", trades, BALANCE, recent_years=5.0).report()
        assert "does not clear" in report
        assert "term deposit" in report, "the rejection should say what it loses to"

    def test_the_capital_used_is_what_the_strategy_needs(self):
        """A crash in the history raises the required capital, which lowers the return."""
        crash = [FakeTrade(net=-900.0, exit_time=datetime(2006, 1, 1, tzinfo=UTC))]
        calm = [FakeTrade(net=8.0 + (4.0 if i % 2 else -4.0),
                          exit_time=datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=31 * i))
                for i in range(60)]
        score = score_candidate("crashed", crash + calm, BALANCE, recent_years=5.0)
        assert score.economics.capital > BALANCE, \
            "the return must be judged against the capital the strategy requires"

    def test_a_worthwhile_candidate_passes_all_three(self):
        """And the gate is not a blanket refusal — something can get through."""
        # +70% over five years, no crash, every month positive.
        trades = [FakeTrade(net=20.0 + (6.0 if i % 2 else -6.0),
                            exit_time=datetime(2021, 1, 1, tzinfo=UTC) + timedelta(days=31 * i))
                  for i in range(60)]
        score = score_candidate("good", trades, BALANCE, recent_years=5.0)
        assert score.recent.passes and score.worst_case.survivable
        assert score.economics.worth_it, "a ~70% five-year gain must clear a 9% hurdle"
        assert score.passes


class TestRefusals:
    def test_no_trades_is_rejected(self):
        score = score_candidate("empty", [], BALANCE)
        assert not score.passes
        assert "no trades" in score.recent.failures()

    def test_a_drawdown_beyond_the_halt_is_rejected(self):
        """A window that breaches the soft halt is a stop-out, not a strategy."""
        # A long run of gains then a loss big enough to breach 10% of 1,700.
        gains = month_trades("2021-01-01", 40, per_month=+5.0)
        crash = [FakeTrade(net=-400.0, exit_time=datetime(2025, 6, 1, tzinfo=UTC))]
        score = score_candidate("crashy", gains + crash, BALANCE, recent_years=5.0)
        assert score.recent.worst_drawdown > SOFT_HALT
        assert not score.recent.inside_halt
        assert "halt" in " ".join(score.recent.failures())

    def test_a_minority_of_positive_months_is_rejected(self):
        # 20 months up, 40 down: net can still be positive, but the majority test fails.
        trades = (month_trades("2021-01-01", 20, per_month=+30.0)
                  + month_trades("2022-09-01", 40, per_month=-10.0))
        score = score_candidate("lumpy", trades, BALANCE, recent_years=5.0)
        assert not score.recent.majority_positive

    def test_every_failure_is_named(self):
        score = score_candidate("empty", [], BALANCE)
        assert score.recent.failures(), "an empty score must explain itself"


def noisy(months: int = 60) -> list[FakeTrade]:
    """Alternating small wins and losses: a modest per-period Sharpe with a real variance.

    Deliberately not a level series (zero variance gives an undefined Sharpe) and deliberately
    not a strongly trending one (a Sharpe of ~3 saturates the ratio at 1.0 whatever the
    benchmark, making the deflation invisible and the test vacuous). Here the Sharpe is about
    0.05 per month, so the correction has room to bite.
    """
    base = datetime(2015, 1, 1, tzinfo=UTC)
    return [FakeTrade(net=+5.25 if index % 2 else -4.75,
                      exit_time=base + timedelta(days=31 * index))
            for index in range(months)]


class TestTheDeflationIsLive:
    """**A declared trial count that corrects for nothing is the defect (D-067).**

    ``E[max SR]`` is proportional to ``sqrt(variance_of_sharpe)``, so a zero variance makes the
    benchmark zero for *any* trial count: ``n_trials`` changes no verdict while reading as a
    correction. Every search script was in that state — declared trials, no variance — so the
    numbers they called "deflated Sharpe" were plain PSRs against zero.
    """

    def test_the_variance_comes_from_the_trials_recent_sharpes(self):
        quiet = CandidateScore("quiet", WindowScore("full"), WindowScore("r", sharpe=0.05))
        loud = CandidateScore("loud", WindowScore("full"), WindowScore("r", sharpe=0.15))
        assert variance_of_trial_sharpes([quiet, loud]) == \
            pytest.approx(statistics.variance([0.05, 0.15]))

    def test_one_trial_has_nothing_to_correct_for(self):
        only = CandidateScore("only", WindowScore("full"), WindowScore("r", sharpe=0.05))
        assert variance_of_trial_sharpes([only]) == 0.0
        assert variance_of_trial_sharpes([]) == 0.0

    def test_an_undefined_sharpe_is_not_a_variance(self):
        finite = CandidateScore("f", WindowScore("full"), WindowScore("r", sharpe=0.05))
        undefined = CandidateScore("u", WindowScore("full"),
                                   WindowScore("r", sharpe=float("nan")))
        assert variance_of_trial_sharpes([finite, undefined]) == 0.0

    def test_declaring_trials_without_a_variance_is_reported_as_inert(self):
        trades = month_trades("2015-01-01", 60, per_month=+8.0)
        score = score_candidate("inert", trades, BALANCE, n_trials=7)
        assert score.deflation_inert
        assert "INERT" in score.report(), "the report must say the correction did nothing"

    def test_a_single_trial_is_not_inert_it_is_just_undeclared(self):
        trades = month_trades("2015-01-01", 60, per_month=+8.0)
        assert not score_candidate("one", trades, BALANCE, n_trials=1).deflation_inert

    def test_supplying_the_variance_makes_it_live_and_lowers_the_number(self):
        """The measurement that makes the point: same trades, same declared trials, one number
        that corrects for selection and one that does not."""
        trades = noisy()
        inert = score_candidate("inert", trades, BALANCE, n_trials=7)
        live = score_candidate("live", trades, BALANCE, n_trials=7, variance_of_sharpe=0.01)

        assert inert.deflation_inert and not live.deflation_inert
        assert 0.0 < inert.recent.deflated_sharpe < 1.0, \
            "premise: the undeflated figure must be off both rails or the comparison is vacuous"
        assert live.recent.deflated_sharpe < inert.recent.deflated_sharpe, \
            "a real variance must deflate the figure, or the correction is still inert"


class TestDrawdown:
    def test_it_measures_peak_to_trough_not_the_ending(self):
        nets = [100.0, -50.0, 10.0]
        # peak 1800, trough 1750 -> 50/1700
        assert drawdown_fraction(nets, BALANCE) == pytest.approx(50.0 / BALANCE)

    def test_a_losing_run_from_the_start_counts(self):
        assert drawdown_fraction([-170.0], BALANCE) == pytest.approx(0.1)

    def test_an_over_100_percent_drawdown_is_expressible(self):
        """Ruin must be reportable, not capped at 100% — D-056 found 128.6%."""
        assert drawdown_fraction([-2000.0], BALANCE) > 1.0


class TestInertLookup:
    """A 'measured' model that measures nothing must say so, and a store must be readable."""

    @staticmethod
    def store(tmp_path, rows, *, schema="ny"):
        """A profile store. ``schema='old'`` writes the pre-migration columns only."""
        path = tmp_path / f"p-{schema}-{len(rows)}.sqlite"
        connection = sqlite3.connect(str(path))
        if schema == "ny":
            connection.execute(
                "CREATE TABLE spread_samples (symbol TEXT, ts INTEGER, hour INTEGER,"
                " weekday INTEGER, pips REAL, ny_hour INTEGER, ny_weekday INTEGER,"
                " PRIMARY KEY (symbol, ts))")
            for index, (ny_hour, pips) in enumerate(rows):
                connection.execute("INSERT INTO spread_samples VALUES (?,?,?,?,?,?,?)",
                                   ("EURUSD", 1_000_000 + index, 0, 0, pips, ny_hour, 0))
        else:
            connection.execute(
                "CREATE TABLE spread_samples (symbol TEXT, ts INTEGER, hour INTEGER,"
                " weekday INTEGER, pips REAL, PRIMARY KEY (symbol, ts))")
            for index, (moment, pips) in enumerate(rows):
                connection.execute("INSERT INTO spread_samples VALUES (?,?,?,?,?)",
                                   ("EURUSD", int(moment.timestamp()), moment.hour,
                                    moment.weekday(), pips))
        connection.commit()
        connection.close()
        return path

    def test_a_pre_migration_store_is_derived_not_ignored(self, tmp_path):
        """**The bug that made three runs lie about their costs.**

        The real store has no ``ny_hour`` column. The first version of ``from_store`` queried it
        unconditionally, the query raised, an ``except`` swallowed it, and an empty lookup came
        back — indistinguishable from "no data". Deriving the bucket from ``ts`` fixes it.
        """
        moment = datetime(2026, 10, 20, 21, tzinfo=UTC)      # NY hour 17
        rows = [(moment + timedelta(days=i), 7.1) for i in range(5)]
        path = self.store(tmp_path, rows, schema="old")
        lookup = MeasuredSpreadLookup.from_store(path)
        assert lookup.by_hour, "an old store must not read as empty"
        assert lookup.lookup("EURUSD", moment) == pytest.approx(7.1)
        assert lookup.coverage_over("EURUSD", [moment]) == 1.0

    def test_the_old_and_new_schemas_agree(self, tmp_path):
        """Same data, two schemas, same answer — otherwise the fix changed results."""
        moment = datetime(2026, 10, 20, 21, tzinfo=UTC)
        old = MeasuredSpreadLookup.from_store(
            self.store(tmp_path, [(moment + timedelta(days=i), 7.1) for i in range(5)],
                       schema="old"))
        new = MeasuredSpreadLookup.from_store(
            self.store(tmp_path, [(17, 7.1)] * 5, schema="ny"))
        assert old.lookup("EURUSD", moment) == new.lookup("EURUSD", moment)

    def test_coverage_is_zero_when_the_relevant_hour_is_absent(self, tmp_path):
        lookup = MeasuredSpreadLookup.from_store(self.store(tmp_path, [(9, 1.0)] * 5))
        # 21:00 UTC is 17:00 New York, and only NY 09 is measured.
        assert lookup.coverage_over("EURUSD", [datetime(2026, 10, 20, 21, tzinfo=UTC)]) == 0.0

    def test_coverage_is_full_when_every_hour_is_measured(self, tmp_path):
        """The key is hour-of-day, so an all-hours store covers ANY date — including 2005.

        This is why D-057's stated cause was wrong: coverage over the D1 history is 100%, not
        0%. The profile does not expire.
        """
        lookup = MeasuredSpreadLookup.from_store(
            self.store(tmp_path, [(h, 1.0) for h in range(24)] * 5))
        old = [datetime(2005, 6, 1, 21, tzinfo=UTC) + timedelta(days=i) for i in range(50)]
        assert lookup.coverage_over("EURUSD", old) == 1.0

    def test_coverage_is_a_fraction_between_the_two(self, tmp_path):
        lookup = MeasuredSpreadLookup.from_store(self.store(tmp_path, [(9, 1.0)] * 5))
        moments = ([datetime(2026, 10, 20, 13, tzinfo=UTC)]      # 09:00 NY — covered
                   + [datetime(2026, 10, 20, 3, tzinfo=UTC)])     # 23:00 NY — not covered
        assert lookup.coverage_over("EURUSD", moments) == pytest.approx(0.5)

    def test_an_empty_moment_list_is_zero_not_an_error(self, tmp_path):
        lookup = MeasuredSpreadLookup.from_store(self.store(tmp_path, [(9, 1.0)] * 5))
        assert lookup.coverage_over("EURUSD", []) == 0.0

    def test_a_missing_file_is_an_empty_lookup(self, tmp_path):
        assert MeasuredSpreadLookup.from_store(tmp_path / "nope.sqlite").coverage_over(
            "EURUSD", [datetime(2026, 10, 20, 13, tzinfo=UTC)]) == 0.0

    def test_a_non_profile_file_is_an_empty_lookup(self, tmp_path):
        path = tmp_path / "junk.sqlite"
        connection = sqlite3.connect(str(path))
        connection.execute("CREATE TABLE something_else (x INTEGER)")
        connection.commit()
        connection.close()
        assert MeasuredSpreadLookup.from_store(path).by_hour == {}
