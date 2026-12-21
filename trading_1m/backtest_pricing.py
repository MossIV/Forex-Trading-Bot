"""Black-Scholes proxy and historical option bar pricing models for backtesting."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import logging
import math
import re
from typing import Any, Literal, Protocol

from alpaca.data.requests import OptionBarsRequest
from alpaca.data.timeframe import TimeFrame

from .models import ET_TZ, OptionQuote, OptionSideType, to_et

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
        cur_date = ts_et.date()
        exp_dt = datetime.combine(expiration, time(16, 0), tzinfo=ET_TZ)
        if expiration < cur_date:
            return 1e-6
        if expiration == cur_date:
            remaining_sec = max(60.0, (exp_dt - ts_et).total_seconds())
            return remaining_sec / _TRADING_YEAR_SECONDS
        cal_days = (expiration - cur_date).days
        trading_days = sum(
            1
            for offset in range(1, cal_days + 1)
            if (cur_date + timedelta(days=offset)).weekday() < 5
        )
        trading_days = max(1, trading_days)
        eod_today = datetime.combine(cur_date, time(16, 0), tzinfo=ET_TZ)
        rem_today = max(0.0, (eod_today - ts_et).total_seconds())
        trading_secs = rem_today + (trading_days * 6.5 * 3600.0)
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
