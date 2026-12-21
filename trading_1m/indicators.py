"""Session-anchored VWAP, standard deviation bands, and RVOL indicator engine."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from datetime import date, datetime, time
import logging
import math
import statistics
from typing import Literal

from .config import IndicatorConfig, SessionConfig
from .models import BarData, IndicatorSnapshot, to_et

logger = logging.getLogger(__name__)


def build_tod_volume_profile(
    bars: Iterable[BarData],
    *,
    min_days: int = 3,
    max_days: int = 20,
) -> dict[time, float]:
    """Compute per-minute ET median volume across up to ``max_days`` recent sessions."""
    by_day_time: dict[date, dict[time, float]] = {}
    for bar in bars:
        ts_et = to_et(bar.timestamp)
        bucket = ts_et.timetz().replace(tzinfo=None, second=0, microsecond=0)
        day_map = by_day_time.setdefault(ts_et.date(), {})
        day_map[bucket] = float(bar.volume)

    if not by_day_time:
        return {}

    selected_days = sorted(by_day_time.keys())[-max(1, max_days) :]
    buckets: dict[time, list[float]] = {}
    for d in selected_days:
        for bucket, vol in by_day_time[d].items():
            if vol >= 0.0:
                buckets.setdefault(bucket, []).append(vol)

    profile: dict[time, float] = {}
    req_days = max(1, min_days)
    for bucket, vols in buckets.items():
        if len(vols) >= req_days:
            med = float(statistics.median(vols))
            if med > 0.0:
                profile[bucket] = med
    return profile


class SessionIndicatorEngine:
    """Stateful 1-minute indicator calculator strictly anchored to 09:30 ET.

    - Normalizes all bar timestamps to ``America/New_York``.
    - Filters out pre-market (< 09:30 ET) and after-hours (>= 16:00 ET) bars
      unless ``session_config.include_extended_hours`` is True.
    - When ``include_extended_hours`` is True, pre-market bars never pollute the
      09:30 ET regular-session VWAP accumulator (accumulators reset strictly at
      09:30 ET) and post-market bars leave the RTH VWAP/bands frozen.
    - Deduplicates bars by minute-truncated ET timestamp so recalculated updates
      for the same minute are ignored.
    """

    def __init__(
        self,
        indicator_config: IndicatorConfig | None = None,
        session_config: SessionConfig | None = None,
    ) -> None:
        self.indicator_config = indicator_config or IndicatorConfig()
        self.session_config = session_config or SessionConfig()

        self._session_date: date | None = None
        self._rth_reset_done_for_date: date | None = None
        self._cum_pv: float = 0.0
        self._cum_volume: float = 0.0
        self._vwap: float = 0.0
        self._m2: float = 0.0
        self._bar_index: int = 0
        self._volume_history: deque[float] = deque(maxlen=self.indicator_config.rvol_window)
        self._seen_minutes: set[datetime] = set()
        self._last_minute: datetime | None = None
        self._tod_volume_profile: dict[time, float] = {}
        self._prev_close: float | None = None
        self._tr_warmup: list[float] = []
        self._atr_1m: float | None = None
        self._vwap_history: deque[float] = deque(maxlen=11)
        self._side_history_30m: deque[int] = deque(maxlen=30)
        self._cur_5m_bucket: datetime | None = None
        self._cur_5m_close: float | None = None
        self._closes_5m_9: list[float] = []
        self._closes_5m_21: list[float] = []
        self._ema_5m_9: float | None = None
        self._ema_5m_21: float | None = None

    @property
    def tod_volume_profile(self) -> dict[time, float]:
        """Return copy of the active time-of-day median volume profile."""
        return dict(self._tod_volume_profile)

    def set_tod_volume_profile(self, profile: dict[time, float] | None) -> None:
        """Attach or clear the per-minute ET median volume baseline."""
        if not profile:
            self._tod_volume_profile = {}
            return
        self._tod_volume_profile = {
            k.replace(second=0, microsecond=0, tzinfo=None): float(v)
            for k, v in profile.items()
            if float(v) > 0.0
        }

    @property
    def session_date(self) -> date | None:
        """Return the active ET session date, or None before the first bar."""
        return self._session_date

    @property
    def last_minute(self) -> datetime | None:
        """Return the timestamp of the most recent regular-session bar processed."""
        return self._last_minute

    def _reset_accumulators(self) -> None:
        self._cum_pv = 0.0
        self._cum_volume = 0.0
        self._vwap = 0.0
        self._m2 = 0.0
        self._bar_index = 0
        self._volume_history.clear()
        self._prev_close = None
        self._tr_warmup.clear()
        self._atr_1m = None
        self._vwap_history.clear()
        self._side_history_30m.clear()
        self._cur_5m_bucket = None
        self._cur_5m_close = None
        self._closes_5m_9.clear()
        self._closes_5m_21.clear()
        self._ema_5m_9 = None
        self._ema_5m_21 = None

    def reset(self, session_date: date | None = None) -> None:
        """Reset all session-anchored accumulators and rolling volume history."""
        self._session_date = session_date
        self._rth_reset_done_for_date = None
        self._reset_accumulators()
        self._seen_minutes.clear()
        self._last_minute = None

    def _classify_phase(self, dt_et: datetime) -> Literal["pre", "rth", "post"]:
        t = dt_et.timetz().replace(tzinfo=None)
        if t < self.session_config.market_open:
            return "pre"
        if t < self.session_config.market_close:
            return "rth"
        return "post"

    def is_in_session(self, dt_et: datetime) -> bool:
        """Return True if timestamp falls within the configured trading session."""
        if self.session_config.include_extended_hours:
            return True
        return self._classify_phase(dt_et) == "rth"

    def update(self, bar: BarData) -> IndicatorSnapshot | None:
        """Process one 1-minute bar and return an IndicatorSnapshot, or None if ignored."""
        if bar.volume < 0:
            raise ValueError(f"Bar volume cannot be negative: {bar.volume}")

        ts_et = to_et(bar.timestamp)
        phase = self._classify_phase(ts_et)
        if not self.session_config.include_extended_hours and phase != "rth":
            logger.debug("Ignoring out-of-session bar at %s", ts_et.isoformat())
            return None

        bar_date = ts_et.date()
        if self._session_date is None or bar_date > self._session_date:
            logger.info("Resetting session indicators for new trading date %s", bar_date)
            self.reset(bar_date)
        elif bar_date < self._session_date:
            logger.debug("Ignoring stale bar from %s (current session %s)", bar_date, self._session_date)
            return None

        if phase == "post" and self._rth_reset_done_for_date != bar_date:
            logger.debug("Ignoring post-market bar at %s before an RTH baseline exists.", ts_et.isoformat())
            return None

        minute_key = bar.minute_key
        if minute_key in self._seen_minutes:
            logger.debug("Ignoring duplicate bar for minute %s", minute_key.isoformat())
            return None
        if self._last_minute is not None and minute_key < self._last_minute:
            logger.debug("Ignoring out-of-order bar %s < %s", minute_key.isoformat(), self._last_minute.isoformat())
            return None

        self._seen_minutes.add(minute_key)
        self._last_minute = minute_key

        # When extended hours are enabled, reset strictly on the first RTH bar (>= 09:30 ET)
        # so pre-market bars never contaminate the regular-session VWAP accumulator.
        if phase == "rth" and self._rth_reset_done_for_date != bar_date:
            if self._bar_index > 0:
                logger.info("Resetting VWAP/RVOL accumulators at regular session open for %s", bar_date)
            self._reset_accumulators()
            self._rth_reset_done_for_date = bar_date

        self._bar_index += 1

        # Compute RVOL against the rolling window of PRIOR session bars only.
        rvol: float | None = None
        avg_volume: float | None = None
        if len(self._volume_history) >= self.indicator_config.rvol_min_periods:
            avg_volume = sum(self._volume_history) / len(self._volume_history)
            if avg_volume > 0.0:
                rvol = bar.volume / avg_volume

        price = bar.vwap if (bar.vwap is not None and bar.vwap > 0.0) else bar.typical_price
        vol = float(bar.volume)

        # Post-market bars leave the regular-session VWAP and bands untouched.
        if phase != "post":
            if vol > 0.0:
                prev_volume = self._cum_volume
                old_vwap = price if prev_volume == 0.0 else self._vwap
                self._cum_pv += price * vol
                self._cum_volume = prev_volume + vol
                new_vwap = self._cum_pv / self._cum_volume
                if prev_volume > 0.0:
                    self._m2 += vol * (price - old_vwap) * (price - new_vwap)
                self._vwap = new_vwap
            elif self._cum_volume == 0.0:
                self._vwap = price

        self._volume_history.append(vol)

        vwap_std = math.sqrt(max(0.0, self._m2 / self._cum_volume)) if self._cum_volume > 0.0 else 0.0
        b1, b2 = self.indicator_config.band_multipliers

        tod_rvol: float | None = None
        bucket_t = ts_et.timetz().replace(tzinfo=None, second=0, microsecond=0)
        tod_baseline = self._tod_volume_profile.get(bucket_t)
        if tod_baseline is not None and tod_baseline > 0.0:
            tod_rvol = vol / tod_baseline

        if phase != "post":
            # 14-bar Wilder ATR
            if self._prev_close is None:
                tr = max(0.0, bar.high - bar.low)
            else:
                tr = max(
                    bar.high - bar.low,
                    abs(bar.high - self._prev_close),
                    abs(bar.low - self._prev_close),
                )
            self._prev_close = bar.close
            if self._atr_1m is None:
                self._tr_warmup.append(tr)
                if len(self._tr_warmup) >= 14:
                    self._atr_1m = sum(self._tr_warmup) / 14.0
            else:
                self._atr_1m = (self._atr_1m * 13.0 + tr) / 14.0

            # 10-bar VWAP slope
            self._vwap_history.append(self._vwap)

            # 30-bar VWAP cross count
            side = 1 if bar.close > self._vwap else (-1 if bar.close < self._vwap else 0)
            self._side_history_30m.append(side)

            # Completed 5m bar EMA(9) vs EMA(21) trend
            bucket_5m = ts_et.replace(minute=(ts_et.minute // 5) * 5, second=0, microsecond=0)
            if self._cur_5m_bucket is not None and bucket_5m != self._cur_5m_bucket and self._cur_5m_close is not None:
                c5 = self._cur_5m_close
                if self._ema_5m_9 is None:
                    self._closes_5m_9.append(c5)
                    if len(self._closes_5m_9) >= 9:
                        self._ema_5m_9 = sum(self._closes_5m_9) / 9.0
                else:
                    self._ema_5m_9 = c5 * (2.0 / 10.0) + self._ema_5m_9 * (1.0 - 2.0 / 10.0)
                if self._ema_5m_21 is None:
                    self._closes_5m_21.append(c5)
                    if len(self._closes_5m_21) >= 21:
                        self._ema_5m_21 = sum(self._closes_5m_21) / 21.0
                else:
                    self._ema_5m_21 = c5 * (2.0 / 22.0) + self._ema_5m_21 * (1.0 - 2.0 / 22.0)
            self._cur_5m_bucket = bucket_5m
            self._cur_5m_close = bar.close

        vwap_slope = (
            self._vwap_history[-1] - self._vwap_history[0]
            if len(self._vwap_history) == 11
            else None
        )
        ema_5m_trend = 0
        if self._ema_5m_9 is not None and self._ema_5m_21 is not None:
            if self._ema_5m_9 > self._ema_5m_21:
                ema_5m_trend = 1
            elif self._ema_5m_9 < self._ema_5m_21:
                ema_5m_trend = -1

        cross_count = 0
        prev_nz = 0
        for s in self._side_history_30m:
            if s == 0:
                continue
            if prev_nz != 0 and s != prev_nz:
                cross_count += 1
            prev_nz = s

        return IndicatorSnapshot(
            bar=bar,
            session_date=bar_date,
            bar_index=self._bar_index,
            vwap=self._vwap,
            vwap_std=vwap_std,
            upper_1sigma=self._vwap + b1 * vwap_std,
            lower_1sigma=self._vwap - b1 * vwap_std,
            upper_2sigma=self._vwap + b2 * vwap_std,
            lower_2sigma=self._vwap - b2 * vwap_std,
            rvol=rvol,
            avg_volume=avg_volume,
            cum_volume=self._cum_volume,
            tod_rvol=tod_rvol,
            atr_1m=self._atr_1m,
            vwap_slope=vwap_slope,
            ema_5m_trend=ema_5m_trend,
            vwap_cross_count_30m=cross_count,
        )
