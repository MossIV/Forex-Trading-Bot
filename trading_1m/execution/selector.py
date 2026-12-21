"""Daily option contract cache, exchange calendar lookup, and Greeks/liquidity selection."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time, timedelta
import logging
import math
from typing import Any

from alpaca.data.requests import OptionLatestQuoteRequest, OptionSnapshotRequest
from alpaca.trading.enums import AssetStatus, ContractType
from alpaca.trading.requests import GetCalendarRequest, GetOptionContractsRequest

from ..models import OptionContractCandidate, OptionQuote, OptionSideType, to_et
from .transport import _safe_float, _safe_int

logger = logging.getLogger("trading_1m.options_executor")


class SelectorMixin:
    """Mixin handling exchange session calendar, daily contract cache, and contract selection."""

    config: Any
    trading_client: Any
    option_data_client: Any
    _contract_cache_date: date | None
    _cached_contracts: list[OptionContractCandidate]
    _cache_strike_min: float | None
    _cache_strike_max: float | None
    _symbol_to_underlying: dict[str, str]
    _calendar_cache: dict[date, tuple[time, time] | None]

    async def get_session_calendar(self, session_date: date) -> tuple[time, time] | None | str:
        """Query Alpaca trading calendar for session_date; returns (open, close), None (holiday), or 'unavailable'."""
        if session_date in self._calendar_cache:
            return self._calendar_cache[session_date]
        if not hasattr(self.trading_client, "get_calendar"):
            return "unavailable"
        try:
            days = await self._call_with_retry(  # type: ignore[attr-defined]
                "get_calendar",
                self.trading_client.get_calendar,
                GetCalendarRequest(start=session_date, end=session_date),
            )
            for cal in days or []:
                if getattr(cal, "date", None) != session_date:
                    continue
                raw_open = getattr(cal, "open", None)
                raw_close = getattr(cal, "close", None)
                open_t = (
                    raw_open.timetz().replace(tzinfo=None)
                    if isinstance(raw_open, datetime)
                    else raw_open
                )
                close_t = (
                    raw_close.timetz().replace(tzinfo=None)
                    if isinstance(raw_close, datetime)
                    else raw_close
                )
                if isinstance(open_t, time) and isinstance(close_t, time):
                    self._calendar_cache[session_date] = (open_t, close_t)
                    return open_t, close_t
            self._calendar_cache[session_date] = None
            return None
        except Exception as exc:
            logger.warning("Failed to fetch exchange calendar for %s: %s", session_date.isoformat(), exc)
            return "unavailable"

    async def refresh_contract_cache(
        self,
        session_date: date,
        spot_price: float,
    ) -> list[OptionContractCandidate]:
        """Query TradingClient.get_option_contracts and cache contracts for session_date."""
        opt_cfg = self.config.options
        symbol = self.config.broker.symbol
        range_pct = opt_cfg.strike_search_range_pct
        strike_gte = str(round(spot_price * (1.0 - range_pct), 2))
        strike_lte = str(round(spot_price * (1.0 + range_pct), 2))
        max_exp = session_date + timedelta(days=5)

        collected: list[OptionContractCandidate] = []
        page_token: str | None = None

        for _ in range(10):
            req = GetOptionContractsRequest(
                underlying_symbols=[symbol],
                status=AssetStatus.ACTIVE,
                expiration_date_gte=session_date,
                expiration_date_lte=max_exp,
                strike_price_gte=strike_gte,
                strike_price_lte=strike_lte,
                limit=1000,
                page_token=page_token,
            )
            resp = await self._call_with_retry(  # type: ignore[attr-defined]
                "get_option_contracts",
                self.trading_client.get_option_contracts,
                req,
            )
            contracts = getattr(resp, "option_contracts", None) or []
            for c in contracts:
                if not getattr(c, "tradable", True):
                    continue
                raw_type = getattr(c, "type", None)
                if raw_type == ContractType.CALL or str(raw_type).lower() == "call":
                    side_type = OptionSideType.CALL
                elif raw_type == ContractType.PUT or str(raw_type).lower() == "put":
                    side_type = OptionSideType.PUT
                else:
                    continue

                exp_date = c.expiration_date
                dte = (exp_date - session_date).days
                if dte < 0:
                    continue

                underlying_sym = str(getattr(c, "underlying_symbol", symbol)).upper()
                self._symbol_to_underlying[str(c.symbol).upper()] = underlying_sym

                collected.append(
                    OptionContractCandidate(
                        symbol=c.symbol,
                        underlying_symbol=underlying_sym,
                        contract_type=side_type,
                        strike_price=float(c.strike_price),
                        expiration_date=exp_date,
                        open_interest=_safe_int(getattr(c, "open_interest", None), 0),
                        dte=dte,
                    )
                )

            page_token = getattr(resp, "next_page_token", None)
            if not page_token:
                break

        self._contract_cache_date = session_date
        self._cached_contracts = collected
        self._cache_strike_min = spot_price * (1.0 - range_pct)
        self._cache_strike_max = spot_price * (1.0 + range_pct)
        logger.info(
            "Cached %d tradable %s option contracts for %s (spot=%.2f, strikes=[%.2f, %.2f]).",
            len(collected),
            symbol,
            session_date,
            spot_price,
            self._cache_strike_min,
            self._cache_strike_max,
        )
        return list(collected)

    def cache_covers_spot(self, session_date: date, spot_price: float) -> bool:
        """Return True when the daily contract cache covers spot_price with strike margin."""
        if self._contract_cache_date != session_date or not self._cached_contracts:
            return False
        if self._cache_strike_min is None or self._cache_strike_max is None:
            return False
        margin = spot_price * self.config.options.strike_search_range_pct * 0.25
        return (self._cache_strike_min + margin) <= spot_price <= (self._cache_strike_max - margin)

    def _filter_and_rank_candidates(
        self,
        contracts: list[OptionContractCandidate],
        contract_type: OptionSideType,
        spot_price: float,
        session_date: date,
        *,
        effective_dte: int | None = None,
    ) -> list[OptionContractCandidate]:
        opt_cfg = self.config.options
        target_dte = opt_cfg.target_dte if effective_dte is None else effective_dte
        typed = [
            c
            for c in contracts
            if c.contract_type == contract_type and c.open_interest >= opt_cfg.min_open_interest
        ]
        if not typed:
            return []

        if target_dte == 0:
            same_day = [c for c in typed if c.expiration_date == session_date]
            if same_day:
                chosen_exp = session_date
            elif opt_cfg.fallback_to_next_dte:
                future = sorted({c.expiration_date for c in typed if c.expiration_date > session_date})
                if not future:
                    return []
                chosen_exp = future[0]
            else:
                return []
        else:
            exact_one_dte = [c for c in typed if c.dte == 1]
            if exact_one_dte:
                chosen_exp = exact_one_dte[0].expiration_date
            elif opt_cfg.fallback_to_next_dte:
                future = sorted({c.expiration_date for c in typed if c.expiration_date > session_date})
                if not future:
                    return []
                chosen_exp = future[0]
            else:
                return []

        exp_filtered = [c for c in typed if c.expiration_date == chosen_exp]
        if not exp_filtered:
            return []

        if opt_cfg.strike_selection == "ATM":
            def atm_key(c: OptionContractCandidate) -> tuple[float, int, int]:
                is_itm = (
                    c.strike_price <= spot_price
                    if contract_type == OptionSideType.CALL
                    else c.strike_price >= spot_price
                )
                return (abs(c.strike_price - spot_price), 0 if is_itm else 1, -c.open_interest)

            return sorted(exp_filtered, key=atm_key)

        def itm_key(c: OptionContractCandidate) -> tuple[int, float, int]:
            is_strict_itm = (
                c.strike_price < spot_price
                if contract_type == OptionSideType.CALL
                else c.strike_price > spot_price
            )
            return (0 if is_strict_itm else 1, abs(c.strike_price - spot_price), -c.open_interest)

        return sorted(exp_filtered, key=itm_key)

    async def get_latest_quotes(
        self,
        symbols: list[str],
        *,
        deadline: float | None = None,
    ) -> dict[str, OptionQuote]:
        """Fetch top-of-book option quotes via OptionHistoricalDataClient."""
        if not symbols:
            return {}
        req = OptionLatestQuoteRequest(symbol_or_symbols=symbols)
        raw_quotes = await self._call_with_retry(  # type: ignore[attr-defined]
            "get_option_latest_quote",
            self.option_data_client.get_option_latest_quote,
            req,
            deadline=deadline,
        )
        parsed: dict[str, OptionQuote] = {}
        for sym, q in (raw_quotes or {}).items():
            parsed[sym] = OptionQuote(
                symbol=sym,
                bid_price=_safe_float(getattr(q, "bid_price", 0.0), 0.0),
                ask_price=_safe_float(getattr(q, "ask_price", 0.0), 0.0),
                bid_size=_safe_int(getattr(q, "bid_size", 0), 0),
                ask_size=_safe_int(getattr(q, "ask_size", 0), 0),
                timestamp=getattr(q, "timestamp", None),
            )
        return parsed

    async def get_option_snapshots(
        self,
        symbols: list[str],
        *,
        deadline: float | None = None,
    ) -> dict[str, OptionQuote]:
        """Fetch option snapshots (quote + Greeks + IV), falling back to latest quotes."""
        if not symbols:
            return {}
        snapshot_fn = getattr(self.option_data_client, "get_option_snapshot", None)
        if not callable(snapshot_fn):
            return await self.get_latest_quotes(symbols, deadline=deadline)

        req = OptionSnapshotRequest(symbol_or_symbols=symbols)
        try:
            raw_snaps = await self._call_with_retry(  # type: ignore[attr-defined]
                "get_option_snapshot",
                snapshot_fn,
                req,
                deadline=deadline,
            )
        except Exception as exc:
            logger.debug("get_option_snapshot failed (%s); falling back to latest quotes.", exc)
            return await self.get_latest_quotes(symbols, deadline=deadline)

        parsed: dict[str, OptionQuote] = {}
        for sym, snap in (raw_snaps or {}).items():
            q = getattr(snap, "latest_quote", None)
            if q is None:
                continue
            greeks = getattr(snap, "greeks", None)
            delta_raw = getattr(greeks, "delta", None) if greeks is not None else None
            gamma_raw = getattr(greeks, "gamma", None) if greeks is not None else None
            theta_raw = getattr(greeks, "theta", None) if greeks is not None else None
            iv_raw = getattr(snap, "implied_volatility", None)

            def _opt_finite(val: Any) -> float | None:
                if val is None:
                    return None
                f = _safe_float(val, float("nan"))
                return f if math.isfinite(f) else None

            parsed[sym] = OptionQuote(
                symbol=sym,
                bid_price=_safe_float(getattr(q, "bid_price", 0.0), 0.0),
                ask_price=_safe_float(getattr(q, "ask_price", 0.0), 0.0),
                bid_size=_safe_int(getattr(q, "bid_size", 0), 0),
                ask_size=_safe_int(getattr(q, "ask_size", 0), 0),
                timestamp=getattr(q, "timestamp", None),
                delta=_opt_finite(delta_raw),
                gamma=_opt_finite(gamma_raw),
                theta=_opt_finite(theta_raw),
                implied_volatility=_opt_finite(iv_raw),
            )
        if not parsed:
            return await self.get_latest_quotes(symbols, deadline=deadline)
        return parsed

    def _quote_passes_liquidity(
        self,
        quote: OptionQuote,
        *,
        now_et: datetime | None = None,
    ) -> bool:
        opt_cfg = self.config.options
        if not quote.is_valid:
            return False
        if now_et is not None and quote.timestamp is not None:
            age_seconds = (to_et(now_et) - quote.timestamp).total_seconds()
            if age_seconds > opt_cfg.max_quote_age_seconds:
                return False
        if opt_cfg.target_delta is not None and quote.delta is not None:
            abs_delta = abs(quote.delta)
            if abs_delta < opt_cfg.min_delta or abs_delta > opt_cfg.max_delta:
                return False
        mid = quote.mid_price
        if mid < opt_cfg.min_option_price or mid > opt_cfg.max_option_price:
            return False
        if quote.spread > opt_cfg.max_bid_ask_spread_abs:
            return False
        if quote.spread_pct > opt_cfg.max_bid_ask_spread_pct:
            return False
        return True

    async def select_contract(
        self,
        contract_type: OptionSideType,
        spot_price: float,
        session_date: date,
        *,
        now_et: datetime | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> tuple[OptionContractCandidate, OptionQuote] | None:
        """Select the most suitable liquid option contract and fetch its live snapshot/quote."""
        if not self.cache_covers_spot(session_date, spot_price):
            await self.refresh_contract_cache(session_date, spot_price)

        opt_cfg = self.config.options
        effective_dte = opt_cfg.target_dte
        if (
            effective_dte == 0
            and opt_cfg.roll_to_1dte_after_et is not None
            and now_et is not None
            and to_et(now_et).timetz().replace(tzinfo=None) >= opt_cfg.roll_to_1dte_after_et
        ):
            effective_dte = 1

        ranked = self._filter_and_rank_candidates(
            self._cached_contracts,
            contract_type,
            spot_price,
            session_date,
            effective_dte=effective_dte,
        )
        if not ranked:
            logger.warning(
                "No %s %s option contracts matched DTE=%s / OI>=%d filters.",
                self.config.broker.symbol,
                contract_type.value,
                effective_dte,
                opt_cfg.min_open_interest,
            )
            return None

        top_candidates = ranked[: opt_cfg.quote_candidate_count]
        quotes = await self.get_option_snapshots([c.symbol for c in top_candidates])
        eval_now_et = to_et(clock()) if clock is not None else now_et

        passing: list[tuple[OptionContractCandidate, OptionQuote]] = []
        for candidate in top_candidates:
            quote = quotes.get(candidate.symbol)
            if quote is None:
                continue
            if self._quote_passes_liquidity(quote, now_et=eval_now_et):
                passing.append((candidate, quote))
            else:
                logger.debug(
                    "Candidate %s rejected on quote: bid=%.2f ask=%.2f spread=%.2f (%.2f%%) delta=%s",
                    candidate.symbol,
                    quote.bid_price,
                    quote.ask_price,
                    quote.spread,
                    quote.spread_pct * 100.0,
                    quote.delta,
                )

        if passing:
            target_delta = opt_cfg.target_delta
            if target_delta is not None:
                with_delta = [pair for pair in passing if pair[1].delta is not None]
                if with_delta:
                    with_delta.sort(
                        key=lambda pair: (
                            abs(abs(pair[1].delta or 0.0) - target_delta),
                            pair[1].spread_pct,
                            -pair[0].open_interest,
                        )
                    )
                    return with_delta[0]
            return passing[0]

        logger.warning("No candidate %s contracts passed bid-ask/delta/staleness thresholds.", contract_type.value)
        return None
