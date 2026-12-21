"""Async event loop orchestrator, structured logging, and CLI entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Callable
from datetime import date, datetime, time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from alpaca.data.historical.stock import StockHistoricalDataClient

# Support running both as `python -m trading_1m.main` and `python main.py` inside trading_1m/.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from trading_1m.alerts import AlertManager
    from trading_1m.bot_orders import TradeExecutionMixin
    from trading_1m.bot_runtime import BotRuntimeMixin, write_health_heartbeat
    from trading_1m.bot_seeding import SessionSeedingMixin
    from trading_1m.config import BotConfig, LoggingConfig, load_config
    from trading_1m.data_stream import MarketDataStream
    from trading_1m.indicators import SessionIndicatorEngine
    from trading_1m.journal import TradeJournal
    from trading_1m.models import ET_TZ, BarData, OptionSideType, SignalType, to_et
    from trading_1m.options_executor import OptionsExecutor, _configure_sdk_client
    from trading_1m.reconciler import ReconcilerMixin
    from trading_1m.risk_manager import RiskManager, build_state_context
    from trading_1m.strategy import BaseStrategy, VwapReclaimRejectionStrategy
else:
    from .alerts import AlertManager
    from .bot_orders import TradeExecutionMixin
    from .bot_runtime import BotRuntimeMixin, write_health_heartbeat
    from .bot_seeding import SessionSeedingMixin
    from .config import BotConfig, LoggingConfig, load_config
    from .data_stream import MarketDataStream
    from .indicators import SessionIndicatorEngine
    from .journal import TradeJournal
    from .models import ET_TZ, BarData, OptionSideType, SignalType, to_et
    from .options_executor import OptionsExecutor, _configure_sdk_client
    from .reconciler import ReconcilerMixin
    from .risk_manager import RiskManager, build_state_context
    from .strategy import BaseStrategy, VwapReclaimRejectionStrategy

logger = logging.getLogger("trading_1m")


def setup_logging(cfg: LoggingConfig) -> logging.Logger:
    """Configure structured console + rotating file logging."""
    pkg_logger = logging.getLogger("trading_1m")
    pkg_logger.setLevel(getattr(logging, cfg.level, logging.INFO))
    pkg_logger.handlers.clear()
    pkg_logger.propagate = False

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt)
    pkg_logger.addHandler(console_handler)

    log_path = Path(cfg.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=cfg.max_bytes,
        backupCount=cfg.backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    pkg_logger.addHandler(file_handler)
    return pkg_logger


class TradingBot(
    SessionSeedingMixin,
    ReconcilerMixin,
    TradeExecutionMixin,
    BotRuntimeMixin,
):
    """Coordinates 1m SPY streaming, indicators, strategy, risk, and options execution."""

    def __init__(
        self,
        config: BotConfig,
        *,
        dry_run: bool = False,
        indicators: SessionIndicatorEngine | None = None,
        strategy: BaseStrategy | None = None,
        risk_manager: RiskManager | None = None,
        executor: OptionsExecutor | None = None,
        data_stream: MarketDataStream | None = None,
        stock_data_client: StockHistoricalDataClient | None = None,
        clock: Callable[[], datetime] | None = None,
        journal: TradeJournal | None = None,
        alerts: AlertManager | None = None,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self._clock = clock or (lambda: datetime.now(ET_TZ))

        self.indicators = indicators or SessionIndicatorEngine(
            indicator_config=config.indicators,
            session_config=config.session,
        )
        self.strategy = strategy or VwapReclaimRejectionStrategy(config.strategy)
        if risk_manager is not None:
            self.risk_manager = risk_manager
        elif dry_run:
            # Keep dry-run state strictly isolated from live/paper persistent state files.
            self.risk_manager = RiskManager(
                risk_config=config.risk.model_copy(update={"state_file": None}),
                session_config=config.session,
            )
        else:
            self.risk_manager = RiskManager(
                risk_config=config.risk,
                session_config=config.session,
                state_context=build_state_context(config.broker),
                legacy_state_context=(
                    f"{build_state_context(config.broker)}:{config.broker.client_order_id_prefix}"
                    if config.broker.client_order_id_prefix != "t1m-"
                    else None
                ),
            )
        self._custom_executor = executor is not None
        has_creds = bool(
            config.broker.api_key_id.get_secret_value().strip()
            and config.broker.api_secret_key.get_secret_value().strip()
        )
        if executor is not None:
            self.executor: Any = executor
        elif dry_run and not has_creds:
            self.executor = None
        else:
            self.executor = OptionsExecutor(
                config,
                risk_manager=self.risk_manager,
            )
        self.data_stream = data_stream or MarketDataStream(
            config,
            on_bar=self.handle_bar,
            on_fatal_disconnect=self.risk_manager.trigger_kill_switch,
            clock=self._clock,
            session_schedule_provider=self._ensure_session_schedule,
            gap_recovery_handler=self.backfill_bar_gap,
        )

        if stock_data_client is not None:
            self.stock_data_client: StockHistoricalDataClient | None = stock_data_client
        else:
            api_key = config.broker.api_key_id.get_secret_value()
            secret_key = config.broker.api_secret_key.get_secret_value()
            if api_key and secret_key:
                client = StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)
                http_session = getattr(self.executor, "_http_session", None)
                if http_session is not None:
                    _configure_sdk_client(client, http_session)
                self.stock_data_client = client
            else:
                self.stock_data_client = None

        self._bar_lock = asyncio.Lock()
        self._cache_lock = asyncio.Lock()
        self._ratchet_persist_lock = asyncio.Lock()
        self._last_cached_date: date | None = None
        self._flatten_abort_event = asyncio.Event()
        self._schedule_checked_date: date | None = None
        self._schedule_unverified_date: date | None = None
        self._schedule_cache: dict[date, tuple[time, time] | None] = {}
        self._tod_profile_session_date: date | None = None
        self._last_seed_failed: bool = False
        self._startup_ready: bool = True
        self.journal = journal if journal is not None else TradeJournal(
            None if dry_run else config.journal_db_path
        )
        self.alerts = alerts if alerts is not None else AlertManager(config.alert)
        self._entry_telemetry: dict[str, dict[str, Any]] = {}
        self._last_entry_context: dict[str, Any] = {}
        self._kill_switch_alerted: bool = False
        self._persistence_alerted: bool = False
        self._daily_summary_sent_date: date | None = None

    async def handle_bar(self, bar: BarData) -> None:
        """Process one incoming 1m bar: flatten guard, indicators, risk exits, cache, entries."""
        if not self.dry_run and bar.session_date != self._schedule_checked_date:
            await self._ensure_session_schedule(bar.session_date)
        if (
            not self.dry_run
            and self.stock_data_client is not None
            and bar.session_date != self._tod_profile_session_date
            and not self.risk_manager.should_flatten(bar.timestamp)
        ):
            await self.load_tod_volume_profile(bar.session_date)

        mark_symbols: list[str] = []
        requested_positions: dict[str, Any] = {}
        snapshot = None
        async with self._bar_lock:
            self._sync_session_state(bar.session_date)
            now_et = to_et(self._clock())

            # Enforce mandatory flatten BEFORE any optional contract discovery.
            flatten_ts = now_et if self.risk_manager.should_flatten(now_et) else bar.timestamp
            if self.risk_manager.should_flatten(flatten_ts):
                await self._enforce_flatten(flatten_ts)
                self.indicators.update(bar)
                return

            snapshot = self.indicators.update(bar)
            if snapshot is None or self.risk_manager.flattened_today:
                return

            has_open = bool(self.risk_manager.open_positions)
            if not has_open and self.risk_manager.kill_switch_active:
                return
            if has_open and (not self.dry_run or self._can_query_dry_run_market_data()):
                requested_positions = dict(self.risk_manager.open_positions)
                mark_symbols = list(requested_positions.keys())

        # Refresh option marks outside _bar_lock so watchdog flatten is never blocked.
        fresh_marks: dict[str, float] = {}
        if (
            mark_symbols
            and not self._flatten_abort_event.is_set()
            and not self.risk_manager.should_flatten(to_et(self._clock()))
        ):
            fresh_marks = await self._fetch_position_marks(mark_symbols)

        need_cache_warm = False
        ratchet_snapshots: list[tuple[str, dict[str, Any] | None, dict[str, Any], dict[str, Any]]] = []
        async with self._bar_lock:
            now_et = to_et(self._clock())
            flatten_ts = now_et if self.risk_manager.should_flatten(now_et) else bar.timestamp
            if self.risk_manager.should_flatten(flatten_ts) or self._flatten_abort_event.is_set():
                if self.risk_manager.should_flatten(flatten_ts):
                    await self._enforce_flatten(flatten_ts)
                return
            if self.risk_manager.flattened_today:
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

            # Evaluate daily-loss and strategy exits BEFORE any optional contract discovery.
            if self.risk_manager.open_positions and self.risk_manager.check_daily_loss_breached():
                for pos in list(self.risk_manager.open_positions.values()):
                    await self._handle_exit(
                        pos,
                        bar.timestamp,
                        "Max daily loss limit breached (including unrealized PnL)",
                        is_stop_out=True,
                    )
                return

            for pos in list(self.risk_manager.open_positions.values()):
                sig = self.strategy.evaluate(snapshot, pos, now_et=now_et)
                if hasattr(self.risk_manager, "sync_position_ratchet"):
                    try:
                        pending_snap = self.risk_manager.sync_position_ratchet(pos, persist=False)
                    except TypeError:
                        pending_snap = self.risk_manager.sync_position_ratchet(pos)
                    if pending_snap is not None:
                        ratchet_snapshots.append(pending_snap)
                logger.debug(
                    "BAR %s pos=%s close=%.2f vwap=%.2f signal=%s (%s)",
                    bar.timestamp.strftime("%H:%M"),
                    pos.symbol,
                    bar.close,
                    snapshot.vwap,
                    sig.signal_type.value,
                    sig.reason,
                )
                if sig.signal_type == SignalType.EXIT:
                    is_stop_out = sig.metadata.get("exit_type") == "stop_loss"
                    await self._handle_exit(pos, bar.timestamp, sig.reason, is_stop_out)

            if (
                not self.dry_run
                and self._startup_ready
                and self._schedule_unverified_date != bar.session_date
                and not self.risk_manager.kill_switch_active
                and not self.risk_manager.flattened_today
                and not self.risk_manager.has_unknown_pnl
                and not getattr(self.data_stream, "history_degraded", False)
                and len(self.risk_manager.open_positions) < self.config.risk.max_concurrent_positions
                and not self.executor.cache_covers_spot(bar.session_date, bar.close)
            ):
                need_cache_warm = True

        # Persist ratchet changes and warm cache outside _bar_lock so flatten is never blocked.
        if ratchet_snapshots:
            await self._persist_ratchet_snapshots(ratchet_snapshots)
        if need_cache_warm:
            await self._ensure_contract_cache(bar)

        async with self._bar_lock:
            now_et = to_et(self._clock())
            flatten_ts = now_et if self.risk_manager.should_flatten(now_et) else bar.timestamp
            if self.risk_manager.should_flatten(flatten_ts):
                await self._enforce_flatten(flatten_ts)
                return
            if not self._startup_ready:
                self.strategy.seed_snapshot(snapshot)
                return
            if (
                (self.dry_run or self._schedule_unverified_date != bar.session_date)
                and not self.risk_manager.kill_switch_active
                and not self.risk_manager.flattened_today
                and not self.risk_manager.has_unknown_pnl
                and not getattr(self.data_stream, "history_degraded", False)
                and len(self.risk_manager.open_positions) < self.config.risk.max_concurrent_positions
            ):
                sig = self.strategy.evaluate(snapshot, None, now_et=now_et)
                vwap_dist_sigma = (
                    (bar.close - snapshot.vwap) / snapshot.vwap_std
                    if snapshot.vwap_std > 0.0
                    else 0.0
                )
                eff_rvol = sig.metadata.get("rvol", snapshot.rvol)
                if sig.signal_type in (SignalType.BUY_CALL, SignalType.BUY_PUT):
                    self.journal.record_signal(
                        ts_et=bar.timestamp,
                        symbol=bar.symbol,
                        signal_type=sig.signal_type.value,
                        reason=sig.reason,
                        rvol=eff_rvol,
                        vwap=snapshot.vwap,
                        vwap_dist_sigma=vwap_dist_sigma,
                        bar_close=bar.close,
                        metadata=dict(sig.metadata),
                    )
                    self._last_entry_context = {
                        "rvol": eff_rvol,
                        "vwap_dist_sigma": vwap_dist_sigma,
                    }
                logger.debug(
                    "BAR %s close=%.2f vwap=%.2f rvol=%s signal=%s (%s)",
                    bar.timestamp.strftime("%H:%M"),
                    bar.close,
                    snapshot.vwap,
                    f"{snapshot.rvol:.2f}" if snapshot.rvol is not None else "None",
                    sig.signal_type.value,
                    sig.reason,
                )
                if sig.signal_type == SignalType.BUY_CALL:
                    await self._handle_entry(OptionSideType.CALL, bar, sig.reason)
                elif sig.signal_type == SignalType.BUY_PUT:
                    await self._handle_entry(OptionSideType.PUT, bar, sig.reason)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Asynchronous SPY 1-minute VWAP/RVOL Options Trading Bot (alpaca-py)",
    )
    parser.add_argument(
        "--env-file",
        type=str,
        default=None,
        help="Optional path to .env file (defaults to trading_1m/.env if present).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Stream live bars and evaluate signals without submitting real option orders.",
    )
    return parser


async def async_main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    env_path = args.env_file
    if env_path is None:
        default_env = Path(__file__).resolve().parent / ".env"
        if default_env.exists():
            env_path = str(default_env)

    config = load_config(env_path, require_credentials=True)
    setup_logging(config.logging)

    bot = TradingBot(config, dry_run=args.dry_run)
    shutdown_event = asyncio.Event()
    try:
        await bot.run(shutdown_event)
    except KeyboardInterrupt:
        shutdown_event.set()
    except Exception as exc:
        logger.critical("SPY 1m bot exited with fatal error: %s", exc)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(async_main(argv))
    except KeyboardInterrupt:
        return 0


__all__ = [
    "TradingBot",
    "_build_arg_parser",
    "async_main",
    "main",
    "setup_logging",
    "write_health_heartbeat",
]

if __name__ == "__main__":
    raise SystemExit(main())
