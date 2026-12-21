"""Live/dry-run option entry and exit order execution handlers and quote mark refreshing."""

from __future__ import annotations

import inspect
import logging
from datetime import date, datetime
from typing import Any

from alpaca.trading.enums import OrderSide

from .models import BarData, ManagedPosition, OptionSideType, to_et
from .options_executor import _AbortRequestedError, _await_or_abort, compute_limit_price

logger = logging.getLogger("trading_1m")


class TradeExecutionMixin:
    """Handles option mark polling, exit order submission, contract selection, and entry dispatch."""

    def _can_query_dry_run_market_data(self) -> bool:
        """Return True when live/mock option data can be queried in dry-run mode."""
        if self.executor is None:
            return False
        if self._custom_executor:
            return True
        return bool(
            self.config.broker.api_key_id.get_secret_value().strip()
            and self.config.broker.api_secret_key.get_secret_value().strip()
        )

    async def _fetch_position_marks(self, symbols: list[str]) -> dict[str, tuple[float, datetime | None]]:
        """Fetch timestamped mark quotes outside _bar_lock, aborting immediately on flatten signal."""
        if not symbols or (self.dry_run and not self._can_query_dry_run_market_data()):
            return {}
        try:
            quotes = await _await_or_abort(
                self.executor.get_latest_quotes(symbols),
                self._flatten_abort_event,
            )
        except _AbortRequestedError:
            return {}
        except Exception as exc:
            logger.debug("Failed to refresh mark quotes for %s: %s", symbols, exc)
            return {}
        marks: dict[str, tuple[float, datetime | None]] = {}
        for sym, quote in quotes.items():
            if quote is not None and quote.is_valid:
                marks[sym] = (quote.mid_price, quote.timestamp)
        return marks

    def _update_position_telemetry(self, position: ManagedPosition) -> None:
        meta = self._entry_telemetry.get(position.symbol)
        if meta is None:
            return
        pnl_pct = position.unrealized_pnl_pct
        meta["mfe_pct"] = max(float(meta.get("mfe_pct", pnl_pct)), pnl_pct)
        meta["mae_pct"] = min(float(meta.get("mae_pct", pnl_pct)), pnl_pct)

    def _journal_exit_fill(
        self,
        *,
        symbol: str,
        underlying: str | None = None,
        contract_type: OptionSideType | None = None,
        qty: int,
        entry_time: datetime | None,
        exit_time: datetime,
        entry_price: float | None,
        exit_price: float | None,
        realized_pnl_usd: float,
        exit_reason: str,
        pop_telemetry: bool = True,
    ) -> None:
        """Record an exit fill (regular, partial, flatten, or reconciled) into TradeJournal."""
        meta = (
            self._entry_telemetry.pop(symbol, {})
            if pop_telemetry
            else self._entry_telemetry.get(symbol, {})
        )
        side = contract_type or self._infer_option_side(symbol)
        self.journal.record_trade(
            symbol=symbol,
            underlying=underlying or self.config.broker.symbol,
            contract_type=side.value,
            qty=qty,
            entry_time_et=entry_time or exit_time,
            exit_time_et=exit_time,
            expected_mid=meta.get("expected_mid"),
            fill_price=meta.get("fill_price", entry_price),
            exit_price=exit_price,
            realized_pnl_usd=realized_pnl_usd,
            exit_reason=exit_reason,
            mfe_pct=meta.get("mfe_pct"),
            mae_pct=meta.get("mae_pct"),
            delta=meta.get("delta"),
            iv=meta.get("iv"),
            dte=meta.get("dte"),
            rvol=meta.get("rvol"),
            vwap_dist_sigma=meta.get("vwap_dist_sigma"),
        )

    def _on_flatten_exit_fill(self, event: dict[str, Any]) -> None:
        """Journal priced exit fills booked during mandatory flatten."""
        self._journal_exit_fill(
            symbol=str(event["symbol"]),
            underlying=event.get("underlying"),
            contract_type=event.get("contract_type"),
            qty=int(event["qty"]),
            entry_time=event.get("entry_time"),
            exit_time=event["exit_time"],
            entry_price=event.get("entry_price"),
            exit_price=event.get("exit_price"),
            realized_pnl_usd=float(event.get("realized_pnl_usd", 0.0)),
            exit_reason=str(event.get("exit_reason") or "flatten"),
            pop_telemetry=bool(event.get("is_full_close", True)),
        )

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
            position_entry_price=position.entry_price if position.basis_known else None,
            position_direction=position.direction,
            is_exit=True,
        )
        if res.unresolved:
            self.alerts.emit(
                "unresolved_order",
                "ERROR",
                f"EXIT order unresolved for {position.symbol} ({res.status}): {res.reason}",
                now_et=exit_time,
            )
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
                self.risk_manager.record_unpriced_exit_fill(
                    position.symbol,
                    order_key=order_key,
                    side=exit_side.value,
                    filled_qty=res.filled_qty,
                    order_id=res.order_id,
                    is_stop_out=is_stop_out,
                    entry_price=position.entry_price if position.basis_known else None,
                    direction=position.direction,
                    order_chain=list(res.order_chain) or ([res.order_id] if res.order_id else None),
                    clear_intent_key=res.client_order_id,
                )
                logger.warning(
                    "EXIT fill %s x%d missing avg_fill_price; reduced exposure and holding pending for broker accounting.",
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
                    clear_intent_key=res.client_order_id,
                )
                self._journal_exit_fill(
                    symbol=position.symbol,
                    underlying=position.underlying_symbol,
                    contract_type=position.contract_type,
                    qty=res.filled_qty,
                    entry_time=position.entry_time,
                    exit_time=actual_exit_time,
                    entry_price=position.entry_price,
                    exit_price=fill_price,
                    realized_pnl_usd=realized,
                    exit_reason=reason,
                    pop_telemetry=True,
                )
                self.alerts.emit(
                    "exit_fill",
                    "INFO",
                    f"EXIT {position.symbol} x{res.filled_qty} @ {fill_price:.2f} | pnl=${realized:.2f} | {reason}",
                    now_et=actual_exit_time,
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
                    clear_intent_key=res.client_order_id,
                )
                self._journal_exit_fill(
                    symbol=position.symbol,
                    underlying=position.underlying_symbol,
                    contract_type=position.contract_type,
                    qty=res.filled_qty,
                    entry_time=position.entry_time,
                    exit_time=actual_exit_time,
                    entry_price=position.entry_price,
                    exit_price=fill_price,
                    realized_pnl_usd=realized,
                    exit_reason=f"partial:{reason}",
                    pop_telemetry=False,
                )
                self.alerts.emit(
                    "exit_fill",
                    "INFO",
                    f"PARTIAL EXIT {position.symbol} {res.filled_qty}/{res.requested_qty} @ {fill_price:.2f} | pnl=${realized:.2f}",
                    now_et=actual_exit_time,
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

    async def _select_contract_with_clock(
        self,
        side_type: OptionSideType,
        spot_price: float,
        session_date: date,
        now_et: datetime,
    ) -> Any:
        try:
            params = inspect.signature(self.executor.select_contract).parameters
        except (TypeError, ValueError):
            params = {}
        has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if "now_et" in params or has_var_kw:
            kwargs["now_et"] = now_et
        if "clock" in params or has_var_kw:
            kwargs["clock"] = self._clock
        if kwargs:
            return await self.executor.select_contract(
                side_type,
                spot_price,
                session_date,
                **kwargs,
            )
        return await self.executor.select_contract(side_type, spot_price, session_date)

    async def _handle_entry(self, side_type: OptionSideType, bar: BarData, reason: str) -> None:
        # Check entry cutoff & risk gates against the live evaluation clock, not bar start time.
        pre_now = to_et(self._clock())
        if not self.dry_run and self._schedule_unverified_date == pre_now.date():
            logger.info("Entry blocked (%s): exchange calendar unverified for %s.", side_type.value, pre_now.date())
            return
        pre_ok, _, pre_reason = self.risk_manager.check_entry_allowed(pre_now, 0.01)
        if not pre_ok:
            logger.info("Entry blocked by RiskManager (%s): %s", side_type.value, pre_reason)
            return

        if self.dry_run:
            est_price = 1.50
            sim_symbol = (
                f"{bar.symbol}{bar.session_date:%y%m%d}"
                f"{'C' if side_type == OptionSideType.CALL else 'P'}"
                f"{int(round(bar.close * 1000)):08d}"
            )
            if self._can_query_dry_run_market_data():
                try:
                    selection = await _await_or_abort(
                        self._select_contract_with_clock(
                            side_type,
                            bar.close,
                            bar.session_date,
                            pre_now,
                        ),
                        self._flatten_abort_event,
                    )
                except _AbortRequestedError:
                    logger.info("[DRY-RUN] Contract selection aborted due to mandatory flatten.")
                    return
                except Exception as exc:
                    logger.debug(
                        "[DRY-RUN] Live contract selection unavailable (%s); falling back to $1.50.",
                        exc,
                    )
                else:
                    if selection is None:
                        logger.info(
                            "[DRY-RUN] No liquid %s contract passed filters at spot %.2f; skipping entry.",
                            side_type.value,
                            bar.close,
                        )
                        return
                    candidate, quote = selection
                    sim_symbol = candidate.symbol
                    est_price = compute_limit_price(
                        quote,
                        OrderSide.BUY,
                        self.config.options.slippage_offset,
                        tick_size=self.config.options.option_tick_size,
                    )
                    logger.info(
                        "[DRY-RUN] Selected live contract %s | bid=%.2f ask=%.2f mid=%.2f",
                        candidate.symbol,
                        quote.bid_price,
                        quote.ask_price,
                        quote.mid_price,
                    )
            allowed, qty, risk_reason = self.risk_manager.check_entry_allowed(
                to_et(self._clock()),
                est_price,
                stop_loss_pct=self.config.strategy.option_stop_loss_pct,
            )
            if not allowed:
                logger.info("[DRY-RUN] Entry blocked (%s): %s", side_type.value, risk_reason)
                return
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

        try:
            selection = await _await_or_abort(
                self._select_contract_with_clock(
                    side_type,
                    bar.close,
                    bar.session_date,
                    pre_now,
                ),
                self._flatten_abort_event,
            )
        except _AbortRequestedError:
            logger.info("Contract selection aborted due to mandatory flatten.")
            return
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
        roll_after = self.config.options.roll_to_1dte_after_et
        if (
            self.config.options.target_dte == 0
            and roll_after is not None
            and post_now.timetz().replace(tzinfo=None) >= roll_after
            and getattr(candidate, "dte", 0) == 0
        ):
            logger.info(
                "Entry skipped (%s): 0DTE contract crossed rollover cutoff %s ET during selection.",
                candidate.symbol,
                roll_after.strftime("%H:%M"),
            )
            return
        allowed, qty, risk_reason = self.risk_manager.check_entry_allowed(
            post_now,
            limit_price,
            stop_loss_pct=self.config.strategy.option_stop_loss_pct,
        )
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

        if quote.timestamp is not None and self.config.options.max_quote_age_seconds > 0.0:
            submit_now = to_et(self._clock())
            quote_age = (submit_now - to_et(quote.timestamp)).total_seconds()
            if quote_age > self.config.options.max_quote_age_seconds:
                logger.warning(
                    "Skipping entry for %s: selected quote aged %.2fs (> max_quote_age_seconds=%.2fs) before order submission.",
                    candidate.symbol,
                    quote_age,
                    self.config.options.max_quote_age_seconds,
                )
                return

        exec_max_notional_usd = self.config.risk.max_position_size_usd
        stop_loss_pct = self.config.strategy.option_stop_loss_pct
        if self.config.risk.sizing_mode == "risk_to_stop" and stop_loss_pct > 0.0:
            remaining_loss_usd = max(
                0.0,
                self.config.risk.max_daily_loss_usd + self.risk_manager.daily_pnl_usd,
            )
            risk_budget_usd = min(self.config.risk.risk_per_trade_usd, remaining_loss_usd)
            exec_max_notional_usd = min(exec_max_notional_usd, risk_budget_usd / stop_loss_pct)

        res = await self.executor.execute_limit_order(
            symbol=candidate.symbol,
            qty=qty,
            side=OrderSide.BUY,
            initial_quote=quote,
            max_notional_usd=exec_max_notional_usd,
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
                    clear_intent_key=res.client_order_id,
                )
                logger.warning(
                    "ENTRY fill %s x%d missing avg_fill_price; holding pending for broker pricing.",
                    candidate.symbol,
                    res.filled_qty,
                )
                return

            fill_price = res.avg_fill_price
            fill_time = res.filled_at or to_et(self._clock())
            prev_pos = self.risk_manager.open_positions.get(candidate.symbol)
            prev_qty = prev_pos.qty if (prev_pos is not None and prev_pos.direction == 1) else 0
            prev_meta = self._entry_telemetry.get(candidate.symbol)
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
                ),
                clear_intent_key=res.client_order_id,
            )
            if prev_qty > 0 and prev_meta is not None:
                total_qty = prev_qty + res.filled_qty
                merged_pos = self.risk_manager.open_positions.get(candidate.symbol)
                merged_fill_px = (
                    merged_pos.entry_price
                    if merged_pos is not None and merged_pos.entry_price > 0.0
                    else (
                        prev_qty * float(prev_meta.get("fill_price", fill_price))
                        + res.filled_qty * fill_price
                    )
                    / total_qty
                )
                prev_mid = prev_meta.get("expected_mid")
                merged_mid = (
                    (prev_qty * float(prev_mid) + res.filled_qty * quote.mid_price) / total_qty
                    if prev_mid is not None
                    else quote.mid_price
                )
                cur_pnl_pct = merged_pos.unrealized_pnl_pct if merged_pos is not None else 0.0
                self._entry_telemetry[candidate.symbol] = {
                    "qty": total_qty,
                    "expected_mid": merged_mid,
                    "fill_price": merged_fill_px,
                    "delta": quote.delta if quote.delta is not None else prev_meta.get("delta"),
                    "iv": quote.implied_volatility if quote.implied_volatility is not None else prev_meta.get("iv"),
                    "dte": candidate.dte,
                    "rvol": self._last_entry_context.get("rvol", prev_meta.get("rvol")),
                    "vwap_dist_sigma": self._last_entry_context.get(
                        "vwap_dist_sigma",
                        prev_meta.get("vwap_dist_sigma"),
                    ),
                    "mfe_pct": max(float(prev_meta.get("mfe_pct", cur_pnl_pct)), cur_pnl_pct),
                    "mae_pct": min(float(prev_meta.get("mae_pct", cur_pnl_pct)), cur_pnl_pct),
                }
            else:
                self._entry_telemetry[candidate.symbol] = {
                    "qty": res.filled_qty,
                    "expected_mid": quote.mid_price,
                    "fill_price": fill_price,
                    "delta": quote.delta,
                    "iv": quote.implied_volatility,
                    "dte": candidate.dte,
                    "rvol": self._last_entry_context.get("rvol"),
                    "vwap_dist_sigma": self._last_entry_context.get("vwap_dist_sigma"),
                    "mfe_pct": 0.0,
                    "mae_pct": 0.0,
                }
            self.alerts.emit(
                "entry_fill",
                "INFO",
                f"BUY_{side_type.value} {candidate.symbol} x{res.filled_qty} @ {fill_price:.2f}",
                now_et=fill_time,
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
            self.alerts.emit(
                "unresolved_order",
                "ERROR",
                f"ENTRY order unresolved for {candidate.symbol} ({res.status}): {res.reason}",
                now_et=to_et(self._clock()),
            )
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
