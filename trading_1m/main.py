"""Async event loop orchestrator, structured logging, and CLI entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import signal
import sys
from collections.abc import Callable
from datetime import date, datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.enums import OrderSide

# Support running both as `python -m trading_1m.main` and `python main.py` inside trading_1m/.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from trading_1m.config import BotConfig, LoggingConfig, load_config
    from trading_1m.data_stream import MarketDataStream
    from trading_1m.indicators import SessionIndicatorEngine
    from trading_1m.models import (
        ET_TZ,
        BarData,
        ManagedPosition,
        OptionSideType,
        SignalType,
        to_et,
    )
    from trading_1m.options_executor import OptionsExecutor, _configure_sdk_client, compute_limit_price
    from trading_1m.risk_manager import RiskManager, build_state_context
    from trading_1m.strategy import BaseStrategy, VwapReclaimRejectionStrategy
else:
    from .config import BotConfig, LoggingConfig, load_config
    from .data_stream import MarketDataStream
    from .indicators import SessionIndicatorEngine
    from .models import (
        ET_TZ,
        BarData,
        ManagedPosition,
        OptionSideType,
        SignalType,
        to_et,
    )
    from .options_executor import OptionsExecutor, _configure_sdk_client, compute_limit_price
    from .risk_manager import RiskManager, build_state_context
    from .strategy import BaseStrategy, VwapReclaimRejectionStrategy

logger = logging.getLogger("trading_1m")

_OCC_SIDE_RE = re.compile(r"^[A-Z]{1,6}\d{6}([CP])\d{8}$")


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


class TradingBot:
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
            )
        self.executor = executor or OptionsExecutor(
            config,
            risk_manager=self.risk_manager,
        )
        self.data_stream = data_stream or MarketDataStream(
            config,
            on_bar=self.handle_bar,
            on_fatal_disconnect=self.risk_manager.trigger_kill_switch,
            clock=self._clock,
        )

        if stock_data_client is not None:
            self.stock_data_client: StockHistoricalDataClient | None = stock_data_client
        else:
            api_key = config.broker.api_key_id.get_secret_value()
            secret_key = config.broker.api_secret_key.get_secret_value()
            if api_key and secret_key:
                client = StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)
                _configure_sdk_client(client, self.executor._http_session)
                self.stock_data_client = client
            else:
                self.stock_data_client = None

        self._bar_lock = asyncio.Lock()
        self._cache_lock = asyncio.Lock()
        self._last_cached_date: date | None = None
        self._flatten_abort_event = asyncio.Event()

    def _sync_session_state(self, session_date: date) -> None:
        """Pure in-memory session date sync without network I/O."""
        if self.risk_manager.session_date is None or session_date > self.risk_manager.session_date:
            self.risk_manager.reset_session(session_date)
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

        req = StockBarsRequest(
            symbol_or_symbols=self.config.broker.symbol,
            timeframe=TimeFrame.Minute,
            start=session_open_dt,
            end=end_dt,
            feed=self.config.broker.data_feed.to_alpaca_feed(),
        )
        try:
            resp = await self.executor._call_with_retry(
                "get_stock_bars",
                self.stock_data_client.get_stock_bars,
                req,
            )
        except Exception as exc:
            logger.warning("Failed to seed session bars from %s ET: %s", session_open_dt, exc)
            return 0

        raw_bars: Any = None
        data_map = getattr(resp, "data", None)
        if isinstance(data_map, dict):
            raw_bars = data_map.get(self.config.broker.symbol)
        elif isinstance(resp, dict):
            raw_bars = resp.get(self.config.broker.symbol)

        if not raw_bars:
            return 0

        normalized: list[BarData] = []
        for item in raw_bars:
            bar = self.data_stream._to_bar_data(item)
            if bar.session_date == ts_et.date() and self.indicators.is_in_session(bar.timestamp):
                normalized.append(bar)
        normalized.sort(key=lambda b: b.timestamp)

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

    def _infer_option_side(self, symbol: str) -> OptionSideType:
        match = _OCC_SIDE_RE.match(symbol.upper())
        if match and match.group(1) == "P":
            return OptionSideType.PUT
        return OptionSideType.CALL

    async def reconcile_broker_positions(
        self,
        *,
        now_et: datetime | None = None,
        trip_kill_switch_on_error: bool = False,
    ) -> bool:
        """Reconcile unresolved orders and synchronize open broker option positions into RiskManager."""
        if self.dry_run:
            return True
        ts_et = to_et(now_et or self._clock())

        try:
            reconciled_orders = await self.executor.reconcile_unresolved_orders(now_et=ts_et)
            coalesced_groups: list[dict[str, Any]] = []
            for key, res, info in reconciled_orders:
                if res is None or res.filled_qty <= 0:
                    self.risk_manager.clear_unresolved_order(key)
                    continue

                entry_bids: set[str] = set()
                if res.order_id:
                    entry_bids.add(str(res.order_id))
                entry_bids.update(str(cid) for cid in (res.order_chain or ()) if cid)
                if info.get("order_id"):
                    entry_bids.add(str(info["order_id"]))
                entry_bids.update(str(cid) for cid in (info.get("order_chain") or []) if cid)

                matched_group: dict[str, Any] | None = None
                if entry_bids:
                    for grp in coalesced_groups:
                        if grp["broker_ids"] & entry_bids:
                            matched_group = grp
                            break

                if matched_group is None:
                    coalesced_groups.append(
                        {
                            "keys": [key],
                            "res": res,
                            "info": dict(info),
                            "broker_ids": set(entry_bids),
                        }
                    )
                else:
                    matched_group["keys"].append(key)
                    matched_group["broker_ids"].update(entry_bids)
                    m_info = matched_group["info"]
                    if m_info.get("entry_price") is None and info.get("entry_price") is not None:
                        m_info["entry_price"] = info.get("entry_price")
                    if bool(info.get("is_stop_out", False)):
                        m_info["is_stop_out"] = True
                    if bool(info.get("is_exit", False)):
                        m_info["is_exit"] = True
                    if int(info.get("direction", 1)) == -1:
                        m_info["direction"] = -1
                    prev_res = matched_group["res"]
                    prev_ids = set(prev_res.order_chain or ()) | (
                        {str(prev_res.order_id)} if prev_res.order_id else set()
                    )
                    curr_ids = set(res.order_chain or ()) | (
                        {str(res.order_id)} if res.order_id else set()
                    )
                    if res.filled_qty > prev_res.filled_qty:
                        matched_group["res"] = res
                    elif (
                        res.filled_qty == prev_res.filled_qty
                        and prev_res.avg_fill_price is None
                        and res.avg_fill_price is not None
                        and (not prev_ids or curr_ids >= prev_ids)
                    ):
                        matched_group["res"] = res
                    elif (
                        res.filled_qty == prev_res.filled_qty
                        and (res.avg_fill_price is not None or prev_res.avg_fill_price is None)
                        and len(curr_ids) > len(prev_ids)
                        and curr_ids >= prev_ids
                    ):
                        matched_group["res"] = res

            for grp in coalesced_groups:
                keys: list[str] = grp["keys"]
                primary_key = keys[0]
                res = grp["res"]
                info = grp["info"]
                broker_ids = sorted(grp["broker_ids"])
                side_lower = res.side.lower()
                tracked = self.risk_manager.open_positions.get(res.symbol)
                is_short_cover = (side_lower == "buy") and (
                    bool(info.get("is_exit", False)) or int(info.get("direction", 1)) == -1
                )
                is_exit_fill = (side_lower == "sell") or is_short_cover

                if is_exit_fill:
                    if res.avg_fill_price is None:
                        logger.warning(
                            "Reconciled %s %s x%d missing avg_fill_price; retaining unresolved record.",
                            res.side.upper(),
                            res.symbol,
                            res.filled_qty,
                        )
                        continue
                    basis_entry = info.get("entry_price")
                    if basis_entry is None and tracked is not None:
                        basis_entry = tracked.entry_price
                    if basis_entry is not None:
                        direction = (
                            -1
                            if is_short_cover
                            else int(info.get("direction", tracked.direction if tracked else 1))
                        )
                        is_stop_out = bool(info.get("is_stop_out", False))
                        self.risk_manager.record_fill_pnl(
                            res.symbol,
                            filled_qty=res.filled_qty,
                            fill_price=res.avg_fill_price,
                            entry_price=float(basis_entry),
                            direction=direction,
                            exit_time=res.filled_at or ts_et,
                            is_stop_out=is_stop_out,
                            clear_order_key=primary_key,
                            broker_order_ids=broker_ids,
                        )
                    else:
                        logger.warning(
                            "Reconciled %s %s x%d has no persisted entry basis; clearing without PnL.",
                            res.side.upper(),
                            res.symbol,
                            res.filled_qty,
                        )
                        for k in keys:
                            self.risk_manager.clear_unresolved_order(k)
                elif side_lower == "buy":
                    if res.avg_fill_price is None:
                        logger.warning(
                            "Reconciled BUY %s x%d missing avg_fill_price; retaining unresolved record.",
                            res.symbol,
                            res.filled_qty,
                        )
                        continue
                    if await self.executor.is_target_option_position_async(
                        SimpleNamespace(symbol=res.symbol, asset_class="us_option")
                    ):
                        if (
                            tracked is not None
                            and tracked.direction == 1
                            and (tracked.entry_order_id == res.order_id or primary_key.startswith("pending-price-"))
                        ):
                            tracked.entry_price = res.avg_fill_price
                            tracked.current_price = res.avg_fill_price
                            tracked.entry_order_id = res.order_id
                            self.risk_manager.record_position_opened(
                                tracked,
                                clear_order_key=primary_key,
                                broker_order_ids=broker_ids,
                            )
                        else:
                            entry_time = (
                                res.filled_at
                                or self.risk_manager.get_persisted_entry_time(res.symbol)
                                or ts_et
                            )
                            self.risk_manager.record_or_merge_position(
                                ManagedPosition(
                                    symbol=res.symbol,
                                    underlying_symbol=self.config.broker.symbol,
                                    contract_type=self._infer_option_side(res.symbol),
                                    qty=res.filled_qty,
                                    entry_price=res.avg_fill_price,
                                    entry_time=entry_time,
                                    current_price=res.avg_fill_price,
                                    entry_order_id=res.order_id,
                                ),
                                clear_order_key=primary_key,
                                broker_order_ids=broker_ids,
                            )
                    else:
                        for k in keys:
                            self.risk_manager.clear_unresolved_order(k)

            positions = await self.executor._call_with_retry(
                "get_all_positions",
                self.executor.trading_client.get_all_positions,
            )
            broker_symbols: set[str] = set()
            for pos in positions or []:
                if not await self.executor.is_target_option_position_async(pos):
                    continue
                qty_raw = int(float(str(getattr(pos, "qty", 0))))
                if qty_raw == 0:
                    continue
                sym = str(pos.symbol)
                exclusive_control = self.config.broker.exclusive_target_control
                owned_qty = self.risk_manager.owned_position_qty(sym) if not exclusive_control else abs(qty_raw)
                if (
                    not exclusive_control
                    and sym not in self.risk_manager.open_positions
                    and not self.risk_manager.is_owned_position(sym)
                ):
                    logger.info(
                        "Skipping adoption of foreign option position %s (EXCLUSIVE_TARGET_CONTROL=false).",
                        sym,
                    )
                    continue
                broker_symbols.add(sym)
                direction = 1 if qty_raw > 0 else -1
                entry_px = float(str(getattr(pos, "avg_entry_price", 0.0) or 0.0))
                curr_px_raw = getattr(pos, "current_price", None)
                curr_px = float(str(curr_px_raw)) if curr_px_raw is not None else entry_px

                if self.risk_manager.flattened_today:
                    self.risk_manager.invalidate_flatten_for_live_exposure()

                if sym not in self.risk_manager.open_positions:
                    if not exclusive_control and owned_qty <= 0:
                        if self.risk_manager.has_unresolved_order_for_symbol(sym, side="buy"):
                            logger.warning(
                                "Deferring adoption of %s pending bot BUY order reconciliation.",
                                sym,
                            )
                        else:
                            logger.error(
                                "Refusing to adopt shared-account position %s with unattributed bot-owned quantity (broker qty=%d).",
                                sym,
                                qty_raw,
                            )
                        continue
                    if entry_px <= 0.0 and self.risk_manager.has_unresolved_order_for_symbol(sym, side="buy"):
                        logger.warning(
                            "Deferring adoption of %s pending broker fill pricing.",
                            sym,
                        )
                        continue
                    adopt_qty = min(abs(qty_raw), owned_qty) if not exclusive_control else abs(qty_raw)
                    restored_entry = self.risk_manager.get_persisted_entry_time(sym) or ts_et
                    self.risk_manager.record_position_opened(
                        ManagedPosition(
                            symbol=sym,
                            underlying_symbol=self.config.broker.symbol,
                            contract_type=self._infer_option_side(sym),
                            qty=adopt_qty,
                            entry_price=entry_px,
                            entry_time=restored_entry,
                            current_price=curr_px,
                            direction=direction,
                        ),
                        set_owned_qty=adopt_qty if not exclusive_control else None,
                    )
                    logger.warning(
                        "Reconciled existing broker option position %s x%d (dir=%+d) @ %.2f into RiskManager.",
                        sym,
                        adopt_qty,
                        direction,
                        entry_px,
                    )
                else:
                    tracked = self.risk_manager.open_positions[sym]
                    if exclusive_control:
                        tracked.qty = abs(qty_raw)
                        tracked.direction = direction
                        if entry_px > 0.0:
                            tracked.entry_price = entry_px
                    else:
                        cap_qty = owned_qty if owned_qty > 0 else tracked.qty
                        tracked.qty = min(abs(qty_raw), cap_qty)
                        if abs(qty_raw) <= owned_qty:
                            tracked.direction = direction
                            if entry_px > 0.0:
                                tracked.entry_price = entry_px
                    tracked.current_price = curr_px

            for local_sym in list(self.risk_manager.open_positions.keys()):
                if local_sym not in broker_symbols:
                    self.risk_manager.remove_externally_closed_position(local_sym)
                    logger.warning(
                        "Pruned local position %s absent from broker positions.",
                        local_sym,
                    )
            return True
        except Exception as exc:
            logger.error("Broker position reconciliation failed: %s", exc)
            if trip_kill_switch_on_error:
                self.risk_manager.trigger_kill_switch(
                    f"Startup broker position reconciliation failed: {exc}"
                )
            return False

    async def _refresh_position_mark(self, position: ManagedPosition) -> None:
        if self.dry_run:
            return
        try:
            quotes = await self.executor.get_latest_quotes([position.symbol])
            quote = quotes.get(position.symbol)
            if quote is not None and quote.is_valid:
                position.current_price = quote.mid_price
        except Exception as exc:
            logger.debug("Failed to refresh mark quote for %s: %s", position.symbol, exc)

    async def _handle_exit(
        self,
        position: ManagedPosition,
        exit_time: datetime,
        reason: str,
        is_stop_out: bool,
    ) -> None:
        if self.dry_run:
            realized = self.risk_manager.record_position_closed(
                position.symbol,
                exit_price=position.mark_price,
                exit_time=exit_time,
                is_stop_out=is_stop_out,
            )
            logger.info(
                "[DRY-RUN] EXIT %s x%d | reason=%s | est_pnl=$%.2f",
                position.symbol,
                position.qty,
                reason,
                realized,
            )
            return

        exit_side = OrderSide.SELL if position.direction > 0 else OrderSide.BUY
        if not self.dry_run and self.risk_manager.has_unresolved_order_for_symbol(
            position.symbol,
            side=exit_side.value,
            include_accounting_only=False,
        ):
            logger.warning(
                "Skipping duplicate %s exit for %s while an earlier exit order is unresolved.",
                exit_side.value,
                position.symbol,
            )
            return

        res = await self.executor.execute_limit_order(
            symbol=position.symbol,
            qty=position.qty,
            side=exit_side,
            urgent=is_stop_out,
            should_abort=lambda: self.risk_manager.should_flatten(to_et(self._clock())),
            abort_event=self._flatten_abort_event,
            is_stop_out=is_stop_out,
            position_entry_price=position.entry_price,
            position_direction=position.direction,
            is_exit=True,
        )
        if res.unresolved:
            logger.error(
                "EXIT order unresolved for %s (status=%s): %s. Awaiting broker reconciliation.",
                position.symbol,
                res.status,
                res.reason,
            )
            return

        if res.filled_qty > 0:
            if res.avg_fill_price is None:
                order_key = f"pending-price-{res.order_id or position.symbol}"
                self.risk_manager.register_unresolved_order(
                    order_key,
                    symbol=position.symbol,
                    side=exit_side.value,
                    qty=res.filled_qty,
                    order_id=res.order_id,
                    is_stop_out=is_stop_out,
                    entry_price=position.entry_price,
                    direction=position.direction,
                    order_chain=list(res.order_chain) or ([res.order_id] if res.order_id else None),
                    is_exit=True,
                    broker_final=True,
                )
                logger.warning(
                    "EXIT fill %s x%d missing avg_fill_price; holding pending for broker accounting.",
                    position.symbol,
                    res.filled_qty,
                )
                return

            fill_price = res.avg_fill_price
            actual_exit_time = res.filled_at or exit_time
            if res.filled_qty >= position.qty:
                realized = self.risk_manager.record_position_closed(
                    position.symbol,
                    exit_price=fill_price,
                    exit_time=actual_exit_time,
                    is_stop_out=is_stop_out,
                )
                logger.info(
                    "EXIT FILLED %s x%d @ %.2f | pnl=$%.2f | reason=%s",
                    position.symbol,
                    res.filled_qty,
                    fill_price,
                    realized,
                    reason,
                )
            else:
                realized = self.risk_manager.record_partial_exit(
                    position.symbol,
                    filled_qty=res.filled_qty,
                    exit_price=fill_price,
                    exit_time=actual_exit_time,
                    is_stop_out=is_stop_out,
                )
                logger.warning(
                    "PARTIAL EXIT %s filled %d/%d @ %.2f | pnl=$%.2f | remaining=%d",
                    position.symbol,
                    res.filled_qty,
                    res.requested_qty,
                    fill_price,
                    realized,
                    position.qty,
                )
        else:
            logger.error("EXIT order failed for %s (%s): %s", position.symbol, res.status, res.reason)

    async def _handle_entry(self, side_type: OptionSideType, bar: BarData, reason: str) -> None:
        # Check entry cutoff & risk gates against the live evaluation clock, not bar start time.
        pre_now = to_et(self._clock())
        pre_ok, _, pre_reason = self.risk_manager.check_entry_allowed(pre_now, 0.01)
        if not pre_ok:
            logger.info("Entry blocked by RiskManager (%s): %s", side_type.value, pre_reason)
            return

        if self.dry_run:
            est_price = 1.50
            allowed, qty, risk_reason = self.risk_manager.check_entry_allowed(
                to_et(self._clock()),
                est_price,
            )
            if not allowed:
                logger.info("[DRY-RUN] Entry blocked (%s): %s", side_type.value, risk_reason)
                return
            sim_symbol = f"{bar.symbol}{bar.session_date:%y%m%d}{'C' if side_type == OptionSideType.CALL else 'P'}{int(round(bar.close * 1000)):08d}"
            self.risk_manager.record_or_merge_position(
                ManagedPosition(
                    symbol=sim_symbol,
                    underlying_symbol=bar.symbol,
                    contract_type=side_type,
                    qty=qty,
                    entry_price=est_price,
                    entry_time=to_et(self._clock()),
                    current_price=est_price,
                    signal_timestamp=bar.timestamp,
                )
            )
            logger.info("[DRY-RUN] BUY_%s %s x%d @ %.2f | %s", side_type.value, sim_symbol, qty, est_price, reason)
            return

        selection = await self.executor.select_contract(side_type, bar.close, bar.session_date)
        if selection is None:
            logger.info("No liquid %s contract found at spot %.2f; skipping entry.", side_type.value, bar.close)
            return

        candidate, quote = selection
        limit_price = compute_limit_price(
            quote,
            OrderSide.BUY,
            self.config.options.slippage_offset,
            tick_size=self.config.options.option_tick_size,
        )
        post_now = to_et(self._clock())
        allowed, qty, risk_reason = self.risk_manager.check_entry_allowed(post_now, limit_price)
        if not allowed:
            logger.info("Entry blocked by RiskManager (%s): %s", candidate.symbol, risk_reason)
            return

        if not self.config.broker.exclusive_target_control:
            try:
                positions = await self.executor._call_with_retry(
                    "get_all_positions",
                    self.executor.trading_client.get_all_positions,
                )
            except Exception as exc:
                logger.warning(
                    "Skipping entry for %s: failed to verify shared-account broker positions (%s).",
                    candidate.symbol,
                    exc,
                )
                return
            owned_qty = self.risk_manager.owned_position_qty(candidate.symbol)
            for pos in positions or []:
                if str(getattr(pos, "symbol", "")).upper() != candidate.symbol.upper():
                    continue
                broker_qty = int(float(str(getattr(pos, "qty", 0))))
                if broker_qty < 0 or abs(broker_qty) > owned_qty:
                    logger.warning(
                        "Skipping entry for %s: external broker position detected on shared account (broker_qty=%d owned_qty=%d).",
                        candidate.symbol,
                        broker_qty,
                        owned_qty,
                    )
                    return

        res = await self.executor.execute_limit_order(
            symbol=candidate.symbol,
            qty=qty,
            side=OrderSide.BUY,
            initial_quote=quote,
            max_notional_usd=self.config.risk.max_position_size_usd,
            should_abort=lambda: self.risk_manager.should_flatten(to_et(self._clock())),
            can_submit=lambda: self.risk_manager.can_submit_entry(to_et(self._clock())),
            abort_event=self._flatten_abort_event,
            is_exit=False,
        )
        if res.filled_qty > 0:
            if res.avg_fill_price is None:
                order_key = f"pending-price-{res.order_id or candidate.symbol}"
                self.risk_manager.register_unresolved_order(
                    order_key,
                    symbol=candidate.symbol,
                    side=OrderSide.BUY.value,
                    qty=res.filled_qty,
                    order_id=res.order_id,
                    direction=1,
                    order_chain=list(res.order_chain) or ([res.order_id] if res.order_id else None),
                    is_exit=False,
                    broker_final=True,
                )
                logger.warning(
                    "ENTRY fill %s x%d missing avg_fill_price; holding pending for broker pricing.",
                    candidate.symbol,
                    res.filled_qty,
                )
                return

            fill_price = res.avg_fill_price
            fill_time = res.filled_at or to_et(self._clock())
            self.risk_manager.record_or_merge_position(
                ManagedPosition(
                    symbol=candidate.symbol,
                    underlying_symbol=bar.symbol,
                    contract_type=side_type,
                    qty=res.filled_qty,
                    entry_price=fill_price,
                    entry_time=fill_time,
                    current_price=fill_price,
                    entry_order_id=res.order_id,
                    signal_timestamp=bar.timestamp,
                )
            )
            logger.info(
                "ENTRY FILLED %s x%d/%d @ %.2f (status=%s) | %s",
                candidate.symbol,
                res.filled_qty,
                qty,
                fill_price,
                res.status,
                reason,
            )
        elif res.unresolved:
            logger.error(
                "Entry order unresolved for %s (status=%s): %s",
                candidate.symbol,
                res.status,
                res.reason,
            )
        else:
            logger.info(
                "Entry limit order unfilled for %s (status=%s): %s",
                candidate.symbol,
                res.status,
                res.reason,
            )

    async def handle_bar(self, bar: BarData) -> None:
        """Process one incoming 1m bar: flatten guard, indicators, risk exits, cache, entries."""
        need_cache_warm = False
        async with self._bar_lock:
            self._sync_session_state(bar.session_date)
            now_et = to_et(self._clock())

            # Enforce mandatory 15:30 ET flatten BEFORE any optional contract discovery.
            flatten_ts = now_et if self.risk_manager.should_flatten(now_et) else bar.timestamp
            if self.risk_manager.should_flatten(flatten_ts):
                await self.risk_manager.enforce_flatten_if_due(
                    flatten_ts,
                    self.executor,
                    dry_run=self.dry_run,
                )
                self.indicators.update(bar)
                return

            snapshot = self.indicators.update(bar)
            if snapshot is None or self.risk_manager.flattened_today:
                return

            has_open = bool(self.risk_manager.open_positions)
            if not has_open and self.risk_manager.kill_switch_active:
                return

            for pos in list(self.risk_manager.open_positions.values()):
                await self._refresh_position_mark(pos)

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
                and not self.risk_manager.kill_switch_active
                and not self.risk_manager.flattened_today
                and len(self.risk_manager.open_positions) < self.config.risk.max_concurrent_positions
                and not self.executor.cache_covers_spot(bar.session_date, bar.close)
            ):
                need_cache_warm = True

        # Warm/refresh contract cache outside _bar_lock so watchdog 15:30 ET flatten is never blocked.
        if need_cache_warm:
            await self._ensure_contract_cache(bar)

        async with self._bar_lock:
            now_et = to_et(self._clock())
            flatten_ts = now_et if self.risk_manager.should_flatten(now_et) else bar.timestamp
            if self.risk_manager.should_flatten(flatten_ts):
                await self.risk_manager.enforce_flatten_if_due(
                    flatten_ts,
                    self.executor,
                    dry_run=self.dry_run,
                )
                return
            if (
                not self.risk_manager.kill_switch_active
                and not self.risk_manager.flattened_today
                and len(self.risk_manager.open_positions) < self.config.risk.max_concurrent_positions
            ):
                sig = self.strategy.evaluate(snapshot, None, now_et=now_et)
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

    async def watchdog_tick(self, now_et: datetime | None = None) -> None:
        """Single watchdog check giving 15:30 ET flatten strict priority over reconciliation."""
        pre_ts = to_et(now_et or self._clock())
        if self.risk_manager.should_flatten(pre_ts):
            self._flatten_abort_event.set()

        async with self._bar_lock:
            ts_et = to_et(now_et or self._clock())
            self._sync_session_state(ts_et.date())
            if self.risk_manager.should_flatten(ts_et):
                self._flatten_abort_event.set()
                completed = await self.risk_manager.enforce_flatten_if_due(
                    ts_et,
                    self.executor,
                    dry_run=self.dry_run,
                )
                if completed:
                    return
                if not self.dry_run and self.risk_manager.has_unresolved_orders:
                    await self.reconcile_broker_positions(now_et=to_et(now_et or self._clock()))
                return
            self._flatten_abort_event.clear()
            if not self.dry_run and self.risk_manager.has_unresolved_orders:
                await self.reconcile_broker_positions(now_et=ts_et)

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

    def _register_unresolved_mutations(self, mutations: list[dict[str, Any]]) -> int:
        """Persist executor mutation metadata into RiskManager.unresolved_orders."""
        registered = 0
        for meta in mutations:
            oid = meta.get("order_id")
            coid = meta.get("client_order_id")
            key = meta.get("order_key") or oid or coid
            if not key:
                continue
            self.risk_manager.register_unresolved_order(
                str(key),
                symbol=str(meta.get("symbol") or self.config.broker.symbol),
                side=str(meta.get("side") or "unknown"),
                qty=int(meta.get("qty") or 0),
                client_order_id=coid,
                order_id=oid,
                is_stop_out=bool(meta.get("is_stop_out", False)),
                entry_price=meta.get("entry_price"),
                direction=int(meta.get("direction", 1)),
                order_chain=list(meta.get("order_chain") or []),
                unscoped=not bool(meta.get("symbol")),
                is_exit=bool(meta.get("is_exit", False)),
            )
            registered += 1
        return registered

    async def run(self, shutdown_event: asyncio.Event | None = None) -> None:
        """Seed session indicators, reconcile broker state, run stream & watchdog, and reconcile on exit."""
        event = shutdown_event or asyncio.Event()
        loop = asyncio.get_running_loop()

        registered_loop_signals: list[signal.Signals] = []
        previous_sync_handlers: dict[signal.Signals, Any] = {}
        stream_task: asyncio.Task[None] | None = None
        watchdog_task: asyncio.Task[None] | None = None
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

            now_et = to_et(self._clock())
            self._sync_session_state(now_et.date())
            await self.seed_session_indicators(now_et=now_et)
            if not self.dry_run:
                await self.reconcile_broker_positions(now_et=now_et, trip_kill_switch_on_error=True)

            stream_task = asyncio.create_task(self.data_stream.run(event), name="market-data-stream")
            watchdog_task = asyncio.create_task(self._watchdog_loop(event), name="risk-watchdog")
            trading_started = True

            _, pending = await asyncio.wait(
                {stream_task, watchdog_task},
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
            for task in (stream_task, watchdog_task):
                if task is not None and not task.done():
                    task.cancel()
            tasks_to_await = [t for t in (stream_task, watchdog_task) if t is not None]
            if tasks_to_await:
                await asyncio.gather(*tasks_to_await, return_exceptions=True)
        finally:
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
                        has_unscoped = any(not remaining_symbols.get(oid) for oid in remaining)
                        if remaining and not has_unscoped:
                            for oid in remaining:
                                scoped_sym = remaining_symbols[oid]
                                self.risk_manager.register_unresolved_order(
                                    oid,
                                    symbol=scoped_sym,
                                    side=remaining_sides.get(oid, "unknown"),
                                    qty=0,
                                    order_id=oid,
                                    unscoped=False,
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

        if stream_exc is not None:
            raise stream_exc
        if getattr(self.data_stream, "_fatal_triggered", False):
            raise RuntimeError("MarketDataStream terminated after reaching max consecutive failures.")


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


if __name__ == "__main__":
    raise SystemExit(main())
