"""Unit tests for Gate A (D-071) BlackBull US equities opening-bell spread sampler."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from scripts.sample_us_equities_open import (
    GATE_A_EXTRA_SPREAD_BUDGET_USD,
    classify_ny_window,
    format_report,
    next_ny_open_window,
    summarize_ticks,
)


class TestClassifyNyWindow:
    def test_est_winter_windows(self):
        # 2026-01-15 is EST (UTC-5): 09:30 NY = 14:30 UTC
        assert classify_ny_window(datetime(2026, 1, 15, 14, 29, tzinfo=timezone.utc)) == "pre_open"
        assert classify_ny_window(datetime(2026, 1, 15, 14, 30, tzinfo=timezone.utc)) == "or_bar"
        assert classify_ny_window(datetime(2026, 1, 15, 14, 34, 59, tzinfo=timezone.utc)) == "or_bar"
        assert classify_ny_window(datetime(2026, 1, 15, 14, 35, tzinfo=timezone.utc)) == "entry_window"
        assert classify_ny_window(datetime(2026, 1, 15, 14, 44, 59, tzinfo=timezone.utc)) == "entry_window"
        assert classify_ny_window(datetime(2026, 1, 15, 14, 45, tzinfo=timezone.utc)) == "regular_session"
        assert classify_ny_window(datetime(2026, 1, 15, 21, 0, tzinfo=timezone.utc)) == "after_hours"

    def test_edt_summer_windows(self):
        # 2026-07-15 is EDT (UTC-4): 09:30 NY = 13:30 UTC
        assert classify_ny_window(datetime(2026, 7, 15, 13, 29, tzinfo=timezone.utc)) == "pre_open"
        assert classify_ny_window(datetime(2026, 7, 15, 13, 30, tzinfo=timezone.utc)) == "or_bar"
        assert classify_ny_window(datetime(2026, 7, 15, 13, 35, tzinfo=timezone.utc)) == "entry_window"
        assert classify_ny_window(datetime(2026, 7, 15, 13, 45, tzinfo=timezone.utc)) == "regular_session"

    def test_naive_timestamp_rejected(self):
        with pytest.raises(ValueError, match="timezone-aware"):
            classify_ny_window(datetime(2026, 1, 15, 14, 35))


class TestNextNyOpenWindow:
    def test_skips_weekend_to_monday(self):
        # Saturday 2026-11-21 15:00 UTC -> Monday 2026-11-23 09:29 EST = 14:29 UTC
        sat = datetime(2026, 11, 21, 15, 0, tzinfo=timezone.utc)
        nxt = next_ny_open_window(sat, (9, 29))
        assert nxt == datetime(2026, 11, 23, 14, 29, tzinfo=timezone.utc)

    def test_after_open_advances_to_next_weekday(self):
        # Friday 2026-11-20 15:00 UTC (10:00 EST) -> Monday 2026-11-23 14:29 UTC
        fri = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
        nxt = next_ny_open_window(fri, (9, 29))
        assert nxt == datetime(2026, 11, 23, 14, 29, tzinfo=timezone.utc)


class TestSummarizeTicksAndBudget:
    def _tick(self, sym: str, spr: float, mid: float = 100.0, win: str = "entry_window", day: str = "2026-11-23"):
        return {
            "symbol": sym,
            "spread_usd": spr,
            "mid_usd": mid,
            "window": win,
            "ny_date": day,
        }

    def test_passes_when_median_delta_within_budget(self):
        baseline = {"NVDA": 0.03, "DDOG": 0.04}
        ticks = [
            self._tick("NVDA", 0.05),  # delta +0.02
            self._tick("NVDA", 0.06),  # delta +0.03
            self._tick("NVDA", 0.07),  # delta +0.04 -> median 0.06, delta +0.03
            self._tick("DDOG", 0.08),  # delta +0.04
            self._tick("DDOG", 0.09),  # delta +0.05
            self._tick("DDOG", 0.10),  # delta +0.06 -> median 0.09, delta +0.05
            self._tick("NVDA", 0.50, win="or_bar"),  # ignored: wrong window
        ]
        rep = summarize_ticks(ticks, window="entry_window", baseline_spreads=baseline)
        assert rep.sessions == 1
        assert rep.symbols_quoted == 2
        assert rep.total_quotes == 6
        assert rep.cross_section_median_delta_usd == pytest.approx(0.04)
        assert rep.passes_budget is True
        assert "PASS" in format_report(rep)

    def test_fails_when_median_delta_exceeds_budget(self):
        baseline = {"NVDA": 0.03, "DDOG": 0.04}
        ticks = [
            self._tick("NVDA", 0.12),  # delta +0.09 > 0.06
            self._tick("DDOG", 0.15),  # delta +0.11 > 0.06
        ]
        rep = summarize_ticks(
            ticks,
            window="entry_window",
            baseline_spreads=baseline,
            budget_usd=GATE_A_EXTRA_SPREAD_BUDGET_USD,
        )
        assert rep.cross_section_median_delta_usd == pytest.approx(0.10)
        assert rep.passes_budget is False
        assert "FAIL" in format_report(rep)

    def test_fails_when_no_quotes_in_window(self):
        rep = summarize_ticks([], window="entry_window", baseline_spreads={"NVDA": 0.03})
        assert rep.symbols_quoted == 0
        assert rep.passes_budget is False
