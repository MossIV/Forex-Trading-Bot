"""Decoupled signal generation interface and VWAP reclaim/rejection + RVOL strategy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime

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

        if position.contract_type == OptionSideType.CALL:
            invalidation_level = snapshot.vwap - cfg.stop_loss_band_sigma * snapshot.vwap_std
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
            invalidation_level = snapshot.vwap + cfg.stop_loss_band_sigma * snapshot.vwap_std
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
        if snapshot.rvol is None or self._prev_snapshot is None:
            return self._hold(snapshot, "Insufficient RVOL or prior bar history")

        if snapshot.rvol < cfg.rvol_threshold:
            return self._hold(
                snapshot,
                f"RVOL below threshold ({snapshot.rvol:.2f} < {cfg.rvol_threshold:.2f})",
                rvol=snapshot.rvol,
            )

        prev = self._prev_snapshot
        not_overextended_up = snapshot.vwap_std == 0.0 or bar.close <= snapshot.upper_2sigma
        not_overextended_down = snapshot.vwap_std == 0.0 or bar.close >= snapshot.lower_2sigma

        if (
            cfg.allow_reclaim_long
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
                    f"RVOL={snapshot.rvol:.2f}"
                ),
                metadata={"vwap": snapshot.vwap, "rvol": snapshot.rvol},
            )

        if (
            cfg.allow_rejection_short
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
                    f"RVOL={snapshot.rvol:.2f}"
                ),
                metadata={"vwap": snapshot.vwap, "rvol": snapshot.rvol},
            )

        return self._hold(
            snapshot,
            "No VWAP reclaim/rejection setup on current bar",
            rvol=snapshot.rvol,
            vwap=snapshot.vwap,
        )
