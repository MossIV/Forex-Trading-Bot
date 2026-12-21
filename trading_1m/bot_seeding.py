"""Exchange calendar sync, session backfill, gap recovery, and TOD volume profile seeding."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

from .indicators import build_tod_volume_profile
from .models import ET_TZ, BarData, to_et

logger = logging.getLogger("trading_1m")


class SessionSeedingMixin:
    """Manages exchange schedule sync, contract cache warming, historical backfill, and TOD profiles."""

    async def _ensure_session_schedule(self, session_date: date) -> tuple[time, time] | None | str:
        """Fetch broker calendar for session_date and sync RiskManager cutoff/flatten times."""
        if self._schedule_checked_date == session_date and session_date in self._schedule_cache:
            return self._schedule_cache[session_date]
        sched = await self.executor.get_session_calendar(session_date)
        if sched == "unavailable":
            self._schedule_unverified_date = session_date
            conservative_close = min(self.config.session.market_close, time(13, 0))
            self.risk_manager.set_session_schedule(
                session_date,
                market_open=self.config.session.market_open,
                market_close=conservative_close,
            )
            logger.warning(
                "Exchange calendar unavailable for %s; blocking new entries and applying conservative %s ET close schedule.",
                session_date.isoformat(),
                conservative_close.strftime("%H:%M"),
            )
            return "unavailable"
        self._schedule_unverified_date = None
        self._schedule_checked_date = session_date
        self._schedule_cache[session_date] = sched
        if isinstance(sched, tuple):
            self.risk_manager.set_session_schedule(
                session_date,
                market_open=sched[0],
                market_close=sched[1],
            )
        else:
            self.risk_manager.set_session_schedule(session_date)
        return sched

    def _sync_session_state(self, session_date: date) -> None:
        """Pure in-memory session date sync without network I/O."""
        if self.risk_manager.session_date is None or session_date > self.risk_manager.session_date:
            try:
                self.risk_manager.reset_session(session_date)
            except Exception as exc:
                self.risk_manager.mark_persistence_degraded(
                    f"Failed to persist session reset for {session_date.isoformat()}: {exc}"
                )
            self.strategy.on_session_reset(session_date)
            self._flatten_abort_event.clear()

    async def _ensure_contract_cache(self, bar: BarData) -> None:
        """Warm/refresh the daily option contract cache outside _bar_lock so flatten is never blocked."""
        if self.dry_run or self.executor.cache_covers_spot(bar.session_date, bar.close):
            return
        if self.risk_manager.should_flatten(bar.timestamp) or self.risk_manager.flattened_today:
            return
        async with self._cache_lock:
            if self.executor.cache_covers_spot(bar.session_date, bar.close):
                return
            if self.risk_manager.should_flatten(bar.timestamp) or self.risk_manager.flattened_today:
                return
            try:
                await self.executor.refresh_contract_cache(bar.session_date, bar.close)
                self._last_cached_date = bar.session_date
            except Exception as exc:
                logger.warning("Contract cache refresh failed for %s: %s", bar.session_date, exc)

    async def _fetch_raw_session_bars(
        self,
        start_dt: datetime,
        end_dt: datetime,
    ) -> Any:
        """Fetch raw historical 1m bars in [start_dt, end_dt] from Alpaca."""
        assert self.stock_data_client is not None
        req = StockBarsRequest(
            symbol_or_symbols=self.config.broker.symbol,
            timeframe=TimeFrame.Minute,
            start=start_dt,
            end=end_dt,
            feed=self.config.broker.data_feed.to_alpaca_feed(),
        )
        if self.executor is not None:
            resp = await self.executor._call_with_retry(
                "get_stock_bars",
                self.stock_data_client.get_stock_bars,
                req,
            )
        else:
            resp = await asyncio.to_thread(self.stock_data_client.get_stock_bars, req)
        data_map = getattr(resp, "data", None)
        if isinstance(data_map, dict):
            return data_map.get(self.config.broker.symbol)
        if isinstance(resp, dict):
            return resp.get(self.config.broker.symbol)
        return None

    def _normalize_session_bars(self, session_date: date, raw_bars: Any) -> list[BarData]:
        """Normalize, filter to session, and chronologically sort raw 1m bars."""
        if not raw_bars:
            return []
        normalized: list[BarData] = []
        for item in raw_bars:
            bar = self.data_stream._to_bar_data(item)
            if bar.session_date == session_date and self.indicators.is_in_session(bar.timestamp):
                normalized.append(bar)
        normalized.sort(key=lambda b: b.timestamp)
        return normalized

    async def backfill_bar_gap(self, after_minute: datetime, before_minute: datetime) -> bool:
        """Backfill missing bars strictly between after_minute and before_minute without generating orders."""
        start_min = to_et(after_minute).replace(second=0, microsecond=0) + timedelta(minutes=1)
        stop_min = to_et(before_minute).replace(second=0, microsecond=0)
        if stop_min <= start_min:
            return True
        if self.stock_data_client is None:
            logger.warning(
                "Cannot backfill gap [%s .. %s): no StockHistoricalDataClient configured.",
                start_min.isoformat(),
                stop_min.isoformat(),
            )
            return False
        start_dt = start_min
        end_dt = stop_min - timedelta(microseconds=1)
        session_date = start_min.date()
        expected_minutes: set[datetime] = set()
        cursor = start_min
        while cursor < stop_min:
            if cursor.date() == session_date and self.indicators.is_in_session(cursor):
                expected_minutes.add(cursor)
            cursor += timedelta(minutes=1)
        try:
            raw_bars = await self._fetch_raw_session_bars(start_dt, end_dt)
        except Exception as exc:
            logger.warning(
                "Failed to backfill gap bars [%s .. %s]: %s",
                start_dt.isoformat(),
                end_dt.isoformat(),
                exc,
            )
            return False

        bars = self._normalize_session_bars(session_date, raw_bars)
        self._sync_session_state(session_date)
        for bar in bars:
            self.data_stream.seed_bar(bar)
            snap = self.indicators.update(bar)
            if snap is not None:
                self.strategy.seed_snapshot(snap)
        covered = {b.minute_key for b in bars} | set(getattr(self.data_stream, "_seen_minutes", set()))
        missing = expected_minutes - covered
        if missing:
            logger.warning(
                "Gap backfill [%s .. %s) incomplete: missing %d/%d expected session bars.",
                start_min.isoformat(),
                stop_min.isoformat(),
                len(missing),
                len(expected_minutes),
            )
            return False
        return True

    async def seed_session_indicators(self, now_et: datetime | None = None) -> int:
        """Backfill completed regular-session 1m bars from 09:30 ET on mid-session startup."""
        ts_et = to_et(now_et or self._clock())
        t = ts_et.timetz().replace(tzinfo=None)
        if (
            not (self.config.session.market_open < t < self.config.session.market_close)
            or self.indicators.session_date == ts_et.date()
        ):
            return 0
        if self.stock_data_client is None:
            logger.debug("Skipping session backfill: no StockHistoricalDataClient configured.")
            return 0

        session_open_dt = datetime.combine(ts_et.date(), self.config.session.market_open, tzinfo=ET_TZ)
        # End strictly before the currently forming minute so WebSocket bar delivery isn't deduped away.
        end_dt = ts_et.replace(second=0, microsecond=0) - timedelta(microseconds=1)
        if end_dt < session_open_dt:
            return 0

        self._last_seed_failed = False
        try:
            raw_bars = await self._fetch_raw_session_bars(session_open_dt, end_dt)
        except Exception as exc:
            self._last_seed_failed = True
            logger.warning("Failed to seed session bars from %s ET: %s", session_open_dt, exc)
            return 0

        normalized = self._normalize_session_bars(ts_et.date(), raw_bars)

        if not normalized:
            return 0

        seeded = 0
        self._sync_session_state(ts_et.date())
        for bar in normalized:
            self.data_stream.seed_bar(bar)
            snap = self.indicators.update(bar)
            if snap is not None:
                self.strategy.seed_snapshot(snap)
                seeded += 1

        logger.info("Seeded %d regular-session bars for %s into indicators.", seeded, ts_et.date())
        return seeded

    async def load_tod_volume_profile(
        self,
        session_date: date,
        *,
        lookback_days: int = 30,
        cache_dir: str | Path | None = None,
    ) -> int:
        """Load 20-day time-of-day median volume profile for ``session_date``."""
        self._tod_profile_session_date = session_date
        if self.stock_data_client is None:
            self.indicators.set_tod_volume_profile(None)
            return 0
        start_date = session_date - timedelta(days=lookback_days)
        end_date = session_date - timedelta(days=1)
        if end_date < start_date:
            self.indicators.set_tod_volume_profile(None)
            return 0
        try:
            start_dt = datetime.combine(start_date, time(0, 0), tzinfo=ET_TZ)
            end_dt = datetime.combine(end_date, time(23, 59, 59), tzinfo=ET_TZ)
            raw_bars = await self._fetch_raw_session_bars(start_dt, end_dt)
            if not raw_bars:
                self.indicators.set_tod_volume_profile(None)
                return 0
            bars = [self.data_stream._to_bar_data(item) for item in raw_bars]
            rth_bars = [
                b
                for b in bars
                if b.session_date < session_date and self.indicators.is_in_session(b.timestamp)
            ]
            profile = build_tod_volume_profile(rth_bars, min_days=3, max_days=20)
            self.indicators.set_tod_volume_profile(profile or None)
            logger.info("Loaded TOD volume profile (%d minute buckets) for %s.", len(profile), session_date)
            return len(profile)
        except Exception as exc:
            self.indicators.set_tod_volume_profile(None)
            logger.warning("Failed to load TOD volume profile for %s (%s); using rolling RVOL fallback.", session_date, exc)
            return 0
