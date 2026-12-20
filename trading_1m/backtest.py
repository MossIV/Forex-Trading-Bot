"""Deterministic 1-minute replay backtest engine and option pricing models."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
import logging
import math
from pathlib import Path
import re
from typing import Any, Literal, Protocol

from alpaca.data.historical import OptionHistoricalDataClient, StockHistoricalDataClient
from alpaca.data.requests import OptionBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.enums import OrderSide

from .backtest_data import BarCache, fetch_historical_bars, load_bars_from_csv
from .config import BotConfig, load_config
from .indicators import SessionIndicatorEngine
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

_SQRT_2 = math.sqrt(2.0)
_SQRT_2PI = math.sqrt(2.0 * math.pi)
_TRADING_YEAR_SECONDS = 252.0 * 6.5 * 3600.0
_OCC_RE = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def bs_price_and_greeks(
    spot: float,
    strike: float,
    t_years: float,
    r: float,
    q: float,
    sigma: float,
    side: OptionSideType,
) -> tuple[float, float, float, float]:
    """Compute Black-Scholes option price, delta, gamma, and annual theta."""
    t_eff = max(t_years, 1e-6)
    vol_eff = max(sigma, 1e-4)
    sqrt_t = math.sqrt(t_eff)
    vol_sqrt_t = vol_eff * sqrt_t

    d1 = (math.log(max(spot, 1e-6) / max(strike, 1e-6)) + (r - q + 0.5 * vol_eff * vol_eff) * t_eff) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t

    disc_q = math.exp(-q * t_eff)
    disc_r = math.exp(-r * t_eff)
    pdf_d1 = _norm_pdf(d1)

    if side == OptionSideType.CALL:
        cdf_d1 = _norm_cdf(d1)
        cdf_d2 = _norm_cdf(d2)
        price = max(0.01, spot * disc_q * cdf_d1 - strike * disc_r * cdf_d2)
        delta = disc_q * cdf_d1
        theta = (
            -(spot * disc_q * pdf_d1 * vol_eff) / (2.0 * sqrt_t)
            - r * strike * disc_r * cdf_d2
            + q * spot * disc_q * cdf_d1
        )
    else:
        cdf_neg_d1 = _norm_cdf(-d1)
        cdf_neg_d2 = _norm_cdf(-d2)
        price = max(0.01, strike * disc_r * cdf_neg_d2 - spot * disc_q * cdf_neg_d1)
        delta = disc_q * (cdf_neg_d1 * -1.0)
        theta = (
            -(spot * disc_q * pdf_d1 * vol_eff) / (2.0 * sqrt_t)
            + r * strike * disc_r * cdf_neg_d2
            - q * spot * disc_q * cdf_neg_d1
        )
    gamma = (disc_q * pdf_d1) / (max(spot, 1e-6) * vol_sqrt_t)
    return price, delta, gamma, theta / 365.0


def build_occ_symbol(
    underlying: str,
    expiration: date,
    side: OptionSideType,
    strike: float,
) -> str:
    """Build standard 21-char OCC option symbol."""
    cp = "C" if side == OptionSideType.CALL else "P"
    return f"{underlying.upper()}{expiration:%y%m%d}{cp}{int(round(strike * 1000.0)):08d}"


def parse_occ_symbol(symbol: str) -> tuple[str, date, OptionSideType, float] | None:
    """Parse an OCC option symbol into (underlying, expiration_date, side, strike)."""
    m = _OCC_RE.match(symbol.strip().upper())
    if not m:
        return None
    underlying, yymmdd, cp, strike_int = m.groups()
    exp = datetime.strptime(yymmdd, "%y%m%d").date()
    side = OptionSideType.CALL if cp == "C" else OptionSideType.PUT
    return underlying, exp, side, int(strike_int) / 1000.0


class OptionPricingModel(Protocol):
    """Protocol for pricing selected option contracts during replay."""

    def select_and_quote(
        self,
        side: OptionSideType,
        spot: float,
        ts_et: datetime,
        dte: int,
    ) -> tuple[str, OptionQuote, float, int]:
        """Return (symbol, quote, strike, actual_dte) for a new entry."""

    def quote_symbol(
        self,
        symbol: str,
        spot: float,
        ts_et: datetime,
    ) -> OptionQuote | None:
        """Return an OptionQuote for an already-open option symbol."""


class BlackScholesProxyPricingModel:
    """Fast Black-Scholes option pricing proxy with configurable spread."""

    def __init__(
        self,
        *,
        underlying_symbol: str = "SPY",
        iv: float = 0.18,
        risk_free_rate: float = 0.045,
        dividend_yield: float = 0.012,
        spread_pct: float = 0.02,
        tick_size: float = 0.01,
        strike_selection: Literal["ATM", "ITM_1"] = "ATM",
        target_dte: Literal[0, 1] = 0,
    ) -> None:
        self.underlying_symbol = underlying_symbol.upper()
        self.iv = iv
        self.risk_free_rate = risk_free_rate
        self.dividend_yield = dividend_yield
        self.spread_pct = spread_pct
        self.tick_size = tick_size
        self.strike_selection = strike_selection
        self.target_dte = target_dte

    def _expiration_for(self, session_date: date, dte: int) -> tuple[date, int]:
        if dte <= 0:
            return session_date, 0
        exp = session_date + timedelta(days=1)
        while exp.weekday() >= 5:
            exp += timedelta(days=1)
        return exp, (exp - session_date).days

    def _choose_strike(self, spot: float, side: OptionSideType) -> float:
        atm = float(round(spot))
        if self.strike_selection == "ITM_1":
            return atm - 1.0 if side == OptionSideType.CALL else atm + 1.0
        return atm

    def _time_to_expiry_years(self, ts_et: datetime, expiration: date) -> float:
        exp_dt = datetime.combine(expiration, time(16, 0), tzinfo=ET_TZ)
        if expiration == ts_et.date():
            remaining_sec = max(60.0, (exp_dt - ts_et).total_seconds())
            return remaining_sec / _TRADING_YEAR_SECONDS
        days = max(1, (expiration - ts_et.date()).days)
        eod_today = datetime.combine(ts_et.date(), time(16, 0), tzinfo=ET_TZ)
        rem_today = max(0.0, (eod_today - ts_et).total_seconds())
        trading_secs = rem_today + (days * 6.5 * 3600.0)
        return max(1e-5, trading_secs / _TRADING_YEAR_SECONDS)

    def _make_quote(
        self,
        symbol: str,
        spot: float,
        strike: float,
        expiration: date,
        side: OptionSideType,
        ts_et: datetime,
    ) -> OptionQuote:
        t_years = self._time_to_expiry_years(ts_et, expiration)
        mid, delta, gamma, theta = bs_price_and_greeks(
            spot,
            strike,
            t_years,
            self.risk_free_rate,
            self.dividend_yield,
            self.iv,
            side,
        )
        half_spread = max(self.tick_size * 0.5, mid * self.spread_pct * 0.5)
        bid = round(max(0.01, mid - half_spread), 2)
        ask = round(max(bid + self.tick_size, mid + half_spread), 2)
        return OptionQuote(
            symbol=symbol,
            bid_price=bid,
            ask_price=ask,
            bid_size=25,
            ask_size=25,
            timestamp=ts_et,
        )

    def select_and_quote(
        self,
        side: OptionSideType,
        spot: float,
        ts_et: datetime,
        dte: int,
    ) -> tuple[str, OptionQuote, float, int]:
        eff_dte = self.target_dte if dte is None else dte
        expiration, actual_dte = self._expiration_for(ts_et.date(), eff_dte)
        strike = self._choose_strike(spot, side)
        symbol = build_occ_symbol(self.underlying_symbol, expiration, side, strike)
        quote = self._make_quote(symbol, spot, strike, expiration, side, ts_et)
        return symbol, quote, strike, actual_dte

    def quote_symbol(
        self,
        symbol: str,
        spot: float,
        ts_et: datetime,
    ) -> OptionQuote | None:
        parsed = parse_occ_symbol(symbol)
        if parsed is None:
            return None
        _, expiration, side, strike = parsed
        return self._make_quote(symbol, spot, strike, expiration, side, ts_et)


class HistoricalOptionBarPricingModel:
    """Option pricing model using historical option bars with BS proxy fallback."""

    def __init__(
        self,
        option_client: Any | None,
        fallback: BlackScholesProxyPricingModel | None = None,
        *,
        spread_pct: float = 0.02,
        tick_size: float = 0.01,
    ) -> None:
        self.option_client = option_client
        self.fallback = fallback or BlackScholesProxyPricingModel(
            spread_pct=spread_pct,
            tick_size=tick_size,
        )
        self.spread_pct = spread_pct
        self.tick_size = tick_size
        self._bar_cache: dict[tuple[str, date], dict[datetime, float]] = {}

    def _load_day_bars(self, symbol: str, session_date: date) -> dict[datetime, float]:
        key = (symbol, session_date)
        if key in self._bar_cache:
            return self._bar_cache[key]
        minute_map: dict[datetime, float] = {}
        if self.option_client is not None:
            try:
                req = OptionBarsRequest(
                    symbol_or_symbols=symbol,
                    timeframe=TimeFrame.Minute,
                    start=datetime.combine(session_date, time(9, 30), tzinfo=ET_TZ),
                    end=datetime.combine(session_date, time(16, 0), tzinfo=ET_TZ),
                )
                resp = self.option_client.get_option_bars(req)
                data_map = getattr(resp, "data", None)
                raw = data_map.get(symbol, []) if isinstance(data_map, dict) else (resp.get(symbol, []) if isinstance(resp, dict) else [])
                for item in raw or []:
                    ts_raw = item["timestamp"] if isinstance(item, dict) else getattr(item, "timestamp")
                    close_raw = item["close"] if isinstance(item, dict) else getattr(item, "close")
                    ts_et = to_et(ts_raw)
                    minute_map[ts_et.replace(second=0, microsecond=0)] = float(close_raw)
            except Exception as exc:
                logger.debug("Historical option bar lookup failed for %s on %s: %s", symbol, session_date, exc)
        self._bar_cache[key] = minute_map
        return minute_map

    def _bar_quote(self, symbol: str, price: float, ts_et: datetime) -> OptionQuote:
        half = max(self.tick_size * 0.5, price * self.spread_pct * 0.5)
        bid = round(max(0.01, price - half), 2)
        ask = round(max(bid + self.tick_size, price + half), 2)
        return OptionQuote(
            symbol=symbol,
            bid_price=bid,
            ask_price=ask,
            bid_size=25,
            ask_size=25,
            timestamp=ts_et,
        )

    def select_and_quote(
        self,
        side: OptionSideType,
        spot: float,
        ts_et: datetime,
        dte: int,
    ) -> tuple[str, OptionQuote, float, int]:
        symbol, proxy_quote, strike, actual_dte = self.fallback.select_and_quote(side, spot, ts_et, dte)
        minute_map = self._load_day_bars(symbol, ts_et.date())
        bar_px = minute_map.get(ts_et.replace(second=0, microsecond=0))
        if bar_px is not None and bar_px > 0.0:
            return symbol, self._bar_quote(symbol, bar_px, ts_et), strike, actual_dte
        return symbol, proxy_quote, strike, actual_dte

    def quote_symbol(
        self,
        symbol: str,
        spot: float,
        ts_et: datetime,
    ) -> OptionQuote | None:
        minute_map = self._load_day_bars(symbol, ts_et.date())
        bar_px = minute_map.get(ts_et.replace(second=0, microsecond=0))
        if bar_px is not None and bar_px > 0.0:
            return self._bar_quote(symbol, bar_px, ts_et)
        return self.fallback.quote_symbol(symbol, spot, ts_et)


@dataclass(frozen=True)
class BacktestTrade:
    """Completed simulated option trade with MFE/MAE and telemetry."""

    session_date: date
    symbol: str
    contract_type: OptionSideType
    qty: int
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    realized_pnl_usd: float
    exit_reason: str
    mfe_pct: float
    mae_pct: float
    dte: int = 0
    rvol: float | None = None
    vwap_dist_sigma: float | None = None


@dataclass
class BacktestResult:
    """Raw output of a BacktestEngine replay run."""

    trades: list[BacktestTrade] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)
    equity_curve: list[tuple[datetime, float]] = field(default_factory=list)
    initial_equity_usd: float = 10_000.0
    final_equity_usd: float = 10_000.0
    bars_processed: int = 0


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
            config.risk,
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
        return self.config.options.target_dte

    def run(self, bars: list[BarData]) -> BacktestResult:
        """Replay normalized 1m bars chronologically with zero look-ahead."""
        sorted_bars = sorted(bars, key=lambda b: b.timestamp)
        self.indicators.reset()
        self.risk_manager = RiskManager(
            self.config.risk,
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
        for bar in sorted_bars:
            if (
                self.risk_manager.session_date is None
                or bar.session_date > self.risk_manager.session_date
            ):
                self.risk_manager.reset_session(bar.session_date)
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
                    allowed, qty, _ = self.risk_manager.check_entry_allowed(bar.timestamp, limit_price)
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

        return BacktestResult(
            trades=trades,
            signals=signals,
            equity_curve=equity_curve,
            initial_equity_usd=self.initial_equity_usd,
            final_equity_usd=self.initial_equity_usd + cumulative_realized,
            bars_processed=bars_processed,
        )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic replay backtester for trading_1m.")
    parser.add_argument("--start", type=str, required=True, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", type=str, required=True, help="End date YYYY-MM-DD")
    parser.add_argument("--csv", type=str, default=None, help="Optional CSV file of 1m bars")
    parser.add_argument("--use-option-bars", action="store_true", help="Use Alpaca option bars when available")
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

    pricing_model: OptionPricingModel | None = None
    if args.use_option_bars:
        api_key = config.broker.api_key_id.get_secret_value()
        secret_key = config.broker.api_secret_key.get_secret_value()
        opt_client = (
            OptionHistoricalDataClient(api_key=api_key, secret_key=secret_key)
            if api_key and secret_key
            else None
        )
        pricing_model = HistoricalOptionBarPricingModel(
            opt_client,
            BlackScholesProxyPricingModel(
                underlying_symbol=config.broker.symbol,
                strike_selection=config.options.strike_selection,
                target_dte=config.options.target_dte,
            ),
        )

    engine = BacktestEngine(config, pricing_model=pricing_model)
    result = engine.run(bars)
    summary = {
        "bars_processed": result.bars_processed,
        "total_trades": len(result.trades),
        "final_equity_usd": round(result.final_equity_usd, 2),
        "net_pnl_usd": round(result.final_equity_usd - result.initial_equity_usd, 2),
    }
    print(json.dumps(summary, indent=2))
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
