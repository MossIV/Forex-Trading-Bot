"""Decoupled signal generation interface and VWAP reclaim/rejection + RVOL strategy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime, time
import json
import logging
from pathlib import Path

from .config import StrategyConfig
from .models import (
    IndicatorSnapshot,
    ManagedPosition,
    OptionSideType,
    Signal,
    SignalType,
    to_et,
)

_PNL_BOUNDARY_EPS = 1e-9
logger = logging.getLogger(__name__)


def _parse_hhmm(raw: str) -> time:
    parts = raw.strip().split(":")
    return time(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) == 3 else 0)


def _load_macro_calendar(path: str | None) -> dict[date, list[tuple[time, time]]]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        logger.warning("Configured macro calendar file does not exist: %s", p)
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        out: dict[date, list[tuple[time, time]]] = {}
        if isinstance(raw, dict):
            for date_str, entries in raw.items():
                d = date.fromisoformat(str(date_str))
                wins: list[tuple[time, time]] = []
                for item in entries or []:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        wins.append((_parse_hhmm(str(item[0])), _parse_hhmm(str(item[1]))))
                    elif isinstance(item, dict) and "start" in item and "end" in item:
                        wins.append((_parse_hhmm(str(item["start"])), _parse_hhmm(str(item["end"]))))
                if wins:
                    out[d] = wins
        return out
    except Exception as exc:
        logger.warning("Failed to parse macro calendar file %s: %s", p, exc)
        return {}


class BaseStrategy(ABC):
    """Abstract interface for 1-minute SPY options signal generators."""

    @abstractmethod
    def on_session_reset(self, session_date: date) -> None:
        """Reset per-session state when a new trading day starts."""

    @abstractmethod
    def seed_snapshot(self, snapshot: IndicatorSnapshot) -> None:
        """Seed strategy state with a historical snapshot without generating an order."""

    @abstractmethod
    def evaluate(
        self,
        snapshot: IndicatorSnapshot,
        position: ManagedPosition | None,
        *,
        now_et: datetime | None = None,
    ) -> Signal:
        """Evaluate the latest indicator snapshot and active position."""

    def evaluate_position_risk(
        self,
        position: ManagedPosition,
        now_et: datetime,
    ) -> Signal | None:
        """Evaluate position-level risk exits (SL/TP/trailing/breakeven/time)."""
        return None


class VwapReclaimRejectionStrategy(BaseStrategy):
    """VWAP reclaim (BUY_CALL) and rejection (BUY_PUT) with RVOL confirmation."""

    def __init__(self, config: StrategyConfig | None = None) -> None:
        self.config = config or StrategyConfig()
        self._session_date: date | None = None
        self._prev_snapshot: IndicatorSnapshot | None = None
        self._current_snapshot: IndicatorSnapshot | None = None
        self._macro_calendar: dict[date, list[tuple[time, time]]] = _load_macro_calendar(
            self.config.macro_calendar_file
        )

    def _is_macro_blackout(self, ts_et: datetime) -> bool:
        t = ts_et.timetz().replace(tzinfo=None)
        for start_t, end_t in self.config.macro_blackout_windows_et:
            if start_t <= t <= end_t:
                return True
        for start_t, end_t in self._macro_calendar.get(ts_et.date(), ()):
            if start_t <= t <= end_t:
                return True
        return False

    def on_session_reset(self, session_date: date) -> None:
        self._session_date = session_date
        self._prev_snapshot = None
        self._current_snapshot = None

    def _advance_bar(self, snapshot: IndicatorSnapshot) -> None:
        if self._current_snapshot is None:
            self._current_snapshot = snapshot
        elif snapshot.bar.minute_key > self._current_snapshot.bar.minute_key:
            self._prev_snapshot = self._current_snapshot
            self._current_snapshot = snapshot

    def seed_snapshot(self, snapshot: IndicatorSnapshot) -> None:
        if self._session_date is None or snapshot.session_date != self._session_date:
            self.on_session_reset(snapshot.session_date)
        self._advance_bar(snapshot)

    def _hold(self, snapshot: IndicatorSnapshot, reason: str, **meta: object) -> Signal:
        return Signal(
            signal_type=SignalType.HOLD,
            timestamp=snapshot.bar.timestamp,
            symbol=snapshot.bar.symbol,
            reason=reason,
            metadata=dict(meta),
        )

    def evaluate_position_risk(
        self,
        position: ManagedPosition,
        now_et: datetime,
    ) -> Signal | None:
        """Evaluate option SL, TP, trailing stop, breakeven ratchet, and max-hold time."""
        cfg = self.config
        eval_ts = to_et(now_et)
        sym = position.underlying_symbol

        if position.current_price is not None and position.basis_known and position.entry_price > 0.0:
            pnl_pct = position.unrealized_pnl_pct
            if pnl_pct <= -cfg.option_stop_loss_pct + _PNL_BOUNDARY_EPS:
                return Signal(
                    signal_type=SignalType.EXIT,
                    timestamp=eval_ts,
                    symbol=sym,
                    reason=(
                        f"Option stop-loss hit ({pnl_pct:.2%} <= -{cfg.option_stop_loss_pct:.2%})"
                    ),
                    metadata={"exit_type": "stop_loss", "pnl_pct": pnl_pct},
                )
            if pnl_pct >= cfg.option_take_profit_pct - _PNL_BOUNDARY_EPS:
                return Signal(
                    signal_type=SignalType.EXIT,
                    timestamp=eval_ts,
                    symbol=sym,
                    reason=(
                        f"Option take-profit hit ({pnl_pct:.2%} >= {cfg.option_take_profit_pct:.2%})"
                    ),
                    metadata={"exit_type": "take_profit", "pnl_pct": pnl_pct},
                )

            hwm = position.high_water_mark_price
            hwm_pnl_pct = (
                ((hwm - position.entry_price) / position.entry_price) * position.direction
                if hwm is not None and hwm > 0.0
                else pnl_pct
            )

            if cfg.trailing_stop_activation_pct > 0.0:
                if hwm_pnl_pct >= cfg.trailing_stop_activation_pct - _PNL_BOUNDARY_EPS:
                    position.trailing_stop_active = True
                if position.trailing_stop_active and hwm is not None and hwm > 0.0:
                    if position.direction > 0:
                        drawdown_from_hwm = (hwm - position.mark_price) / hwm
                    else:
                        drawdown_from_hwm = (position.mark_price - hwm) / hwm
                    if drawdown_from_hwm >= cfg.trailing_stop_distance_pct - _PNL_BOUNDARY_EPS:
                        return Signal(
                            signal_type=SignalType.EXIT,
                            timestamp=eval_ts,
                            symbol=sym,
                            reason=(
                                f"Trailing stop hit (drawdown {drawdown_from_hwm:.2%} >= "
                                f"{cfg.trailing_stop_distance_pct:.2%} from HWM {hwm:.2f})"
                            ),
                            metadata={
                                "exit_type": "trailing_stop",
                                "pnl_pct": pnl_pct,
                                "hwm_price": hwm,
                                "drawdown_pct": drawdown_from_hwm,
                            },
                        )

            if (
                cfg.breakeven_trigger_pct > 0.0
                and hwm_pnl_pct >= cfg.breakeven_trigger_pct - _PNL_BOUNDARY_EPS
                and pnl_pct <= 0.0 + _PNL_BOUNDARY_EPS
            ):
                return Signal(
                    signal_type=SignalType.EXIT,
                    timestamp=eval_ts,
                    symbol=sym,
                    reason=(
                        f"Breakeven stop hit (pnl {pnl_pct:.2%} <= 0.00% after HWM {hwm_pnl_pct:.2%})"
                    ),
                    metadata={
                        "exit_type": "breakeven_stop",
                        "pnl_pct": pnl_pct,
                        "hwm_pnl_pct": hwm_pnl_pct,
                    },
                )

        held_seconds = (eval_ts - position.entry_time).total_seconds()
        if held_seconds >= cfg.max_hold_minutes * 60:
            return Signal(
                signal_type=SignalType.EXIT,
                timestamp=eval_ts,
                symbol=sym,
                reason=f"Max hold time reached ({held_seconds / 60.0:.1f}m >= {cfg.max_hold_minutes}m)",
                metadata={"exit_type": "time_stop", "held_minutes": held_seconds / 60.0},
            )
        return None

    def _evaluate_exit(
        self,
        snapshot: IndicatorSnapshot,
        position: ManagedPosition,
        *,
        now_et: datetime | None = None,
    ) -> Signal:
        bar = snapshot.bar
        cfg = self.config
        eval_ts = to_et(now_et) if now_et is not None else bar.timestamp

        risk_sig = self.evaluate_position_risk(position, eval_ts)
        if risk_sig is not None:
            return Signal(
                signal_type=risk_sig.signal_type,
                timestamp=bar.timestamp,
                symbol=bar.symbol,
                reason=risk_sig.reason,
                metadata=dict(risk_sig.metadata),
            )

        atr_buffer = cfg.vwap_stop_atr_buffer * (snapshot.atr_1m or 0.0)
        stop_buffer = max(cfg.stop_loss_band_sigma * snapshot.vwap_std, atr_buffer)

        if position.contract_type == OptionSideType.CALL:
            invalidation_level = snapshot.vwap - stop_buffer
            if bar.close < invalidation_level:
                return Signal(
                    signal_type=SignalType.EXIT,
                    timestamp=bar.timestamp,
                    symbol=bar.symbol,
                    reason=(
                        f"CALL invalidation: close {bar.close:.2f} < VWAP stop {invalidation_level:.2f}"
                    ),
                    metadata={"exit_type": "stop_loss", "level": invalidation_level},
                )
            target_level = snapshot.vwap + cfg.take_profit_band_sigma * snapshot.vwap_std
            if snapshot.vwap_std > 0.0 and bar.close >= target_level:
                return Signal(
                    signal_type=SignalType.EXIT,
                    timestamp=bar.timestamp,
                    symbol=bar.symbol,
                    reason=f"CALL band target reached: close {bar.close:.2f} >= {target_level:.2f}",
                    metadata={"exit_type": "band_target", "level": target_level},
                )
        else:
            invalidation_level = snapshot.vwap + stop_buffer
            if bar.close > invalidation_level:
                return Signal(
                    signal_type=SignalType.EXIT,
                    timestamp=bar.timestamp,
                    symbol=bar.symbol,
                    reason=(
                        f"PUT invalidation: close {bar.close:.2f} > VWAP stop {invalidation_level:.2f}"
                    ),
                    metadata={"exit_type": "stop_loss", "level": invalidation_level},
                )
            target_level = snapshot.vwap - cfg.take_profit_band_sigma * snapshot.vwap_std
            if snapshot.vwap_std > 0.0 and bar.close <= target_level:
                return Signal(
                    signal_type=SignalType.EXIT,
                    timestamp=bar.timestamp,
                    symbol=bar.symbol,
                    reason=f"PUT band target reached: close {bar.close:.2f} <= {target_level:.2f}",
                    metadata={"exit_type": "band_target", "level": target_level},
                )

        return Signal(
            signal_type=SignalType.HOLD,
            timestamp=bar.timestamp,
            symbol=bar.symbol,
            reason="Holding open position; no exit trigger met",
        )

    def evaluate(
        self,
        snapshot: IndicatorSnapshot,
        position: ManagedPosition | None,
        *,
        now_et: datetime | None = None,
    ) -> Signal:
        if self._session_date is None or snapshot.session_date != self._session_date:
            self.on_session_reset(snapshot.session_date)

        self._advance_bar(snapshot)

        if position is not None:
            return self._evaluate_exit(snapshot, position, now_et=now_et)

        cfg = self.config
        bar = snapshot.bar

        if snapshot.bar_index < cfg.min_bars_since_open:
            return self._hold(
                snapshot,
                f"Warmup: bar {snapshot.bar_index} < {cfg.min_bars_since_open}",
            )
        effective_rvol = (
            snapshot.tod_rvol
            if (cfg.rvol_mode == "tod" and snapshot.tod_rvol is not None)
            else snapshot.rvol
        )
        if effective_rvol is None or self._prev_snapshot is None:
            return self._hold(snapshot, "Insufficient RVOL or prior bar history")

        if effective_rvol < cfg.rvol_threshold:
            return self._hold(
                snapshot,
                f"RVOL below threshold ({effective_rvol:.2f} < {cfg.rvol_threshold:.2f})",
                rvol=effective_rvol,
            )

        eval_ts = to_et(now_et) if now_et is not None else bar.timestamp
        if self._is_macro_blackout(eval_ts):
            return self._hold(snapshot, "Macro blackout window active", rvol=effective_rvol)

        if snapshot.vwap_cross_count_30m > cfg.max_vwap_crosses_30m:
            return self._hold(
                snapshot,
                f"Chop filter: {snapshot.vwap_cross_count_30m} VWAP crosses > {cfg.max_vwap_crosses_30m}",
                vwap_cross_count_30m=snapshot.vwap_cross_count_30m,
            )

        prev = self._prev_snapshot
        not_overextended_up = snapshot.vwap_std == 0.0 or bar.close <= snapshot.upper_2sigma
        not_overextended_down = snapshot.vwap_std == 0.0 or bar.close >= snapshot.lower_2sigma
        htf_allows_long = (not cfg.require_htf_trend_alignment) or snapshot.ema_5m_trend >= 0
        htf_allows_short = (not cfg.require_htf_trend_alignment) or snapshot.ema_5m_trend <= 0

        if (
            cfg.allow_reclaim_long
            and htf_allows_long
            and (prev.bar.close <= prev.vwap or bar.low < snapshot.vwap)
            and bar.close > snapshot.vwap
            and bar.close > bar.open
            and not_overextended_up
        ):
            return Signal(
                signal_type=SignalType.BUY_CALL,
                timestamp=bar.timestamp,
                symbol=bar.symbol,
                reason=(
                    f"VWAP reclaim confirmed: close {bar.close:.2f} > VWAP {snapshot.vwap:.2f}, "
                    f"RVOL={effective_rvol:.2f}"
                ),
                metadata={"vwap": snapshot.vwap, "rvol": effective_rvol},
            )

        if (
            cfg.allow_rejection_short
            and htf_allows_short
            and (prev.bar.close >= prev.vwap or bar.high > snapshot.vwap)
            and bar.close < snapshot.vwap
            and bar.close < bar.open
            and not_overextended_down
        ):
            return Signal(
                signal_type=SignalType.BUY_PUT,
                timestamp=bar.timestamp,
                symbol=bar.symbol,
                reason=(
                    f"VWAP rejection confirmed: close {bar.close:.2f} < VWAP {snapshot.vwap:.2f}, "
                    f"RVOL={effective_rvol:.2f}"
                ),
                metadata={"vwap": snapshot.vwap, "rvol": effective_rvol},
            )

        return self._hold(
            snapshot,
            "No VWAP reclaim/rejection setup on current bar",
            rvol=effective_rvol,
            vwap=snapshot.vwap,
        )
