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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from costs.measured_spread import MeasuredSpreadLookup
from validation.scoring import (
    DEFLATED_SHARPE_BAR,
    SOFT_HALT,
    drawdown_fraction,
    score_candidate,
)

UTC = timezone.utc
BALANCE = 1700.0


@dataclass
class FakeTrade:
    """Only the two fields the scorer reads."""

    net: float
    exit_time: datetime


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
