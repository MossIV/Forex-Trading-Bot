"""Export/import of spread samples, and the properties that make it safe.

The transfer exists to avoid coupling two machines: a one-time file, not a lasting link.
These tests pin the properties that make that safe — idempotence, exact round-trip, and a
diagnosable error on a malformed line.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from costs.spread_profile import SpreadProfile, SpreadSample  # noqa: E402
from scripts.spread_transfer import (  # noqa: E402
    Sample,
    export_samples,
    import_samples,
    read_jsonl,
    write_jsonl,
)


def build_store(path: Path, rows: list[tuple[str, int, int, int, float]]) -> None:
    with SpreadProfile(path) as store:
        store.record([SpreadSample(symbol=s, ts=t, hour=h, weekday=w, pips=p)
                      for s, t, h, w, p in rows])


SAMPLE_ROWS = [
    ("EURUSD", 1792131295, 20, 4, 1.10),
    ("EURUSD", 1792131296, 20, 4, 1.30),
    ("EURJPY", 1792131295, 20, 4, 7.80),
]


class TestExport:
    def test_exports_every_sample_oldest_first(self, tmp_path):
        build_store(tmp_path / "s.sqlite", SAMPLE_ROWS)
        samples = export_samples(tmp_path / "s.sqlite")
        assert len(samples) == 3
        assert [s.ts for s in samples] == [1792131295, 1792131295, 1792131296]

    def test_an_empty_store_exports_nothing(self, tmp_path):
        with SpreadProfile(tmp_path / "s.sqlite"):
            pass
        assert export_samples(tmp_path / "s.sqlite") == []

    def test_writes_valid_jsonl_one_per_line(self, tmp_path):
        samples = [Sample("EURUSD", 1, 20, 4, 1.1), Sample("EURJPY", 2, 20, 4, 7.8)]
        out = tmp_path / "x.jsonl"
        assert write_jsonl(samples, out) == 2
        lines = out.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 2
        for line in lines:
            assert set(json.loads(line)) == {
                "symbol", "ts", "hour", "weekday", "pips", "ny_hour", "ny_weekday"}


class TestRoundTrip:
    def test_export_then_import_reproduces_the_rows_exactly(self, tmp_path):
        build_store(tmp_path / "a.sqlite", SAMPLE_ROWS)
        out = tmp_path / "x.jsonl"
        write_jsonl(export_samples(tmp_path / "a.sqlite"), out)

        before, after = import_samples(read_jsonl(out), tmp_path / "b.sqlite")
        assert (before, after) == (0, 3)
        assert export_samples(tmp_path / "a.sqlite") == export_samples(tmp_path / "b.sqlite")

    def test_importing_twice_changes_nothing_the_second_time(self, tmp_path):
        """Idempotence is what makes re-running safe without reasoning about which rows
        are new — and what lets the export deliberately include already-present rows."""
        build_store(tmp_path / "a.sqlite", SAMPLE_ROWS)
        out = tmp_path / "x.jsonl"
        write_jsonl(export_samples(tmp_path / "a.sqlite"), out)

        first = import_samples(read_jsonl(out), tmp_path / "b.sqlite")
        second = import_samples(read_jsonl(out), tmp_path / "b.sqlite")
        assert first == (0, 3)
        assert second == (3, 3), "a second import must add nothing"

    def test_a_full_export_onto_a_populated_store_only_adds_the_new_rows(self, tmp_path):
        # The real case: the source has rows the target already has, plus 147 it does not.
        build_store(tmp_path / "src.sqlite", SAMPLE_ROWS)
        build_store(tmp_path / "dst.sqlite", SAMPLE_ROWS[:2])
        out = tmp_path / "x.jsonl"
        write_jsonl(export_samples(tmp_path / "src.sqlite"), out)

        before, after = import_samples(read_jsonl(out), tmp_path / "dst.sqlite")
        assert (before, after) == (2, 3)
        assert after - before == 1, "only the missing row is added"

    def test_pips_survive_the_round_trip(self, tmp_path):
        build_store(tmp_path / "a.sqlite", [("EURJPY", 1792131295, 20, 4, 7.80)])
        out = tmp_path / "x.jsonl"
        write_jsonl(export_samples(tmp_path / "a.sqlite"), out)
        import_samples(read_jsonl(out), tmp_path / "b.sqlite")
        assert export_samples(tmp_path / "b.sqlite")[0].pips == pytest.approx(7.80)


class TestMalformedInput:
    def test_a_bad_line_is_reported_with_its_line_number(self, tmp_path):
        # In a 1,300-line file a bare parse error is a needle. Name the line.
        out = tmp_path / "x.jsonl"
        out.write_text(
            json.dumps({"symbol": "EURUSD", "ts": 1, "hour": 20, "weekday": 4, "pips": 1.1})
            + "\n" + "{not json}\n", encoding="utf-8")
        with pytest.raises(ValueError, match=r":2:"):
            read_jsonl(out)

    def test_a_missing_field_is_reported(self, tmp_path):
        out = tmp_path / "x.jsonl"
        out.write_text(json.dumps({"symbol": "EURUSD", "ts": 1}) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="missing"):
            read_jsonl(out)

    def test_blank_lines_are_skipped(self, tmp_path):
        out = tmp_path / "x.jsonl"
        out.write_text(
            json.dumps({"symbol": "EURUSD", "ts": 1, "hour": 20, "weekday": 4, "pips": 1.1})
            + "\n\n\n", encoding="utf-8")
        assert len(read_jsonl(out)) == 1


class TestNoCoupling:
    def test_the_transfer_touches_only_files_not_network_or_processes(self):
        """The point of a file transfer is that neither machine has to be reachable from
        the other. A socket, subprocess or ssh here would quietly reintroduce the link."""
        source = (REPO / "scripts" / "spread_transfer.py").read_text(encoding="utf-8")
        for forbidden in ("socket", "subprocess", "paramiko", "ssh", "requests", "urllib"):
            assert f"import {forbidden}" not in source, (
                f"{forbidden} in the transfer path would make it a live link, not a file"
            )
