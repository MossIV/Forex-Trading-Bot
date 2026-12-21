"""Deterministic 1-minute replay backtest engine and option pricing models."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
import logging
from pathlib import Path

from alpaca.data.historical import OptionHistoricalDataClient, StockHistoricalDataClient
from alpaca.trading.enums import OrderSide

from .backtest_data import BarCache, fetch_historical_bars, load_bars_from_csv
from .backtest_metrics import BacktestMetrics, BacktestTrade, compute_metrics, format_tearsheet
from .backtest_pricing import (
    BlackScholesProxyPricingModel,
    HistoricalOptionBarPricingModel,
    OptionPricingModel,
    bs_price_and_greeks,
    build_occ_symbol,
    parse_occ_symbol,
)
from .config import BotConfig, load_config
from .indicators import SessionIndicatorEngine, build_tod_volume_profile
from .models import (
    ET_TZ,
    BarData,
    IndicatorSnapshot,
    ManagedPosition,
    OptionQuote,
    OptionSideType,
    Signal,
    SignalType,
    to_et,
)
from .options_executor import compute_limit_price
from .risk_manager import RiskManager
from .strategy import BaseStrategy, VwapReclaimRejectionStrategy

logger = logging.getLogger(__name__)


@dataclass
class BacktestResult:
    """Raw output of a BacktestEngine replay run."""

    trades: list[BacktestTrade] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)
    equity_curve: list[tuple[datetime, float]] = field(default_factory=list)
    initial_equity_usd: float = 10_000.0
    final_equity_usd: float = 10_000.0
    bars_processed: int = 0

    def metrics(self) -> BacktestMetrics:
        """Compute BacktestMetrics for this result."""
        return compute_metrics(
            self.trades,
            self.equity_curve,
            initial_equity_usd=self.initial_equity_usd,
        )


class BacktestEngine:
    """Deterministic causal replay engine mirroring TradingBot.handle_bar."""

    def __init__(
        self,
        config: BotConfig,
        *,
        strategy: BaseStrategy | None = None,
        pricing_model: OptionPricingModel | None = None,
        initial_equity_usd: float = 10_000.0,
    ) -> None:
        self.config = config
        self.initial_equity_usd = initial_equity_usd
        self.indicators = SessionIndicatorEngine(config.indicators, config.session)
        self.strategy = strategy or VwapReclaimRejectionStrategy(config.strategy)
        self.risk_manager = RiskManager(
            config.risk.model_copy(update={"state_file": None}),
            config.session,
            state_file=None,
        )
        self.pricing_model: OptionPricingModel = pricing_model or BlackScholesProxyPricingModel(
            underlying_symbol=config.broker.symbol,
            spread_pct=min(config.options.max_bid_ask_spread_pct, 0.02),
            tick_size=config.options.option_tick_size,
            strike_selection=config.options.strike_selection,
            target_dte=config.options.target_dte,
        )

    def _effective_dte(self, ts_et: datetime) -> int:
        opt_cfg = self.config.options
        if (
            opt_cfg.target_dte == 0
            and opt_cfg.roll_to_1dte_after_et is not None
            and to_et(ts_et).timetz().replace(tzinfo=None) >= opt_cfg.roll_to_1dte_after_et
        ):
            return 1
        return opt_cfg.target_dte

    def run(
        self,
        bars: list[BarData],
        *,
        initial_tod_profile: dict[time, float] | None = None,
    ) -> BacktestResult:
        """Replay normalized 1m bars chronologically with zero look-ahead."""
        sorted_bars = sorted(bars, key=lambda b: b.timestamp)
        self.indicators.reset()
        self.indicators.set_tod_volume_profile(initial_tod_profile)
        self.risk_manager = RiskManager(
            self.config.risk.model_copy(update={"state_file": None}),
            self.config.session,
            state_file=None,
        )
        if sorted_bars:
            first_date = sorted_bars[0].session_date
            self.risk_manager.reset_session(first_date)
            self.strategy.on_session_reset(first_date)

        trades: list[BacktestTrade] = []
        signals: list[Signal] = []
        equity_curve: list[tuple[datetime, float]] = []
        cumulative_realized = 0.0
        open_meta: dict[str, dict[str, Any]] = {}
        prior_sessions: list[tuple[date, list[BarData]]] = []
        current_session_bars: list[BarData] = []
        active_session_date: date | None = sorted_bars[0].session_date if sorted_bars else None

        bars_processed = 0

        def _close_position(
            pos: ManagedPosition,
            exit_price: float,
            exit_ts: datetime,
            exit_reason: str,
            is_stop_out: bool,
        ) -> None:
            nonlocal cumulative_realized
            meta = open_meta.pop(pos.symbol, {})
            realized = self.risk_manager.record_position_closed(
                pos.symbol,
                exit_price=exit_price,
                exit_time=exit_ts,
                is_stop_out=is_stop_out,
            )
            cumulative_realized += realized
            pct_at_exit = (
                ((exit_price - pos.entry_price) / pos.entry_price) * pos.direction
                if pos.entry_price > 0.0
                else 0.0
            )
            mfe = max(float(meta.get("mfe_pct", pct_at_exit)), pct_at_exit)
            mae = min(float(meta.get("mae_pct", pct_at_exit)), pct_at_exit)
            trades.append(
                BacktestTrade(
                    session_date=exit_ts.date(),
                    symbol=pos.symbol,
                    contract_type=pos.contract_type,
                    qty=pos.qty,
                    entry_time=pos.entry_time,
                    exit_time=exit_ts,
                    entry_price=pos.entry_price,
                    exit_price=exit_price,
                    realized_pnl_usd=realized,
                    exit_reason=exit_reason,
                    mfe_pct=mfe,
                    mae_pct=mae,
                    dte=int(meta.get("dte", 0)),
                    rvol=meta.get("rvol"),
                    vwap_dist_sigma=meta.get("vwap_dist_sigma"),
                )
            )

        bars_processed = 0
        last_bar: BarData | None = None
        for bar in sorted_bars:
            if active_session_date is not None and bar.session_date > active_session_date:
                if self.risk_manager.open_positions:
                    settle_ts = last_bar.timestamp if last_bar is not None else bar.timestamp
                    settle_spot = last_bar.close if last_bar is not None else bar.close
                    for pos in list(self.risk_manager.open_positions.values()):
                        quote = self.pricing_model.quote_symbol(pos.symbol, settle_spot, settle_ts)
                        exit_px = quote.bid_price if quote is not None else pos.mark_price
                        _close_position(pos, exit_px, settle_ts, "session_end", False)
                    equity_curve.append((settle_ts, self.initial_equity_usd + cumulative_realized))
                if current_session_bars:
                    prior_sessions.append((active_session_date, current_session_bars))
                    prior_sessions = prior_sessions[-20:]
                    current_session_bars = []
                flat_prior = [b for _, sess_bars in prior_sessions for b in sess_bars]
                if len(prior_sessions) >= 3 or not initial_tod_profile:
                    profile = build_tod_volume_profile(flat_prior, min_days=3, max_days=20)
                    if profile:
                        self.indicators.set_tod_volume_profile(profile)
                active_session_date = bar.session_date
            current_session_bars.append(bar)
            last_bar = bar

            if (
                self.risk_manager.session_date is None
                or bar.session_date > self.risk_manager.session_date
            ):
                self.risk_manager.reset_session(bar.session_date, clear_kill_switch=True)
                self.strategy.on_session_reset(bar.session_date)

            if self.risk_manager.should_flatten(bar.timestamp):
                for pos in list(self.risk_manager.open_positions.values()):
                    quote = self.pricing_model.quote_symbol(pos.symbol, bar.close, bar.timestamp)
                    exit_px = quote.bid_price if quote is not None else pos.mark_price
                    _close_position(pos, exit_px, bar.timestamp, "flatten", False)
                self.risk_manager._flattened_today = True
                self.indicators.update(bar)
                equity_curve.append((bar.timestamp, self.initial_equity_usd + cumulative_realized))
                bars_processed += 1
                continue

            snapshot = self.indicators.update(bar)
            if snapshot is None:
                continue
            bars_processed += 1
            if self.risk_manager.flattened_today:
                continue

            for pos in list(self.risk_manager.open_positions.values()):
                quote = self.pricing_model.quote_symbol(pos.symbol, bar.close, bar.timestamp)
                if quote is not None and quote.is_valid:
                    if hasattr(pos, "update_mark"):
                        pos.update_mark(quote.mid_price)
                    else:
                        pos.current_price = quote.mid_price
                    meta = open_meta.setdefault(pos.symbol, {"mfe_pct": 0.0, "mae_pct": 0.0})
                    pnl_pct = pos.unrealized_pnl_pct
                    meta["mfe_pct"] = max(float(meta["mfe_pct"]), pnl_pct)
                    meta["mae_pct"] = min(float(meta["mae_pct"]), pnl_pct)

            if self.risk_manager.open_positions and self.risk_manager.check_daily_loss_breached():
                for pos in list(self.risk_manager.open_positions.values()):
                    quote = self.pricing_model.quote_symbol(pos.symbol, bar.close, bar.timestamp)
                    exit_px = quote.bid_price if quote is not None else pos.mark_price
                    _close_position(pos, exit_px, bar.timestamp, "daily_loss", True)
                equity_curve.append((bar.timestamp, self.initial_equity_usd + cumulative_realized))
                continue

            for pos in list(self.risk_manager.open_positions.values()):
                sig = self.strategy.evaluate(snapshot, pos, now_et=bar.timestamp)
                signals.append(sig)
                if sig.signal_type == SignalType.EXIT:
                    exit_type = str(sig.metadata.get("exit_type") or "exit")
                    is_stop_out = exit_type == "stop_loss"
                    quote = self.pricing_model.quote_symbol(pos.symbol, bar.close, bar.timestamp)
                    exit_px = quote.bid_price if quote is not None else pos.mark_price
                    _close_position(pos, exit_px, bar.timestamp, exit_type, is_stop_out)

            if (
                not self.risk_manager.kill_switch_active
                and not self.risk_manager.flattened_today
                and not self.risk_manager.has_unknown_pnl
                and len(self.risk_manager.open_positions) < self.config.risk.max_concurrent_positions
            ):
                sig = self.strategy.evaluate(snapshot, None, now_et=bar.timestamp)
                signals.append(sig)
                if sig.signal_type in (SignalType.BUY_CALL, SignalType.BUY_PUT):
                    side_type = (
                        OptionSideType.CALL
                        if sig.signal_type == SignalType.BUY_CALL
                        else OptionSideType.PUT
                    )
                    dte = self._effective_dte(bar.timestamp)
                    sym, quote, _strike, actual_dte = self.pricing_model.select_and_quote(
                        side_type,
                        bar.close,
                        bar.timestamp,
                        dte,
                    )
                    limit_price = compute_limit_price(
                        quote,
                        OrderSide.BUY,
                        self.config.options.slippage_offset,
                        tick_size=self.config.options.option_tick_size,
                    )
                    allowed, qty, _ = self.risk_manager.check_entry_allowed(
                        bar.timestamp,
                        limit_price,
                        stop_loss_pct=self.config.strategy.option_stop_loss_pct,
                    )
                    if allowed and qty > 0:
                        pos = ManagedPosition(
                            symbol=sym,
                            underlying_symbol=bar.symbol,
                            contract_type=side_type,
                            qty=qty,
                            entry_price=limit_price,
                            entry_time=bar.timestamp,
                            current_price=quote.mid_price,
                            signal_timestamp=bar.timestamp,
                        )
                        self.risk_manager.record_or_merge_position(pos)
                        vwap_dist = (
                            (bar.close - snapshot.vwap) / snapshot.vwap_std
                            if snapshot.vwap_std > 0.0
                            else 0.0
                        )
                        open_meta[sym] = {
                            "mfe_pct": pos.unrealized_pnl_pct,
                            "mae_pct": pos.unrealized_pnl_pct,
                            "dte": actual_dte,
                            "rvol": snapshot.rvol,
                            "vwap_dist_sigma": vwap_dist,
                        }

            unrealized = sum(p.unrealized_pnl_usd for p in self.risk_manager.open_positions.values())
            equity_curve.append((bar.timestamp, self.initial_equity_usd + cumulative_realized + unrealized))

        final_unrealized = sum(
            p.unrealized_pnl_usd for p in self.risk_manager.open_positions.values()
        )
        return BacktestResult(
            trades=trades,
            signals=signals,
            equity_curve=equity_curve,
            initial_equity_usd=self.initial_equity_usd,
            final_equity_usd=self.initial_equity_usd + cumulative_realized + final_unrealized,
            bars_processed=bars_processed,
        )


@dataclass(frozen=True)
class WalkForwardABResult:
    """In-sample / out-of-sample A/B comparison between baseline and enhanced configs."""

    is_dates: tuple[date, date]
    oos_dates: tuple[date, date]
    baseline_is: BacktestMetrics
    baseline_oos: BacktestMetrics
    enhanced_is: BacktestMetrics
    enhanced_oos: BacktestMetrics


def run_walk_forward_ab(
    bars: list[BarData],
    baseline_config: BotConfig,
    enhanced_config: BotConfig,
    *,
    is_fraction: float = 0.5,
    pricing_model_factory: Callable[[BotConfig], OptionPricingModel] | None = None,
) -> WalkForwardABResult:
    """Split bars by session date into IS/OOS windows and compare baseline vs enhanced."""
    sorted_bars = sorted(bars, key=lambda b: b.timestamp)
    session_dates = sorted({b.session_date for b in sorted_bars})
    if len(session_dates) < 2:
        raise ValueError("Walk-forward A/B requires at least 2 distinct session dates.")

    split_idx = max(1, min(len(session_dates) - 1, int(len(session_dates) * is_fraction)))
    is_day_set = set(session_dates[:split_idx])
    oos_day_set = set(session_dates[split_idx:])
    is_bars = [b for b in sorted_bars if b.session_date in is_day_set]
    oos_bars = [b for b in sorted_bars if b.session_date in oos_day_set]

    is_tod_profile = build_tod_volume_profile(is_bars, min_days=3, max_days=20)
    def _model_for(cfg: BotConfig) -> OptionPricingModel | None:
        return pricing_model_factory(cfg) if pricing_model_factory is not None else None

    base_is = BacktestEngine(baseline_config, pricing_model=_model_for(baseline_config)).run(is_bars).metrics()
    base_oos = BacktestEngine(baseline_config, pricing_model=_model_for(baseline_config)).run(oos_bars).metrics()
    enh_is = BacktestEngine(enhanced_config, pricing_model=_model_for(enhanced_config)).run(is_bars).metrics()
    enh_oos = BacktestEngine(enhanced_config, pricing_model=_model_for(enhanced_config)).run(
        oos_bars,
        initial_tod_profile=is_tod_profile or None,
    ).metrics()

    return WalkForwardABResult(
        is_dates=(session_dates[0], session_dates[split_idx - 1]),
        oos_dates=(session_dates[split_idx], session_dates[-1]),
        baseline_is=base_is,
        baseline_oos=base_oos,
        enhanced_is=enh_is,
        enhanced_oos=enh_oos,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic replay backtester for trading_1m.")
    parser.add_argument("--start", type=str, required=True, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", type=str, required=True, help="End date YYYY-MM-DD")
    parser.add_argument("--csv", type=str, default=None, help="Optional CSV file of 1m bars")
    parser.add_argument("--use-option-bars", action="store_true", help="Use Alpaca option bars when available")
    parser.add_argument("--ab-compare", action="store_true", help="Run IS/OOS baseline vs enhanced A/B comparison")
    parser.add_argument("--json-out", type=str, default=None, help="Optional path for JSON report")
    parser.add_argument("--env-file", type=str, default=None, help="Optional .env config path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    start_date = date.fromisoformat(args.start)
    end_date = date.fromisoformat(args.end)
    config = load_config(args.env_file, require_credentials=False)
    config.risk.state_file = None

    if args.csv:
        bars = [
            b for b in load_bars_from_csv(args.csv, symbol=config.broker.symbol)
            if start_date <= b.session_date <= end_date
        ]
    else:
        api_key = config.broker.api_key_id.get_secret_value()
        secret_key = config.broker.api_secret_key.get_secret_value()
        stock_client = (
            StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)
            if api_key and secret_key
            else None
        )
        bars = fetch_historical_bars(
            config.broker.symbol,
            start_date,
            end_date,
            stock_client=stock_client,
            feed=config.broker.data_feed,
        )

    pricing_model_factory: Callable[[BotConfig], OptionPricingModel] | None = None
    if args.use_option_bars:
        api_key = config.broker.api_key_id.get_secret_value()
        secret_key = config.broker.api_secret_key.get_secret_value()
        opt_client = (
            OptionHistoricalDataClient(api_key=api_key, secret_key=secret_key)
            if api_key and secret_key
            else None
        )

        def _build_option_bar_model(cfg: BotConfig) -> OptionPricingModel:
            return HistoricalOptionBarPricingModel(
                opt_client,
                BlackScholesProxyPricingModel(
                    underlying_symbol=cfg.broker.symbol,
                    strike_selection=cfg.options.strike_selection,
                    target_dte=cfg.options.target_dte,
                ),
            )

        pricing_model_factory = _build_option_bar_model

    if args.ab_compare:
        baseline_cfg = config.model_copy(
            update={
                "strategy": config.strategy.model_copy(
                    update={
                        "rvol_mode": "rolling",
                        "max_vwap_crosses_30m": 999,
                        "require_htf_trend_alignment": False,
                        "vwap_stop_atr_buffer": 0.0,
                    }
                )
            }
        )
        ab = run_walk_forward_ab(
            bars,
            baseline_cfg,
            config,
            pricing_model_factory=pricing_model_factory,
        )
        print("=== Baseline OOS ===")
        print(format_tearsheet(ab.baseline_oos))
        print("=== Enhanced OOS ===")
        print(format_tearsheet(ab.enhanced_oos))
        if args.json_out:
            out_path = Path(args.json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(
                    {
                        "is_dates": [d.isoformat() for d in ab.is_dates],
                        "oos_dates": [d.isoformat() for d in ab.oos_dates],
                        "baseline_is": ab.baseline_is.to_dict(),
                        "baseline_oos": ab.baseline_oos.to_dict(),
                        "enhanced_is": ab.enhanced_is.to_dict(),
                        "enhanced_oos": ab.enhanced_oos.to_dict(),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        return 0

    pricing_model = pricing_model_factory(config) if pricing_model_factory is not None else None
    engine = BacktestEngine(config, pricing_model=pricing_model)
    result = engine.run(bars)
    metrics = result.metrics()
    print(format_tearsheet(metrics))
    report = {
        "bars_processed": result.bars_processed,
        "initial_equity_usd": round(result.initial_equity_usd, 2),
        "final_equity_usd": round(result.final_equity_usd, 2),
        "metrics": metrics.to_dict(),
        "trades": [
            {
                "session_date": t.session_date.isoformat(),
                "symbol": t.symbol,
                "contract_type": t.contract_type.value,
                "qty": t.qty,
                "entry_time": t.entry_time.isoformat(),
                "exit_time": t.exit_time.isoformat(),
                "entry_price": round(t.entry_price, 4),
                "exit_price": round(t.exit_price, 4),
                "realized_pnl_usd": round(t.realized_pnl_usd, 2),
                "exit_reason": t.exit_reason,
                "mfe_pct": round(t.mfe_pct, 6),
                "mae_pct": round(t.mae_pct, 6),
                "dte": t.dte,
                "rvol": round(t.rvol, 4) if t.rvol is not None else None,
                "vwap_dist_sigma": round(t.vwap_dist_sigma, 4) if t.vwap_dist_sigma is not None else None,
            }
            for t in result.trades
        ],
    }
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
