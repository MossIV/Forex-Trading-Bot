"""The spread profile store.

The point of the store is that it **accumulates**: the 150s reading in V29 covered one calm
hour and could not, by construction, say anything about the other twenty-three. These tests
pin the properties that make accumulation trustworthy — bucketing, coverage, and idempotence.
"""

from __future__ import annotations

import itertools
import sqlite3
import statistics
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from costs.spread_profile import HourProfile, SpreadProfile, SpreadSample

#: Monotonic counter so samples within the same hour get distinct timestamps. The store is
#: idempotent on (symbol, ts) — which is correct behaviour, but it means two samples built
#: from the identical moment collapse into one and quietly understate the count.
_counter = itertools.count()


def sample(symbol: str, hour: int, pips: float, day: int = 1) -> SpreadSample:
    """A sample taken at ``hour`` **New York local** — the bucket key (D-052).

    Built in the session timezone rather than in UTC so that the ``hour`` argument means the
    bucket it lands in. Passing a UTC hour here would put the sample somewhere else entirely
    and make every expectation in this file read as a magic number.
    """
    tick = next(_counter)
    return SpreadSample.from_moment(
        symbol,
        datetime(2026, 6, day, hour, tick % 60, (tick // 60) % 60,
                 tzinfo=ZoneInfo("America/New_York")),
        pips,
    )


class TestBucketing:
    def test_samples_bucket_by_session_hour(self, tmp_path):
        """Buckets are keyed on **New York local hour** (D-052), not UTC.

        The rollover follows 17:00 New York and moves with US DST, so a UTC-keyed bucket
        blends two regimes that never coexist. The fixture builds samples in New York, so the
        hours asserted here are the ones the buckets are keyed on.
        """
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
            # `coverage()` reports instants in UTC and the fixture is built in New York, so
            # the round trip is checked in the session timezone rather than in UTC.
            local = first.astimezone(ZoneInfo("America/New_York"))
            assert local.day == 5 and local.hour == 9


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
            # `coverage()` reports instants in UTC; the fixtures are built in New York, so
            # compare in the session timezone rather than assuming the UTC day matches. A
            # 23:00 New York sample is the *next* day in UTC.
            assert first.astimezone(ZoneInfo("America/New_York")).day == 1
            assert last.astimezone(ZoneInfo("America/New_York")).day == 3
            assert hours == [1, 23]

    def test_an_empty_store_reports_nothing_rather_than_crashing(self, tmp_path):
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            first, last, hours = store.coverage()
            assert first is None and last is None and hours == []
            assert store.uncovered_hours() == list(range(24))
            assert store.overall("EURUSD").count == 0


class TestMigration:
    """Converting a store that predates the New York key (D-052)."""

    @staticmethod
    def _old_store(path, rows: list[tuple[str, datetime, float]]):
        """A store in the ORIGINAL schema — UTC hour, no New York columns."""
        connection = sqlite3.connect(str(path))
        connection.execute(
            "CREATE TABLE spread_samples (symbol TEXT, ts INTEGER, hour INTEGER, "
            "weekday INTEGER, pips REAL, PRIMARY KEY (symbol, ts))"
        )
        for symbol, moment, pips in rows:
            connection.execute(
                "INSERT INTO spread_samples VALUES (?,?,?,?,?)",
                (symbol, int(moment.timestamp()), moment.hour, moment.weekday(), pips),
            )
        connection.commit()
        connection.close()

    def test_an_old_store_is_backfilled_from_ts(self, tmp_path):
        """``ts`` is stored, so the New York hour is a pure function of data already present."""
        path = tmp_path / "old.sqlite"
        self._old_store(path, [("EURUSD", datetime(2026, 10, 20, 21, tzinfo=timezone.utc), 1.1)])

        with SpreadProfile(path) as store:
            assert store.migrated == 1, "the row should have been backfilled"
            rows = store._conn.execute(
                "SELECT ny_hour, ny_weekday FROM spread_samples").fetchall()
            assert rows == [(17, 1)], "21:00 UTC in October is 17:00 New York"
            assert store.coverage()[2] == [17], "coverage is now reported in New York hours"

    def test_the_migration_is_idempotent(self, tmp_path):
        path = tmp_path / "old.sqlite"
        self._old_store(path, [("EURUSD", datetime(2026, 10, 20, 21, tzinfo=timezone.utc), 1.1)])
        with SpreadProfile(path) as store:
            assert store.migrated == 1
        with SpreadProfile(path) as store:
            assert store.migrated == 0, "a second open must not re-backfill"
            assert store.coverage()[2] == [17]

    def test_a_fresh_store_reports_no_migration(self, tmp_path):
        with SpreadProfile(tmp_path / "new.sqlite") as store:
            assert store.migrated == 0

    def test_the_rollover_lands_in_one_bucket_across_both_dst_eras(self, tmp_path):
        """**The whole point of the change.**

        Before: 21:00 UTC (EDT) and 22:00 UTC (EST) were two different buckets, so each one
        blended the rollover with a calm hour and understated it. After: both are 17:00 New
        York and land in the same bucket, where the rollover is not diluted.
        """
        path = tmp_path / "dst.sqlite"
        self._old_store(path, [
            ("EURUSD", datetime(2026, 10, 20, 21, tzinfo=timezone.utc), 9.2),   # EDT rollover
            ("EURUSD", datetime(2026, 11, 10, 22, tzinfo=timezone.utc), 6.5),   # EST rollover
        ])
        with SpreadProfile(path) as store:
            buckets = {p.hour: p for p in store.hourly("EURUSD")}
            assert set(buckets) == {17}, "both eras must key to New York hour 17"
            assert buckets[17].count == 2

    def test_both_eras_would_have_been_split_before(self, tmp_path):
        """Pin the defect, so a regression to UTC bucketing is visible rather than silent.

        The legacy UTC columns are still written, and reading them shows the two hours that
        used to be treated as unrelated.
        """
        path = tmp_path / "dst.sqlite"
        self._old_store(path, [
            ("EURUSD", datetime(2026, 10, 20, 21, tzinfo=timezone.utc), 9.2),
            ("EURUSD", datetime(2026, 11, 10, 22, tzinfo=timezone.utc), 6.5),
        ])
        with SpreadProfile(path) as store:
            utc_hours = [r[0] for r in store._conn.execute(
                "SELECT DISTINCT hour FROM spread_samples ORDER BY hour")]
            assert utc_hours == [21, 22], "the old key really did split them"


class TestSessions:
    def test_the_rollover_window_is_identified(self, tmp_path):
        """R-4.4's danger window is 16:00-19:00 New York and must be separately visible.

        Anchored on New York, not on a UTC hour: it was 20:00-22:00 UTC when the profile was
        UTC-keyed, and that window moved with DST (D-052).
        """
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 17, 8.0), sample("EURUSD", 9, 1.0)])
            sessions = dict(store.session_summary("EURUSD"))
            assert "rollover" in sessions
            assert sessions["rollover"].median == pytest.approx(8.0)

    def test_sessions_only_appear_when_covered(self, tmp_path):
        # Hour 9 New York is in the New York session (08-17). London is 03-08, so it is
        # correctly absent — the windows are New York local hours (D-052).
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 9, 1.0)])
            names = {name for name, _ in store.session_summary("EURUSD")}
            assert names == {"New York"}

    def test_the_worst_hour_drives_the_session_figure(self, tmp_path):
        # 16 and 18 are both in the rollover window (16-19 New York); the worse one must not
        # be averaged away.
        with SpreadProfile(tmp_path / "p.sqlite") as store:
            store.record([sample("EURUSD", 16, 1.0), sample("EURUSD", 18, 9.0)])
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
