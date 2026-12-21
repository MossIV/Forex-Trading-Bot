"""Watchdog loop, sub-minute position monitor loop, heartbeat telemetry, and async run lifecycle."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import signal
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from .alerts import format_daily_summary
from .config import DataFeedChoice
from .models import ET_TZ, BarData, SignalType, to_et

logger = logging.getLogger("trading_1m")


def write_health_heartbeat(path: str | Path | None, payload: dict[str, Any]) -> bool:
    """Atomically write watchdog health snapshot JSON without ever raising."""
    if not path:
        return False
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, target)
        return True
    except Exception as exc:
        logger.debug("Failed to write health heartbeat %s: %s", path, exc)
        return False


class BotRuntimeMixin:
    """Manages watchdog ticks, sub-minute risk monitoring, telemetry heartbeats, and bot lifecycle."""

    async def _enforce_flatten(self, ts_et: datetime) -> bool:
        try:
            params = inspect.signature(self.risk_manager.enforce_flatten_if_due).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs: dict[str, Any] = {"dry_run": self.dry_run}
        if (
            "on_exit_fill" in params
            or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        ) and hasattr(self, "_on_flatten_exit_fill"):
            kwargs["on_exit_fill"] = self._on_flatten_exit_fill
        return await self.risk_manager.enforce_flatten_if_due(
            ts_et,
            self.executor,
            **kwargs,
        )

    async def _persist_ratchet_snapshots(
        self,
        pending: list[tuple[str, dict[str, Any] | None, dict[str, Any], dict[str, Any]]],
    ) -> None:
        """Persist position ratchet snapshots off the event loop and outside _bar_lock."""
        if not pending or not hasattr(self.risk_manager, "write_state_payload"):
            return
        persist_lock = getattr(self, "_ratchet_persist_lock", None)
        _, _, _, latest_payload = pending[-1]
        try:
            if persist_lock is not None:
                async with persist_lock:
                    await asyncio.to_thread(self.risk_manager.write_state_payload, latest_payload)
            else:
                await asyncio.to_thread(self.risk_manager.write_state_payload, latest_payload)
        except Exception as exc:
            logger.error("Off-loop ratchet state persistence failed (will retry): %s", exc)
            if hasattr(self.risk_manager, "rollback_ratchet_cache"):
                for sym_u, prev_rec, failed_rec, _ in reversed(pending):
                    self.risk_manager.rollback_ratchet_cache(sym_u, prev_rec, failed_rec)

    def _emit_watchdog_telemetry(self, ts_et: datetime) -> None:
        last_bar = self.indicators.last_minute
        write_health_heartbeat(
            self.config.health_file_path,
            {
                "pid": os.getpid(),
                "ts_et": ts_et.isoformat(),
                "last_bar_et": last_bar.isoformat() if last_bar is not None else None,
                "open_positions_count": len(self.risk_manager.open_positions),
                "daily_pnl_usd": round(self.risk_manager.daily_pnl_usd, 2),
                "kill_switch_active": self.risk_manager.kill_switch_active,
                "history_degraded": bool(getattr(self.data_stream, "history_degraded", False)),
                "persistence_degraded": bool(getattr(self.risk_manager, "persistence_degraded", False)),
            },
        )
        if self.risk_manager.kill_switch_active and not self._kill_switch_alerted:
            if self.alerts.emit(
                "kill_switch",
                "CRITICAL",
                f"Kill switch activated: {self.risk_manager.kill_switch_reason}",
                now_et=ts_et,
            ):
                self._kill_switch_alerted = True
        if getattr(self.risk_manager, "persistence_degraded", False) and not self._persistence_alerted:
            if self.alerts.emit(
                "persistence_degraded",
                "ERROR",
                "Risk state persistence degraded; inspect disk state.",
                now_et=ts_et,
            ):
                self._persistence_alerted = True
        if ts_et.timetz().replace(tzinfo=None) >= time(15, 35) and self._daily_summary_sent_date != ts_et.date():
            if self.alerts.emit(
                "daily_summary",
                "INFO",
                format_daily_summary(
                    ts_et.date(),
                    realized_pnl_usd=self.risk_manager.realized_pnl_usd,
                    open_positions_count=len(self.risk_manager.open_positions),
                    kill_switch_active=self.risk_manager.kill_switch_active,
                ),
                now_et=ts_et,
            ):
                self._daily_summary_sent_date = ts_et.date()

    async def watchdog_tick(self, now_et: datetime | None = None) -> None:
        """Single watchdog check giving mandatory flatten strict priority over reconciliation."""
        pre_ts = to_et(now_et or self._clock())
        if not self.dry_run and pre_ts.date() != self._schedule_checked_date:
            await self._ensure_session_schedule(pre_ts.date())
            pre_ts = to_et(now_et or self._clock())
        if self.risk_manager.should_flatten(pre_ts):
            self._flatten_abort_event.set()

        async with self._bar_lock:
            ts_et = to_et(now_et or self._clock())
            self._sync_session_state(ts_et.date())
            if self.risk_manager.should_flatten(ts_et):
                self._flatten_abort_event.set()
                completed = await self._enforce_flatten(ts_et)
                if completed:
                    self._emit_watchdog_telemetry(ts_et)
                    return
                if not self.dry_run and (
                    self.risk_manager.has_unresolved_orders
                    or getattr(self.risk_manager, "has_active_order_identities", False)
                ):
                    await self.reconcile_broker_positions(now_et=to_et(now_et or self._clock()))
                self._emit_watchdog_telemetry(to_et(now_et or self._clock()))
                return
            self._flatten_abort_event.clear()
            if not self.dry_run and (
                self.risk_manager.has_unresolved_orders
                or getattr(self.risk_manager, "has_active_order_identities", False)
            ):
                await self.reconcile_broker_positions(now_et=ts_et)
            self._emit_watchdog_telemetry(ts_et)

    async def position_monitor_tick(self, now_et: datetime | None = None) -> None:
        """Poll option marks outside _bar_lock and enforce sub-minute risk exits."""
        pre_ts = to_et(now_et or self._clock())
        if (
            self._flatten_abort_event.is_set()
            or self.risk_manager.should_flatten(pre_ts)
            or self.risk_manager.flattened_today
        ):
            return

        requested_positions = dict(self.risk_manager.open_positions)
        open_symbols = list(requested_positions.keys())
        if not open_symbols:
            return

        fresh_marks = await self._fetch_position_marks(open_symbols)

        ratchet_snapshots: list[tuple[str, dict[str, Any] | None, dict[str, Any], dict[str, Any]]] = []
        async with self._bar_lock:
            ts_et = to_et(now_et or self._clock())
            if self.risk_manager.should_flatten(ts_et) or self._flatten_abort_event.is_set():
                if self.risk_manager.should_flatten(ts_et):
                    self._flatten_abort_event.set()
                    await self._enforce_flatten(ts_et)
                return
            if self.risk_manager.flattened_today or not self.risk_manager.open_positions:
                return

            for sym, mark_val in fresh_marks.items():
                pos = self.risk_manager.open_positions.get(sym)
                if pos is not None and pos is requested_positions.get(sym):
                    if isinstance(mark_val, tuple):
                        mid_px, quote_ts = mark_val
                    else:
                        mid_px, quote_ts = mark_val, None
                    if pos.update_mark(mid_px, quote_timestamp=quote_ts):
                        self._update_position_telemetry(pos)

            if self.risk_manager.check_daily_loss_breached():
                for pos in list(self.risk_manager.open_positions.values()):
                    await self._handle_exit(
                        pos,
                        ts_et,
                        "Max daily loss limit breached (including unrealized PnL)",
                        is_stop_out=True,
                    )
                return

            for pos in list(self.risk_manager.open_positions.values()):
                sig = self.strategy.evaluate_position_risk(pos, ts_et)
                if hasattr(self.risk_manager, "sync_position_ratchet"):
                    try:
                        pending_snap = self.risk_manager.sync_position_ratchet(pos, persist=False)
                    except TypeError:
                        pending_snap = self.risk_manager.sync_position_ratchet(pos)
                    if pending_snap is not None:
                        ratchet_snapshots.append(pending_snap)
                if sig is not None and sig.signal_type == SignalType.EXIT:
                    is_stop_out = sig.metadata.get("exit_type") == "stop_loss"
                    await self._handle_exit(pos, ts_et, sig.reason, is_stop_out)

        if ratchet_snapshots:
            await self._persist_ratchet_snapshots(ratchet_snapshots)

    async def _position_monitor_loop(self, shutdown_event: asyncio.Event) -> None:
        interval = self.config.position_monitor_interval_seconds
        while not shutdown_event.is_set():
            try:
                await self.position_monitor_tick()
            except Exception as exc:
                logger.exception("Position monitor tick failed: %s", exc)
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _watchdog_loop(self, shutdown_event: asyncio.Event) -> None:
        interval = self.config.watchdog_interval_seconds
        while not shutdown_event.is_set():
            try:
                await self.watchdog_tick()
            except Exception as exc:
                logger.exception("Watchdog tick failed: %s", exc)
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def run(self, shutdown_event: asyncio.Event | None = None) -> None:
        """Seed session indicators, reconcile broker state, run stream & watchdog, and reconcile on exit."""
        event = shutdown_event or asyncio.Event()
        loop = asyncio.get_running_loop()

        registered_loop_signals: list[signal.Signals] = []
        previous_sync_handlers: dict[signal.Signals, Any] = {}
        stream_task: asyncio.Task[None] | None = None
        watchdog_task: asyncio.Task[None] | None = None
        monitor_task: asyncio.Task[None] | None = None
        stream_exc: BaseException | None = None
        trading_started = False

        try:
            for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
                if sig is None:
                    continue
                try:
                    loop.add_signal_handler(sig, event.set)
                    registered_loop_signals.append(sig)
                except (NotImplementedError, RuntimeError):
                    try:
                        previous_sync_handlers[sig] = signal.getsignal(sig)
                        signal.signal(sig, lambda *_args: loop.call_soon_threadsafe(event.set))
                    except (ValueError, OSError, RuntimeError):
                        pass

            logger.info(
                "Starting SPY 1m bot | mode=%s | feed=%s | dry_run=%s | exclusive=%s | flatten=%s ET",
                "PAPER" if self.config.broker.paper else "LIVE",
                self.config.broker.data_feed.value,
                self.dry_run,
                self.config.broker.exclusive_target_control,
                self.config.session.flatten_time.strftime("%H:%M"),
            )
            if not self.config.broker.paper and self.config.broker.data_feed == DataFeedChoice.IEX:
                logger.warning(
                    "LIVE trading enabled (PAPER=false) with DATA_FEED=IEX; consider DATA_FEED=SIP for consolidated volume and accurate RVOL."
                )

            now_et = to_et(self._clock())
            self._sync_session_state(now_et.date())
            if not self.dry_run:
                await self._ensure_session_schedule(now_et.date())
            now_et = to_et(self._clock())

            self._startup_ready = False

            if self.risk_manager.should_flatten(now_et):
                if not self.dry_run:
                    await self.reconcile_broker_positions(
                        now_et=now_et,
                        trip_kill_switch_on_error=True,
                    )
                await self._enforce_flatten(now_et)
            elif not self.dry_run:
                await self.reconcile_broker_positions(
                    now_et=now_et,
                    trip_kill_switch_on_error=True,
                )

            watchdog_task = asyncio.create_task(self._watchdog_loop(event), name="risk-watchdog")
            monitor_task = asyncio.create_task(self._position_monitor_loop(event), name="position-monitor")
            self.alerts.start()

            if hasattr(self.data_stream, "start_buffering"):
                self.data_stream.start_buffering()

            stream_task = asyncio.create_task(self.data_stream.run(event), name="market-data-stream")
            seed_now = to_et(self._clock())
            if (
                not event.is_set()
                and not self.risk_manager.should_flatten(seed_now)
                and not self.risk_manager.flattened_today
            ):
                await self.seed_session_indicators(now_et=seed_now)

            if hasattr(self.data_stream, "flush_buffered_bars") and not event.is_set():
                async def _fill_startup_gap(buffered_bars: list[BarData]) -> None:
                    last_ts = self.indicators.last_minute
                    if buffered_bars:
                        first_buf = buffered_bars[0].minute_key
                        if last_ts is not None and (first_buf - last_ts) > timedelta(minutes=1):
                            ok = await self.backfill_bar_gap(last_ts, first_buf)
                            if not ok:
                                self.data_stream.mark_history_degraded(buffered_bars[0].session_date)
                        elif last_ts is None and self.stock_data_client is not None:
                            open_dt = datetime.combine(
                                buffered_bars[0].session_date,
                                self.config.session.market_open,
                                tzinfo=ET_TZ,
                            )
                            if (first_buf - open_dt) >= timedelta(minutes=1):
                                ok = await self.backfill_bar_gap(
                                    open_dt - timedelta(minutes=1),
                                    first_buf,
                                )
                                if not ok:
                                    self.data_stream.mark_history_degraded(buffered_bars[0].session_date)
                    else:
                        now_after = to_et(self._clock())
                        cur_min = now_after.replace(second=0, microsecond=0)
                        if last_ts is not None and (cur_min - last_ts) > timedelta(minutes=1):
                            ok = await self.backfill_bar_gap(last_ts, cur_min)
                            if not ok:
                                self.data_stream.mark_history_degraded(now_after.date())
                        elif last_ts is None and self._last_seed_failed and self.stock_data_client is not None:
                            open_dt = datetime.combine(
                                now_after.date(),
                                self.config.session.market_open,
                                tzinfo=ET_TZ,
                            )
                            if cur_min > open_dt:
                                ok = await self.backfill_bar_gap(
                                    open_dt - timedelta(minutes=1),
                                    cur_min,
                                )
                                if not ok:
                                    self.data_stream.mark_history_degraded(now_after.date())
                            else:
                                self.data_stream.mark_history_degraded(now_after.date())

                flush_kwargs: dict[str, Any] = {"on_before_flush": _fill_startup_gap}
                try:
                    flush_params = inspect.signature(self.data_stream.flush_buffered_bars).parameters
                except (TypeError, ValueError):
                    flush_params = {}
                if "shutdown_event" in flush_params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in flush_params.values()
                ):
                    flush_kwargs["shutdown_event"] = event
                await self.data_stream.flush_buffered_bars(**flush_kwargs)

            if not event.is_set():
                run_date = to_et(self._clock()).date()
                if (
                    not self.dry_run
                    and self.stock_data_client is not None
                    and self._tod_profile_session_date != run_date
                    and not self.risk_manager.should_flatten(to_et(self._clock()))
                    and not self.risk_manager.flattened_today
                ):
                    await self.load_tod_volume_profile(run_date)
                self._startup_ready = True
                trading_started = True

            _, pending = await asyncio.wait(
                {stream_task, watchdog_task, monitor_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            event.set()
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            if stream_task.done() and not stream_task.cancelled():
                stream_exc = stream_task.exception()
        except asyncio.CancelledError:
            event.set()
            for task in (stream_task, watchdog_task, monitor_task):
                if task is not None and not task.done():
                    task.cancel()
            tasks_to_await = [t for t in (stream_task, watchdog_task, monitor_task) if t is not None]
            if tasks_to_await:
                await asyncio.gather(*tasks_to_await, return_exceptions=True)
        except BaseException:
            event.set()
            for task in (stream_task, watchdog_task, monitor_task):
                if task is not None and not task.done():
                    task.cancel()
            tasks_to_await = [t for t in (stream_task, watchdog_task, monitor_task) if t is not None]
            if tasks_to_await:
                await asyncio.gather(*tasks_to_await, return_exceptions=True)
            raise
        finally:
            self._startup_ready = True
            for sig in registered_loop_signals:
                try:
                    loop.remove_signal_handler(sig)
                except Exception:
                    pass
            for sig, prev_handler in previous_sync_handlers.items():
                try:
                    signal.signal(sig, prev_handler)
                except Exception:
                    pass
            clean_shutdown = True
            if not self.dry_run and (trading_started or self.executor.has_broker_mutation):
                pending_mutations = await self.executor.drain_inflight_tasks()
                completed_unacked = self.executor.pop_completed_unacknowledged_mutations()
                if completed_unacked:
                    self._register_unresolved_mutations(completed_unacked)
                try:
                    confirmed, remaining, remaining_symbols, remaining_sides = (
                        await self.executor.cancel_and_confirm_all_open_orders_detailed()
                    )
                    if not confirmed:
                        clean_shutdown = False
                        for oid in remaining:
                            scoped_sym = remaining_symbols.get(oid)
                            if scoped_sym:
                                self.risk_manager.register_unresolved_order(
                                    oid,
                                    symbol=scoped_sym,
                                    side=remaining_sides.get(oid, "unknown"),
                                    qty=0,
                                    order_id=oid,
                                    unscoped=False,
                                )
                            else:
                                self.risk_manager.register_unresolved_order(
                                    oid,
                                    symbol=self.config.broker.symbol,
                                    side=remaining_sides.get(oid, "unknown"),
                                    qty=0,
                                    order_id=oid,
                                    unscoped=True,
                                )
                except Exception as exc:
                    clean_shutdown = False
                    logger.warning("Failed to confirm cancel of open orders during shutdown: %s", exc)
                reconcile_ok = await self.reconcile_broker_positions()
                if not reconcile_ok:
                    clean_shutdown = False
                if pending_mutations:
                    clean_shutdown = False
                    self._register_unresolved_mutations(pending_mutations)
                    logger.error(
                        "Shutdown cleanup incomplete: %d broker mutation(s) remained in flight and were persisted for startup reconciliation.",
                        len(pending_mutations),
                    )
                if self.risk_manager.has_unresolved_orders:
                    clean_shutdown = False
            if clean_shutdown:
                logger.info("SPY 1m bot shut down cleanly.")
            else:
                logger.error("SPY 1m bot shut down with incomplete broker cleanup; unresolved state retained.")
            await self.alerts.stop(drain_timeout=1.5)
            self.journal.close()

        if stream_exc is not None:
            raise stream_exc
        if getattr(self.data_stream, "_fatal_triggered", False):
            raise RuntimeError("MarketDataStream terminated after reaching max consecutive failures.")
