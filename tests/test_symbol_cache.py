"""The symbol-record store, which exists so a backtest does not need a live token.

The behaviour that matters is the **fallback**: when the broker is unreachable, a run must
still be able to build its cost model from stored facts. The failure modes are the interesting
ones — a missing file, a corrupt file, and a file whose FX table was never written must each
produce a clear refusal rather than a wrong number.
"""

from __future__ import annotations

import json

from data.symbol_cache import KEPT_FIELDS, SymbolRecordCache


def record(**overrides) -> dict:
    base = {
        "symbolName": "EURUSD", "symbolId": 1, "digits": 5, "pipPosition": 4,
        "lotSize": 10_000_000, "measurementUnits": "EUR", "minVolume": 1000,
        "maxVolume": 150_000_000, "stepVolume": 1000, "commissionType": 2,
        "preciseTradingCommissionRate": 200_000_000, "preciseMinCommission": 0,
        "minCommissionType": 1, "swapCalculationType": 0, "swapLong": -0.71,
        "swapShort": 0.16, "swapRollover3Days": 3, "swapTime": 1260,
        "swapPeriod": 24, "chargeSwapAtWeekends": False,
    }
    base.update(overrides)
    return base


class TestRoundTrip:
    def test_save_then_load(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "records.json")
        assert store.save({"EURUSD": record()}) == 1
        assert store.get("EURUSD")["digits"] == 5

    def test_symbol_names_are_case_insensitive(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "records.json")
        store.save({"eurusd": record()})
        assert store.get("EURUSD") is not None

    def test_the_fx_table_round_trips(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "records.json")
        store.save({"EURUSD": record()}, {"NZD": 1.0, "USD": 1.7})
        assert store.load_fx() == {"NZD": 1.0, "USD": 1.7}

    def test_a_save_without_fx_leaves_no_fx(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "records.json")
        store.save({"EURUSD": record()})
        assert store.load_fx() == {}

    def test_only_the_allow_listed_fields_are_kept(self, tmp_path):
        """Copying whatever the broker sends is how a cache silently grows a dependency on an
        undocumented schema."""
        store = SymbolRecordCache(tmp_path / "records.json")
        store.save({"EURUSD": record(unexpectedBlob={"deep": [1, 2, 3]}, symbolId2=99)})
        stored = store.get("EURUSD")
        assert "unexpectedBlob" not in stored
        assert "symbolId2" not in stored
        assert set(stored) <= set(KEPT_FIELDS)

    def test_a_symbol_id_is_kept(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "records.json")
        store.save({"EURUSD": record()})
        assert store.get("EURUSD")["symbolId"] == 1


class TestMissingAndCorrupt:
    def test_no_file_is_an_empty_cache_not_an_error(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "nope.json")
        assert store.load() == {}
        assert store.load_fx() == {}
        assert store.written_at() is None
        assert "empty" in store.describe()

    def test_a_corrupt_file_is_an_empty_cache(self, tmp_path):
        path = tmp_path / "records.json"
        path.write_text("{not json at all", encoding="utf-8")
        store = SymbolRecordCache(path)
        assert store.load() == {}
        assert store.written_at() is None

    def test_a_json_file_of_the_wrong_shape_is_an_empty_cache(self, tmp_path):
        path = tmp_path / "records.json"
        path.write_text(json.dumps({"symbols": "not a dict"}), encoding="utf-8")
        assert SymbolRecordCache(path).load() == {}

    def test_a_missing_written_at_does_not_raise(self, tmp_path):
        path = tmp_path / "records.json"
        path.write_text(json.dumps({"symbols": {"EURUSD": record()}}), encoding="utf-8")
        store = SymbolRecordCache(path)
        assert store.written_at() is None
        assert store.load() != {}


class TestCoverage:
    def test_covers_reports_whether_an_offline_run_is_possible(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "records.json")
        store.save({"EURUSD": record(), "GBPUSD": record(symbolName="GBPUSD")})
        assert store.covers(["EURUSD", "GBPUSD"])
        assert store.covers(["eurusd"])
        assert not store.covers(["EURUSD", "USDJPY"])

    def test_an_empty_cache_covers_nothing(self, tmp_path):
        assert not SymbolRecordCache(tmp_path / "nope.json").covers(["EURUSD"])


class TestStalenessIsVisible:
    def test_written_at_is_recorded_and_described(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "records.json")
        store.save({"EURUSD": record()}, {"NZD": 1.0})
        assert store.written_at() is not None
        described = store.describe()
        assert "1 symbols" in described
        assert "ago" in described, "age must be visible — a stale record costs trades wrongly"

    def test_saving_twice_overwrites_rather_than_appends(self, tmp_path):
        store = SymbolRecordCache(tmp_path / "records.json")
        store.save({"EURUSD": record(digits=5)})
        store.save({"EURUSD": record(digits=3)})
        assert store.get("EURUSD")["digits"] == 3
        assert len(store.load()) == 1
