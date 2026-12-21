"""Validated Pydantic v2 configuration and environment loader."""

from __future__ import annotations

import os
from datetime import time
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from alpaca.data.enums import DataFeed
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


class _FiniteBaseModel(BaseModel):
    """Base Pydantic model rejecting non-finite floats (inf/nan)."""

    model_config = ConfigDict(allow_inf_nan=False)

_PACKAGE_DIR = Path(__file__).resolve().parent


class DataFeedChoice(str, Enum):
    """Supported Alpaca market data feeds for SPY 1m bars."""

    IEX = "IEX"
    SIP = "SIP"

    def to_alpaca_feed(self) -> DataFeed:
        """Map config enum to alpaca-py DataFeed."""
        return DataFeed.SIP if self is DataFeedChoice.SIP else DataFeed.IEX


class BrokerConfig(_FiniteBaseModel):
    """Alpaca broker credentials, trading mode, and feed configuration."""

    api_key_id: SecretStr = Field(default=SecretStr(""))
    api_secret_key: SecretStr = Field(default=SecretStr(""))
    paper: bool = Field(default=True)
    allow_live_trading: bool = Field(default=False)
    data_feed: DataFeedChoice = Field(default=DataFeedChoice.IEX)
    symbol: str = Field(default="SPY", min_length=1)
    exclusive_target_control: bool = Field(default=True)
    client_order_id_prefix: str = Field(default="t1m-", min_length=1)

    @field_validator("symbol")
    @classmethod
    def _normalize_symbol(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("data_feed", mode="before")
    @classmethod
    def _normalize_feed(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @model_validator(mode="after")
    def _guard_live_trading(self) -> BrokerConfig:
        if not self.paper and not self.allow_live_trading:
            raise ValueError(
                "Refusing live trading (PAPER=false) without explicit ALLOW_LIVE_TRADING=true."
            )
        return self

    def validate_credentials(self) -> None:
        """Ensure non-empty Alpaca credentials are present when connecting."""
        if not self.api_key_id.get_secret_value().strip():
            raise ValueError("Missing APCA_API_KEY_ID.")
        if not self.api_secret_key.get_secret_value().strip():
            raise ValueError("Missing APCA_API_SECRET_KEY.")


class SessionConfig(_FiniteBaseModel):
    """Regular trading session schedule and 0DTE flatten timing in ET."""

    timezone: str = Field(default="America/New_York")
    market_open: time = Field(default=time(9, 30))
    market_close: time = Field(default=time(16, 0))
    entry_cutoff_time: time = Field(default=time(15, 15))
    flatten_time: time = Field(default=time(15, 30))
    include_extended_hours: bool = Field(default=False)
    rolling_window_size: int = Field(default=390, ge=10, le=5000)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @model_validator(mode="after")
    def _validate_session_times(self) -> SessionConfig:
        if not (self.market_open < self.entry_cutoff_time <= self.flatten_time < self.market_close):
            raise ValueError(
                "Session times must satisfy market_open < entry_cutoff_time <= flatten_time < market_close."
            )
        return self

    def max_session_bars(self) -> int:
        """Return the maximum number of 1-minute bars fitting inside one session."""
        if self.include_extended_hours:
            return 1440
        open_min = (
            self.market_open.hour * 60
            + self.market_open.minute
            + (1 if (self.market_open.second > 0 or self.market_open.microsecond > 0) else 0)
        )
        close_min = (
            self.market_close.hour * 60
            + self.market_close.minute
            + (1 if (self.market_close.second > 0 or self.market_close.microsecond > 0) else 0)
        )
        return max(1, close_min - open_min)


class IndicatorConfig(_FiniteBaseModel):
    """Parameters for session-anchored VWAP bands and RVOL."""

    rvol_window: int = Field(default=20, ge=2, le=390)
    rvol_min_periods: int = Field(default=20, ge=1, le=389)
    band_multipliers: tuple[float, float] = Field(default=(1.0, 2.0))

    @model_validator(mode="after")
    def _validate_windows(self) -> IndicatorConfig:
        if self.rvol_min_periods > self.rvol_window:
            raise ValueError("rvol_min_periods cannot exceed rvol_window.")
        b1, b2 = self.band_multipliers
        if b1 <= 0 or b2 <= b1:
            raise ValueError("band_multipliers must be positive and strictly increasing (e.g., (1.0, 2.0)).")
        return self


class StrategyConfig(_FiniteBaseModel):
    """Thresholds for VWAP reclaim/rejection + RVOL spike strategy."""

    rvol_threshold: float = Field(default=1.5, gt=0.0)
    min_bars_since_open: int = Field(default=20, ge=1, le=390)
    stop_loss_band_sigma: float = Field(default=0.0, ge=0.0)
    take_profit_band_sigma: float = Field(default=2.0, gt=0.0)
    option_take_profit_pct: float = Field(default=0.25, gt=0.0)
    option_stop_loss_pct: float = Field(default=0.15, gt=0.0, lt=1.0)
    max_hold_minutes: int = Field(default=30, ge=1)
    allow_reclaim_long: bool = Field(default=True)
    allow_rejection_short: bool = Field(default=True)
    breakeven_trigger_pct: float = Field(default=0.12, ge=0.0)
    trailing_stop_activation_pct: float = Field(default=0.18, ge=0.0)
    trailing_stop_distance_pct: float = Field(default=0.08, gt=0.0, lt=1.0)
    rvol_mode: Literal["tod", "rolling"] = Field(default="tod")
    max_vwap_crosses_30m: int = Field(default=4, ge=0)
    require_htf_trend_alignment: bool = Field(default=True)
    vwap_stop_atr_buffer: float = Field(default=0.5, ge=0.0)
    macro_blackout_windows_et: tuple[tuple[time, time], ...] = Field(default=())
    macro_calendar_file: str | None = Field(default=None)

    @field_validator("rvol_mode", mode="before")
    @classmethod
    def _normalize_rvol_mode(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class OptionsExecutionConfig(_FiniteBaseModel):
    """Contract selection filters and limit-order execution parameters."""

    target_dte: Literal[0, 1] = Field(default=0)
    fallback_to_next_dte: bool = Field(default=True)
    strike_selection: Literal["ATM", "ITM_1"] = Field(default="ATM")
    min_open_interest: int = Field(default=500, ge=0)
    max_bid_ask_spread_pct: float = Field(default=0.05, gt=0.0, le=1.0)
    max_bid_ask_spread_abs: float = Field(default=0.10, gt=0.0)
    min_option_price: float = Field(default=0.20, gt=0.0)
    max_option_price: float = Field(default=25.0, gt=0.0)
    slippage_offset: float = Field(default=0.01, ge=0.0)
    order_timeout_seconds: float = Field(default=10.0, gt=0.0)
    max_order_replaces: int = Field(default=3, ge=0, le=20)
    poll_interval_seconds: float = Field(default=1.0, gt=0.0)
    http_timeout_seconds: float = Field(default=10.0, gt=0.0)
    cancel_confirm_timeout_seconds: float = Field(default=5.0, gt=0.0)
    strike_search_range_pct: float = Field(default=0.03, gt=0.0, le=0.25)
    quote_candidate_count: int = Field(default=5, ge=1, le=25)
    option_tick_size: float = Field(default=0.01, gt=0.0)
    target_delta: float | None = Field(default=0.50, gt=0.0, lt=1.0)
    min_delta: float = Field(default=0.35, gt=0.0, lt=1.0)
    max_delta: float = Field(default=0.65, gt=0.0, lt=1.0)
    max_quote_age_seconds: float = Field(default=10.0, gt=0.0)
    roll_to_1dte_after_et: time | None = Field(default=time(13, 30))

    @model_validator(mode="after")
    def _validate_prices(self) -> OptionsExecutionConfig:
        if self.min_option_price >= self.max_option_price:
            raise ValueError("min_option_price must be strictly less than max_option_price.")
        if self.min_delta > self.max_delta:
            raise ValueError("min_delta must be <= max_delta.")
        if self.target_delta is not None and not (self.min_delta <= self.target_delta <= self.max_delta):
            raise ValueError("target_delta must lie within [min_delta, max_delta].")
        return self


class RiskConfig(_FiniteBaseModel):
    """Hard daily loss, position sizing, cooldown, and API error guardrails."""

    max_daily_loss_usd: float = Field(default=300.0, gt=0.0, allow_inf_nan=False)
    max_position_size_usd: float = Field(default=1000.0, gt=0.0, allow_inf_nan=False)
    max_concurrent_positions: int = Field(default=1, ge=1, le=20)
    cooldown_after_stopout_seconds: int = Field(default=300, ge=0)
    max_consecutive_api_errors: int = Field(default=5, ge=1)
    rate_limit_max_retries: int = Field(default=4, ge=0, le=10)
    rate_limit_base_backoff_seconds: float = Field(default=1.0, gt=0.0, allow_inf_nan=False)
    state_file: str | None = Field(default=None)
    sizing_mode: Literal["notional", "risk_to_stop"] = Field(default="risk_to_stop")
    risk_per_trade_usd: float = Field(default=100.0, gt=0.0, allow_inf_nan=False)

    @field_validator("sizing_mode", mode="before")
    @classmethod
    def _normalize_sizing_mode(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class ReconnectConfig(_FiniteBaseModel):
    """Exponential backoff parameters for StockDataStream reconnection."""

    initial_delay_seconds: float = Field(default=1.0, gt=0.0)
    max_delay_seconds: float = Field(default=60.0, gt=0.0)
    backoff_multiplier: float = Field(default=2.0, ge=1.0)
    jitter_fraction: float = Field(default=0.2, ge=0.0, le=1.0)
    max_consecutive_failures: int = Field(default=10, ge=1)
    data_timeout_seconds: float | None = Field(default=90.0, gt=0.0)
    auth_timeout_seconds: float = Field(default=15.0, gt=0.0)
    closed_market_poll_seconds: float = Field(default=60.0, gt=0.0)

    @model_validator(mode="after")
    def _validate_delays(self) -> ReconnectConfig:
        if self.max_delay_seconds < self.initial_delay_seconds:
            raise ValueError("max_delay_seconds must be >= initial_delay_seconds.")
        return self


class LoggingConfig(_FiniteBaseModel):
    """Console and rotating file logger settings."""

    level: str = Field(default="INFO")
    log_file: str = Field(default="logs/trading_1m.log")
    max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    backup_count: int = Field(default=5, ge=1, le=50)

    @field_validator("level")
    @classmethod
    def _normalize_level(cls, value: str) -> str:
        upper = value.strip().upper()
        if upper not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(f"Invalid log level: {value!r}")
        return upper


class AlertConfig(_FiniteBaseModel):
    """Async webhook alerting configuration."""

    webhook_url: str | None = Field(default=None)
    min_level: Literal["INFO", "WARNING", "ERROR", "CRITICAL"] = Field(default="INFO")
    timeout_seconds: float = Field(default=3.0, gt=0.0, le=3.0)
    rate_limit_seconds: float = Field(default=5.0, ge=0.0)
    max_queue_size: int = Field(default=100, ge=1, le=10000)

    @field_validator("min_level", mode="before")
    @classmethod
    def _normalize_min_level(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value


class BotConfig(_FiniteBaseModel):
    """Top-level configuration bundle for the SPY 1m trading bot."""

    broker: BrokerConfig = Field(default_factory=BrokerConfig)
    session: SessionConfig = Field(default_factory=SessionConfig)
    indicators: IndicatorConfig = Field(default_factory=IndicatorConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    options: OptionsExecutionConfig = Field(default_factory=OptionsExecutionConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    reconnect: ReconnectConfig = Field(default_factory=ReconnectConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    alert: AlertConfig = Field(default_factory=AlertConfig)
    watchdog_interval_seconds: float = Field(default=5.0, gt=0.0)
    position_monitor_interval_seconds: float = Field(default=2.0, gt=0.0)
    journal_db_path: str | None = Field(default=None)
    health_file_path: str | None = Field(default=None)

    @model_validator(mode="after")
    def _validate_session_rvol(self) -> BotConfig:
        max_prior_bars = self.session.max_session_bars() - 1
        if self.indicators.rvol_min_periods > max_prior_bars:
            raise ValueError(
                f"rvol_min_periods ({self.indicators.rvol_min_periods}) cannot exceed "
                f"max prior bars in configured session ({max_prior_bars})."
            )
        return self


def _parse_bool(raw: str) -> bool:
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {raw!r}")


def _parse_time(raw: str) -> time:
    parts = raw.strip().split(":")
    if len(parts) not in {2, 3}:
        raise ValueError(f"Invalid HH:MM[:SS] time value: {raw!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    second = int(parts[2]) if len(parts) == 3 else 0
    return time(hour, minute, second)


def _parse_blackout_windows(raw: str | None) -> tuple[tuple[time, time], ...]:
    if raw is None or not raw.strip():
        return ()
    windows: list[tuple[time, time]] = []
    for item in raw.split(","):
        chunk = item.strip()
        if not chunk:
            continue
        if "-" not in chunk:
            raise ValueError(f"Invalid blackout window {chunk!r}; expected HH:MM-HH:MM")
        start_s, end_s = chunk.split("-", 1)
        start_t = _parse_time(start_s)
        end_t = _parse_time(end_s)
        if end_t < start_t:
            raise ValueError(f"Blackout window end {end_s!r} precedes start {start_s!r}")
        windows.append((start_t, end_t))
    return tuple(windows)


def load_config(
    env_file: str | Path | None = None,
    *,
    require_credentials: bool = True,
) -> BotConfig:
    """Load BotConfig from optional .env file and process environment variables.

    Process environment variables take precedence over entries in ``env_file``.
    """
    file_values: dict[str, str] = {}
    if env_file is not None:
        env_path = Path(env_file)
        if not env_path.is_file():
            raise FileNotFoundError(f"Configured env file does not exist: {env_path}")
        raw_map = dotenv_values(env_path)
        file_values = {k: v for k, v in raw_map.items() if v is not None}

    def get_env(key: str) -> str | None:
        if key in os.environ:
            return os.environ[key]
        return file_values.get(key)

    def opt_float(key: str, default: float) -> float:
        raw = get_env(key)
        return float(raw) if raw not in (None, "") else default

    def opt_int(key: str, default: int) -> int:
        raw = get_env(key)
        return int(raw) if raw not in (None, "") else default

    def opt_bool(key: str, default: bool) -> bool:
        raw = get_env(key)
        return _parse_bool(raw) if raw not in (None, "") else default

    def opt_str(key: str, default: str) -> str:
        raw = get_env(key)
        return raw.strip() if raw not in (None, "") else default

    def opt_time(key: str, default: time) -> time:
        raw = get_env(key)
        return _parse_time(raw) if raw not in (None, "") else default

    broker = BrokerConfig(
        api_key_id=SecretStr(opt_str("APCA_API_KEY_ID", "")),
        api_secret_key=SecretStr(opt_str("APCA_API_SECRET_KEY", "")),
        paper=opt_bool("PAPER", True),
        allow_live_trading=opt_bool("ALLOW_LIVE_TRADING", False),
        data_feed=opt_str("DATA_FEED", "IEX"),
        symbol=opt_str("SYMBOL", "SPY"),
        exclusive_target_control=opt_bool("EXCLUSIVE_TARGET_CONTROL", True),
        client_order_id_prefix=opt_str("CLIENT_ORDER_ID_PREFIX", "t1m-"),
    )
    if require_credentials:
        broker.validate_credentials()

    session = SessionConfig(
        market_open=opt_time("MARKET_OPEN_ET", time(9, 30)),
        market_close=opt_time("MARKET_CLOSE_ET", time(16, 0)),
        entry_cutoff_time=opt_time("ENTRY_CUTOFF_ET", time(15, 15)),
        flatten_time=opt_time("FLATTEN_TIME_ET", time(15, 30)),
        include_extended_hours=opt_bool("INCLUDE_EXTENDED_HOURS", False),
        rolling_window_size=opt_int("ROLLING_WINDOW_SIZE", 390),
    )

    indicators = IndicatorConfig(
        rvol_window=opt_int("RVOL_WINDOW", 20),
        rvol_min_periods=opt_int("RVOL_MIN_PERIODS", 20),
    )

    base_dir = Path(env_file).resolve().parent if env_file is not None else _PACKAGE_DIR

    def resolve_path(raw: str | None, default_rel: Path | None) -> str | None:
        if raw is None:
            return str(base_dir / default_rel) if default_rel is not None else None
        stripped = raw.strip()
        if stripped.lower() in {"", "none", "off"}:
            return None
        p = Path(stripped)
        return str(p if p.is_absolute() else (base_dir / p))

    strategy = StrategyConfig(
        rvol_threshold=opt_float("RVOL_THRESHOLD", 1.5),
        min_bars_since_open=opt_int("MIN_BARS_SINCE_OPEN", 20),
        stop_loss_band_sigma=opt_float("STOP_LOSS_BAND_SIGMA", 0.0),
        take_profit_band_sigma=opt_float("TAKE_PROFIT_BAND_SIGMA", 2.0),
        option_take_profit_pct=opt_float("OPTION_TAKE_PROFIT_PCT", 0.25),
        option_stop_loss_pct=opt_float("OPTION_STOP_LOSS_PCT", 0.15),
        max_hold_minutes=opt_int("MAX_HOLD_MINUTES", 30),
        allow_reclaim_long=opt_bool("ALLOW_RECLAIM_LONG", True),
        allow_rejection_short=opt_bool("ALLOW_REJECTION_SHORT", True),
        breakeven_trigger_pct=opt_float("BREAKEVEN_TRIGGER_PCT", 0.12),
        trailing_stop_activation_pct=opt_float("TRAILING_STOP_ACTIVATION_PCT", 0.18),
        trailing_stop_distance_pct=opt_float("TRAILING_STOP_DISTANCE_PCT", 0.08),
        rvol_mode=opt_str("RVOL_MODE", "tod"),  # type: ignore[arg-type]
        max_vwap_crosses_30m=opt_int("MAX_VWAP_CROSSES_30M", 4),
        require_htf_trend_alignment=opt_bool("REQUIRE_HTF_TREND_ALIGNMENT", True),
        vwap_stop_atr_buffer=opt_float("VWAP_STOP_ATR_BUFFER", 0.5),
        macro_blackout_windows_et=_parse_blackout_windows(get_env("MACRO_BLACKOUT_WINDOWS_ET")),
        macro_calendar_file=resolve_path(get_env("MACRO_CALENDAR_FILE"), None),
    )

    target_dte_raw = opt_int("TARGET_DTE", 0)
    if target_dte_raw not in (0, 1):
        raise ValueError(f"TARGET_DTE must be 0 or 1, got {target_dte_raw}.")
    strike_sel = opt_str("STRIKE_SELECTION", "ATM").upper()
    if strike_sel not in ("ATM", "ITM_1"):
        raise ValueError(f"STRIKE_SELECTION must be ATM or ITM_1, got {strike_sel!r}.")

    def opt_float_or_none(key: str, default: float | None) -> float | None:
        raw = get_env(key)
        if raw is None or raw == "":
            return default
        if raw.strip().lower() in {"none", "off", "null"}:
            return None
        return float(raw)

    def opt_time_or_none(key: str, default: time | None) -> time | None:
        raw = get_env(key)
        if raw is None or raw == "":
            return default
        if raw.strip().lower() in {"none", "off", "null"}:
            return None
        return _parse_time(raw)

    options = OptionsExecutionConfig(
        target_dte=target_dte_raw,  # type: ignore[arg-type]
        fallback_to_next_dte=opt_bool("FALLBACK_TO_NEXT_DTE", True),
        strike_selection=strike_sel,  # type: ignore[arg-type]
        min_open_interest=opt_int("MIN_OPEN_INTEREST", 500),
        max_bid_ask_spread_pct=opt_float("MAX_BID_ASK_SPREAD_PCT", 0.05),
        max_bid_ask_spread_abs=opt_float("MAX_BID_ASK_SPREAD_ABS", 0.10),
        min_option_price=opt_float("MIN_OPTION_PRICE", 0.20),
        max_option_price=opt_float("MAX_OPTION_PRICE", 25.0),
        slippage_offset=opt_float("SLIPPAGE_OFFSET", 0.01),
        order_timeout_seconds=opt_float("ORDER_TIMEOUT_SECONDS", 10.0),
        max_order_replaces=opt_int("MAX_ORDER_REPLACES", 3),
        poll_interval_seconds=opt_float("ORDER_POLL_INTERVAL_SECONDS", 1.0),
        http_timeout_seconds=opt_float("HTTP_TIMEOUT_SECONDS", 10.0),
        cancel_confirm_timeout_seconds=opt_float("CANCEL_CONFIRM_TIMEOUT_SECONDS", 5.0),
        target_delta=opt_float_or_none("TARGET_DELTA", 0.50),
        min_delta=opt_float("MIN_DELTA", 0.35),
        max_delta=opt_float("MAX_DELTA", 0.65),
        max_quote_age_seconds=opt_float("MAX_QUOTE_AGE_SECONDS", 10.0),
        roll_to_1dte_after_et=opt_time_or_none("ROLL_TO_1DTE_AFTER_ET", time(13, 30)),
    )

    raw_state_file = get_env("RISK_STATE_FILE")
    state_file = resolve_path(raw_state_file, Path("state") / "risk_state.json")
    risk = RiskConfig(
        max_daily_loss_usd=opt_float("MAX_DAILY_LOSS_USD", 300.0),
        max_position_size_usd=opt_float("MAX_POSITION_SIZE_USD", 1000.0),
        max_concurrent_positions=opt_int("MAX_CONCURRENT_POSITIONS", 1),
        cooldown_after_stopout_seconds=opt_int("COOLDOWN_AFTER_STOPOUT_SECONDS", 300),
        max_consecutive_api_errors=opt_int("MAX_CONSECUTIVE_API_ERRORS", 5),
        state_file=state_file,
        sizing_mode=opt_str("SIZING_MODE", "risk_to_stop"),  # type: ignore[arg-type]
        risk_per_trade_usd=opt_float("RISK_PER_TRADE_USD", 100.0),
    )

    reconnect = ReconnectConfig(
        data_timeout_seconds=opt_float_or_none("DATA_TIMEOUT_SECONDS", 90.0),
        auth_timeout_seconds=opt_float("AUTH_TIMEOUT_SECONDS", 15.0),
    )

    raw_log_file = get_env("LOG_FILE")
    resolved_log_file = resolve_path(raw_log_file, Path("logs") / "trading_1m.log") or str(
        base_dir / "logs" / "trading_1m.log"
    )
    logging_cfg = LoggingConfig(
        level=opt_str("LOG_LEVEL", "INFO"),
        log_file=resolved_log_file,
    )
    journal_db_path = resolve_path(get_env("JOURNAL_DB_PATH"), Path("state") / "trades.db")
    health_file_path = resolve_path(get_env("HEALTH_FILE_PATH"), Path("state") / "health.json")
    raw_webhook = get_env("ALERT_WEBHOOK_URL")
    webhook_url = raw_webhook.strip() if raw_webhook and raw_webhook.strip() else None
    alert_cfg = AlertConfig(
        webhook_url=webhook_url,
        min_level=opt_str("ALERT_MIN_LEVEL", "INFO"),  # type: ignore[arg-type]
        timeout_seconds=min(3.0, opt_float("ALERT_TIMEOUT_SECONDS", 3.0)),
        rate_limit_seconds=opt_float("ALERT_RATE_LIMIT_SECONDS", 5.0),
    )

    return BotConfig(
        broker=broker,
        session=session,
        indicators=indicators,
        strategy=strategy,
        options=options,
        risk=risk,
        reconnect=reconnect,
        logging=logging_cfg,
        alert=alert_cfg,
        watchdog_interval_seconds=opt_float("WATCHDOG_INTERVAL_SECONDS", 5.0),
        position_monitor_interval_seconds=opt_float("POSITION_MONITOR_INTERVAL_SECONDS", 2.0),
        journal_db_path=journal_db_path,
        health_file_path=health_file_path,
    )
