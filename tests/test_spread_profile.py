"""The spread profile store.

The point of the store is that it **accumulates**: the 150s reading in V29 covered one calm
hour and could not, by construction, say anything about the other twenty-three. These tests
pin the properties that make accumulation trustworthy — bucketing, coverage, and idempotence.
"""

from __future__ import annotations

import itertools
import statistics
from datetime import datetime, timezone

import pytest

from costs.spread_profile import HourProfile, SpreadProfile, SpreadSample

#: Monotonic counter so samples within the same hour get distinct timestamps. The store is
#: idempotent on (symbol, ts) — which is correct behaviour, but it means two samples built
#: from the identical moment collapse into one and quietly understate the count.
_counter = itertools.count()


def sample(symbol: str, hour: int, pips: float, day: int = 1) -> SpreadSample:
    tick = next(_counter)
    return SpreadSample.from_moment(
        symbol,
        datetime(2026, 6, day, hour, tick % 60, (tick // 60) % 60, tzinfo=timezone.utc),
        pips,
    )


class TestBucketing:
    def test_samples_bucket_by_utc_hour(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 9, 1.1), sample("EURUSD", 9, 1.3),
                          sample("EURUSD", 14, 2.0)])
            hourly = {p.hour: p for p in store.hourly("EURUSD")}
            assert set(hourly) == {9, 14}
            assert hourly[9].count == 2
            assert hourly[9].median == pytest.approx(1.2)
            assert hourly[14].median == pytest.approx(2.0)

    def test_hours_come_back_in_order(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            for hour in (17, 3, 11):
                store.record([sample("EURUSD", hour, 1.0)])
            assert [p.hour for p in store.hourly("EURUSD")] == [3, 11, 17]

    def test_symbols_are_kept_separate(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 9, 1.0), sample("USDJPY", 9, 2.0)])
            assert store.hourly("EURUSD")[0].median == pytest.approx(1.0)
            assert store.hourly("USDJPY")[0].median == pytest.approx(2.0)

    def test_the_timestamp_round_trips(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 9, 1.0, day=5)])
            first, last, _ = store.coverage()
            assert first.day == 5 and first.hour == 9


class TestStatistics:
    def test_percentiles_track_a_skewed_distribution(self, tmp_path):
        """A single median would hide an hour that is usually cheap and occasionally awful."""
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 21, p) for p in (1.0, 1.0, 1.1, 1.1, 9.0)])
            hour = store.hourly("EURUSD")[0]
            assert hour.median == pytest.approx(1.1)
            assert hour.worst == pytest.approx(9.0)
            assert hour.p90 >= hour.median

    def test_spread_ratio_exposes_volatility_within_an_hour(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 9, p) for p in (1.0, 1.0, 1.0, 3.0)])
            assert store.hourly("EURUSD")[0].spread_ratio > 1.5

    def test_a_flat_hour_has_a_ratio_of_one(self):
        flat = HourProfile(hour=9, count=10, median=1.0, p10=1.0, p90=1.0, worst=1.0)
        assert flat.spread_ratio == pytest.approx(1.0)

    def test_overall_aggregates_every_sample(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 3, 1.0), sample("EURUSD", 20, 3.0)])
            overall = store.overall("EURUSD")
            assert overall.count == 2
            assert overall.median == pytest.approx(2.0)


class TestAccumulation:
    def test_it_accumulates_across_openings(self, tmp_path):
        """The whole reason the store exists: repeated short runs build the profile."""
        path = tmp_path / "p.sqlite"
        with SpreadProfile(path) as store:
            store.record([sample("EURUSD", 5, 1.0)])
        with SpreadProfile(path) as store:
            store.record([sample("EURUSD", 15, 2.0)])
            assert store.total_samples() == 2
            assert {p.hour for p in store.hourly("EURUSD")} == {5, 15}

    def test_recording_the_same_moment_twice_is_idempotent(self, tmp_path):
        moment = datetime(2026, 6, 10, 9, 30, tzinfo=timezone.utc)
        first = SpreadSample.from_moment("EURUSD", moment, 1.0)
        second = SpreadSample.from_moment("EURUSD", moment, 1.5)
        assert first.ts == second.ts, "fixture premise: the same instant"
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([first])
            store.record([second])
            assert store.total_samples() == 1
            assert store.hourly("EURUSD")[0].median == pytest.approx(1.5)

    def test_recording_nothing_is_safe(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            assert store.record([]) == 0
            assert store.total_samples() == 0


class TestCoverage:
    def test_uncovered_hours_are_reported(self, tmp_path):
        """A three-hour profile is not a profile, and the API must say so."""
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 9, 1.0), sample("EURUSD", 10, 1.0)])
            assert store.uncovered_hours() == [h for h in range(24) if h not in (9, 10)]

    def test_a_full_day_has_no_gaps(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", h, 1.0) for h in range(24)])
            assert store.uncovered_hours() == []

    def test_coverage_reports_the_span(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 1, 1.0, day=1),
                          sample("EURUSD", 23, 1.0, day=3)])
            first, last, hours = store.coverage()
            assert first.day == 1 and last.day == 3
            assert hours == [1, 23]

    def test_an_empty_store_reports_nothing_rather_than_crashing(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            first, last, hours = store.coverage()
            assert first is None and last is None and hours == []
            assert store.uncovered_hours() == list(range(24))
            assert store.overall("EURUSD").count == 0


class TestSessions:
    def test_the_rollover_window_is_identified(self, tmp_path):
        """R-4.4's danger window is 20:00-22:00 UTC and it must be separately visible."""
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 21, 8.0), sample("EURUSD", 9, 1.0)])
            sessions = dict(store.session_summary("EURUSD"))
            assert "rollover" in sessions
            assert sessions["rollover"].median == pytest.approx(8.0)

    def test_sessions_only_appear_when_covered(self, tmp_path):
        # Hour 9 UTC is London (07-16). Tokyo is 00-08, so it is correctly absent.
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 9, 1.0)])
            names = {name for name, _ in store.session_summary("EURUSD")}
            assert names == {"London"}

    def test_the_worst_hour_drives_the_session_figure(self, tmp_path):
        # 20 and 21 are both in the rollover window; the worse one must not be averaged away.
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 20, 1.0), sample("EURUSD", 21, 9.0)])
            sessions = dict(store.session_summary("EURUSD"))
            assert sessions["rollover"].worst == pytest.approx(9.0)


class TestExport:
    def test_json_carries_the_gaps_not_just_the_numbers(self, tmp_path):
        import json
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 9, 1.1)])
            payload = json.loads(store.to_json())
            assert payload["samples"] == 1
            assert payload["hours_covered"] == [9]
            assert len(payload["hours_missing"]) == 23
            assert payload["symbols"]["EURUSD"][0]["median"] == pytest.approx(1.1)


class TestSampleConstruction:
    def test_a_sample_records_its_own_bucket(self):
        s = SpreadSample.from_moment(
            "eurusd", datetime(2026, 6, 10, 14, 30, tzinfo=timezone.utc), 1.25)
        assert s.symbol == "EURUSD"
        assert s.hour == 14
        assert s.pips == pytest.approx(1.25)

    def test_a_non_utc_moment_is_converted_not_stored_as_given(self):
        # 23:00 in UTC+2 is 21:00 UTC, which is the rollover window. Bucketing the local
        # hour would misfile it into the wrong session entirely.
        from datetime import timedelta
        tz = timezone(timedelta(hours=2))
        s = SpreadSample.from_moment("EURUSD", datetime(2026, 6, 10, 23, tzinfo=tz), 1.0)
        assert s.hour == 21
