"""Options contract selection, daily caching, and limit-only execution via alpaca-py."""

from __future__ import annotations

import asyncio
from datetime import date, time
from typing import TYPE_CHECKING, Any

from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.trading.client import TradingClient

from .config import BotConfig
from .execution import (
    FlattenMixin,
    OrderLifecycleMixin,
    OrderReconcileMixin,
    OrdersMixin,
    SelectorMixin,
    TransportMixin,
    _AbortRequestedError,
    _SubmissionAbortedError,
    _TimeoutSession,
    _await_or_abort,
    _call_with_thread_timeout,
    _configure_sdk_client,
    ceil_to_tick,
    compute_limit_price,
    floor_to_tick,
    round_to_tick,
)
from .models import OptionContractCandidate

if TYPE_CHECKING:
    from .risk_manager import RiskManager


class OptionsExecutor(
    TransportMixin,
    SelectorMixin,
    OrdersMixin,
    OrderLifecycleMixin,
    FlattenMixin,
    OrderReconcileMixin,
):
    """Handles SPY option contract discovery, daily caching, and limit-order lifecycle."""

    def __init__(
        self,
        config: BotConfig,
        *,
        trading_client: TradingClient | None = None,
        option_data_client: OptionHistoricalDataClient | None = None,
        risk_manager: RiskManager | None = None,
    ) -> None:
        self.config = config
        self.risk_manager = risk_manager
        self._http_session = _TimeoutSession(config.options.http_timeout_seconds)

        api_key = config.broker.api_key_id.get_secret_value()
        secret_key = config.broker.api_secret_key.get_secret_value()

        if trading_client is not None:
            self.trading_client = trading_client
        else:
            self.trading_client = TradingClient(
                api_key=api_key,
                secret_key=secret_key,
                paper=config.broker.paper,
            )
            _configure_sdk_client(self.trading_client, self._http_session)

        if option_data_client is not None:
            self.option_data_client = option_data_client
        else:
            self.option_data_client = OptionHistoricalDataClient(
                api_key=api_key,
                secret_key=secret_key,
            )
            _configure_sdk_client(self.option_data_client, self._http_session)

        self._contract_cache_date: date | None = None
        self._cached_contracts: list[OptionContractCandidate] = []
        self._cache_strike_min: float | None = None
        self._cache_strike_max: float | None = None
        self._symbol_to_underlying: dict[str, str] = {}
        self._calendar_cache: dict[date, tuple[time, time] | None] = {}
        self._inflight_tasks: set[asyncio.Task[Any]] = set()
        self._inflight_meta: dict[asyncio.Task[Any], dict[str, Any]] = {}
        self._inflight_tokens: dict[asyncio.Task[Any], str] = {}
        self._unacknowledged_mutations: dict[str, dict[str, Any]] = {}
        self._known_order_ids: set[str] = set()
        self._known_client_order_ids: set[str] = set()
        self._broker_mutation_attempted: bool = False


__all__ = [
    "OptionsExecutor",
    "_AbortRequestedError",
    "_SubmissionAbortedError",
    "_TimeoutSession",
    "_await_or_abort",
    "_call_with_thread_timeout",
    "_configure_sdk_client",
    "ceil_to_tick",
    "compute_limit_price",
    "floor_to_tick",
    "round_to_tick",
]
