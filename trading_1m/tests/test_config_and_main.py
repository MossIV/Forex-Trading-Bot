"""Unit tests for config loading/validation and end-to-end TradingBot orchestration."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from alpaca.trading.enums import AssetClass, ContractType, OrderSide, OrderStatus
from pydantic import ValidationError

from trading_1m.config import BrokerConfig, DataFeedChoice, RiskConfig, load_config
from trading_1m.main import TradingBot, setup_logging
from trading_1m.models import ManagedPosition, OptionSideType
from trading_1m.options_executor import OptionsExecutor
from trading_1m.risk_manager import RiskManager

from conftest import make_bar, make_et_dt


def test_config_live_trading_guard_and_secret_masking(tmp_path, monkeypatch) -> None:
    with pytest.raises(ValidationError, match="ALLOW_LIVE_TRADING"):
        BrokerConfig(paper=False, allow_live_trading=False)

    cfg_ok = BrokerConfig(
        api_key_id="my-secret-key-id",
        api_secret_key="my-secret-value",
        paper=False,
        allow_live_trading=True,
        data_feed="sip",
    )
    assert cfg_ok.data_feed is DataFeedChoice.SIP
    assert "my-secret-value" not in repr(cfg_ok)
    assert "my-secret-key-id" not in repr(cfg_ok)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "APCA_API_KEY_ID=file-key\nAPCA_API_SECRET_KEY=file-secret\nDATA_FEED=SIP\nMAX_DAILY_LOSS_USD=450\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("APCA_API_KEY_ID", "env-override-key")
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    for var in ("DATA_FEED", "MAX_DAILY_LOSS_USD", "RISK_STATE_FILE", "LOG_FILE", "PAPER", "ALLOW_LIVE_TRADING"):
        monkeypatch.delenv(var, raising=False)

    loaded = load_config(env_file, require_credentials=True)
    assert loaded.broker.api_key_id.get_secret_value() == "env-override-key"
    assert loaded.broker.api_secret_key.get_secret_value() == "file-secret"
    assert loaded.broker.data_feed is DataFeedChoice.SIP
    assert loaded.risk.max_daily_loss_usd == pytest.approx(450.0)
    assert loaded.risk.state_file == str(tmp_path / "state" / "risk_state.json")
    assert loaded.logging.log_file == str(tmp_path / "logs" / "trading_1m.log")

    # Without env_file, defaults resolve inside trading_1m/ package directory regardless of CWD
    default_cfg = load_config(None, require_credentials=False)
    assert default_cfg.risk.state_file is not None and "trading_1m" in default_cfg.risk.state_file
    assert "trading_1m" in default_cfg.logging.log_file


@pytest.mark.asyncio
async def test_trading_bot_end_to_end_entry_exit_and_watchdog_flatten(bot_config) -> None:
    bot_config.indicators.rvol_window = 5
    bot_config.indicators.rvol_min_periods = 5
    bot_config.strategy.min_bars_since_open = 5
    bot_config.strategy.rvol_threshold = 1.5
    bot_config.strategy.option_take_profit_pct = 0.25
    bot_config.risk.sizing_mode = "notional"

    contracts = [
        SimpleNamespace(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            type=ContractType.CALL,
            strike_price=500.0,
            expiration_date=date(2026, 5, 11),
            open_interest="2000",
            tradable=True,
        )
    ]

    class _MockTrading:
        def __init__(self) -> None:
            self.orders = []
            self.cancel_all_calls = 0

        def get_calendar(self, _req):
            return [
                SimpleNamespace(
                    date=date(2026, 5, 11),
                    open=make_et_dt(2026, 5, 11, 9, 30),
                    close=make_et_dt(2026, 5, 11, 16, 0),
                )
            ]

        def get_option_contracts(self, _req):
            return SimpleNamespace(option_contracts=contracts, next_page_token=None)

        def submit_order(self, req):
            self.orders.append(req)
            oid = f"ord-{len(self.orders)}"
            return SimpleNamespace(id=oid, status=OrderStatus.FILLED, filled_qty=str(req.qty), filled_avg_price="2.00")

        def get_order_by_id(self, order_id: str):
            idx = int(order_id.split("-")[1]) - 1
            req = self.orders[idx]
            fill_px = "2.00" if idx == 0 else "2.60"
            return SimpleNamespace(
                id=order_id,
                status=OrderStatus.FILLED,
                filled_qty=str(req.qty),
                filled_avg_price=fill_px,
            )

        def cancel_orders(self):
            self.cancel_all_calls += 1
            return []

        def get_orders(self, _req=None):
            return []

        def get_all_positions(self):
            return []

    class _MockOptData:
        def __init__(self) -> None:
            self.bid = 1.98
            self.ask = 2.02

        def get_option_latest_quote(self, req):
            return {
                sym: SimpleNamespace(
                    bid_price=self.bid,
                    ask_price=self.ask,
                    bid_size=10,
                    ask_size=10,
                    timestamp=None,
                )
                for sym in req.symbol_or_symbols
            }

    trading = _MockTrading()
    opt_data = _MockOptData()
    rm = RiskManager(bot_config.risk, bot_config.session)
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=opt_data,
        risk_manager=rm,
    )

    class _NoopStream:
        async def run(self, shutdown_event: asyncio.Event) -> None:
            await shutdown_event.wait()

    import logging

    pkg_logger = logging.getLogger("trading_1m")
    prev_handlers = list(pkg_logger.handlers)
    prev_level = pkg_logger.level
    prev_propagate = pkg_logger.propagate
    setup_logging(bot_config.logging)
    added_handlers = [h for h in pkg_logger.handlers if h not in prev_handlers]
    try:
        current_clock = [make_et_dt(2026, 5, 11, 9, 30)]
        bot = TradingBot(
            bot_config,
            dry_run=False,
            risk_manager=rm,
            executor=executor,
            data_stream=_NoopStream(),  # type: ignore[arg-type]
            clock=lambda: current_clock[0],
        )

        # 1. Warmup 5 bars below VWAP (with realistic dispersion so 2-sigma band is meaningful)
        for i in range(5):
            current_clock[0] = make_et_dt(2026, 5, 11, 9, 30 + i, 59)
            await bot.handle_bar(
                make_bar(
                    make_et_dt(2026, 5, 11, 9, 30 + i),
                    open_=499.4,
                    high=499.7,
                    low=499.2,
                    close=499.5,
                    volume=1000.0,
                    vwap=500.0 + (0.4 if i % 2 == 0 else -0.4),
                )
            )
        assert len(rm.open_positions) == 0

        # 2. Bar 6: VWAP reclaim with 2.0x RVOL -> BUY_CALL entry
        current_clock[0] = make_et_dt(2026, 5, 11, 9, 36, 1)
        await bot.handle_bar(
            make_bar(
                make_et_dt(2026, 5, 11, 9, 35),
                open_=499.6,
                high=500.8,
                low=499.5,
                close=500.6,
                volume=2000.0,
                vwap=500.1,
            )
        )
        assert len(rm.open_positions) == 1
        pos = next(iter(rm.open_positions.values()))
        assert pos.symbol == "SPY260511C00500000"
        assert pos.contract_type is OptionSideType.CALL
        assert pos.qty == 4  # $1000 / ($2.01 * 100) = 4

        # 3. Option quote rallies +30% -> next bar triggers option take-profit EXIT
        opt_data.bid = 2.58
        opt_data.ask = 2.62
        current_clock[0] = make_et_dt(2026, 5, 11, 9, 37, 1)
        await bot.handle_bar(
            make_bar(
                make_et_dt(2026, 5, 11, 9, 36),
                open_=500.6,
                high=501.0,
                low=500.5,
                close=500.9,
                volume=1200.0,
                vwap=500.2,
            )
        )
        assert len(rm.open_positions) == 0
        assert rm.realized_pnl_usd == pytest.approx((2.60 - 2.00) * 4 * 100.0)

        # 4. Watchdog tick at 15:30 ET triggers flatten even with no incoming bar
        await bot.watchdog_tick(now_et=make_et_dt(2026, 5, 11, 15, 30))
        assert rm.flattened_today is True
        assert trading.cancel_all_calls == 0
    finally:
        for h in added_handlers:
            try:
                h.close()
            except Exception:
                pass
        pkg_logger.handlers = prev_handlers
        pkg_logger.setLevel(prev_level)
        pkg_logger.propagate = prev_propagate


@pytest.mark.asyncio
async def test_trading_bot_run_graceful_shutdown_cancels_orders(bot_config) -> None:
    bot_config.watchdog_interval_seconds = 0.02

    class _MockTrading:
        def __init__(self) -> None:
            self.cancel_all_calls = 0
            self.canceled_ids = []
            self.open_polls = 0

        def cancel_orders(self):
            self.cancel_all_calls += 1
            return []

        def cancel_order_by_id(self, oid: str):
            self.canceled_ids.append(oid)

        def get_orders(self, _req=None):
            self.open_polls += 1
            if self.open_polls == 1:
                return [SimpleNamespace(id="opt-shut-1", symbol="SPY260511C00500000", asset_class="us_option")]
            return []

        def get_all_positions(self):
            return []

    class _MockStream:
        def __init__(self) -> None:
            self.stopped = False

        async def run(self, shutdown_event: asyncio.Event) -> None:
            await shutdown_event.wait()
            self.stopped = True

    class _MockStockData:
        def get_stock_bars(self, _req):
            return SimpleNamespace(data={"SPY": []})

    trading = _MockTrading()
    stream = _MockStream()
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
    )
    bot = TradingBot(
        bot_config,
        dry_run=False,
        executor=executor,
        data_stream=stream,  # type: ignore[arg-type]
        stock_data_client=_MockStockData(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0),
    )

    shutdown = asyncio.Event()

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        shutdown.set()

    await asyncio.gather(bot.run(shutdown), stop_soon())
    assert stream.stopped is True
    assert trading.canceled_ids == ["opt-shut-1"]
    assert trading.cancel_all_calls == 0


@pytest.mark.asyncio
async def test_mid_session_startup_seeds_indicators_and_restores_broker_positions(bot_config) -> None:
    hist_bars = [
        SimpleNamespace(
            symbol="SPY",
            timestamp=make_et_dt(2026, 5, 11, 9, 30 + i),
            open=500.0,
            high=501.0,
            low=499.5,
            close=500.5,
            volume=1000,
            vwap=500.0 + i * 0.1,
            trade_count=10,
        )
        for i in range(5)
    ]

    class _MockStockData:
        def get_stock_bars(self, _req):
            return SimpleNamespace(data={"SPY": hist_bars})

    class _MockTrading:
        def __init__(self) -> None:
            self.submitted = []

        def get_all_positions(self):
            return [
                SimpleNamespace(
                    symbol="SPY260511C00500000",
                    qty="2",
                    avg_entry_price="2.10",
                    current_price="2.30",
                    asset_class="us_option",
                    underlying_symbol="SPY",
                )
            ]

        def cancel_orders(self):
            return []

        def get_orders(self, _req=None):
            return []

        def submit_order(self, req):
            self.submitted.append(req)
            raise AssertionError("Historical backfill must not submit orders!")

    trading = _MockTrading()
    rm = RiskManager(bot_config.risk, bot_config.session)
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm,
    )
    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=executor,
        stock_data_client=_MockStockData(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 9, 35),
    )

    seeded = await bot.seed_session_indicators()
    assert seeded == 5
    assert bot.indicators.session_date == date(2026, 5, 11)
    assert len(bot.data_stream.bars) == 5
    assert trading.submitted == []

    await bot.reconcile_broker_positions()
    assert "SPY260511C00500000" in rm.open_positions
    restored = rm.open_positions["SPY260511C00500000"]
    assert restored.qty == 2
    assert restored.entry_price == pytest.approx(2.10)
    assert restored.contract_type is OptionSideType.CALL

    # Starting right at 09:30 ET preserves empty indicator engine
    bot_open = TradingBot(
        bot_config,
        dry_run=True,
        stock_data_client=_MockStockData(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 9, 30),
    )
    assert await bot_open.seed_session_indicators() == 0
    assert bot_open.indicators.session_date is None


@pytest.mark.asyncio
async def test_1530_flatten_runs_before_contract_discovery_and_without_429_blocking(bot_config) -> None:
    class _CountingTrading:
        def __init__(self) -> None:
            self.contract_calls = 0
            self.cancel_calls = 0
            self.open_polls = 0

        def get_calendar(self, _req):
            return [
                SimpleNamespace(
                    date=date(2026, 5, 11),
                    open=make_et_dt(2026, 5, 11, 9, 30),
                    close=make_et_dt(2026, 5, 11, 16, 0),
                )
            ]

        def get_option_contracts(self, _req):
            self.contract_calls += 1
            return SimpleNamespace(option_contracts=[], next_page_token=None)

        def cancel_order_by_id(self, _oid: str):
            self.cancel_calls += 1

        def get_orders(self, _req=None):
            self.open_polls += 1
            if self.open_polls == 1:
                return [SimpleNamespace(id="opt-1530", symbol="SPY260511C00500000", asset_class="us_option")]
            return []

        def get_all_positions(self):
            return []

    trading = _CountingTrading()
    rm = RiskManager(bot_config.risk, bot_config.session)
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm,
    )
    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=executor,
        clock=lambda: make_et_dt(2026, 5, 11, 15, 30, 1),
    )

    await bot.handle_bar(make_bar(make_et_dt(2026, 5, 11, 15, 30), close=500.0))
    assert rm.flattened_today is True
    assert trading.cancel_calls == 1
    assert trading.contract_calls == 0


@pytest.mark.asyncio
async def test_shutdown_reconciles_interrupted_live_entry_position(bot_config, tmp_path) -> None:
    bot_config.risk.state_file = str(tmp_path / "risk_state.json")

    class _InterruptedTrading:
        def __init__(self) -> None:
            self.positions_after_cancel = [
                SimpleNamespace(
                    symbol="SPY260511C00500000",
                    qty="2",
                    avg_entry_price="2.00",
                    current_price="2.05",
                    asset_class="us_option",
                    underlying_symbol="SPY",
                )
            ]

        def cancel_orders(self):
            return [SimpleNamespace(id="ord-1", status=422)]  # already filled

        def get_orders(self, _req=None):
            return []

        def get_all_positions(self):
            return self.positions_after_cancel

    class _MockStream:
        async def run(self, shutdown_event: asyncio.Event) -> None:
            await shutdown_event.wait()

    class _MockStockData:
        def get_stock_bars(self, _req):
            return SimpleNamespace(data={"SPY": []})

    rm = RiskManager(bot_config.risk, bot_config.session)
    trading = _InterruptedTrading()
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm,
    )
    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=executor,
        data_stream=_MockStream(),  # type: ignore[arg-type]
        stock_data_client=_MockStockData(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 9, 30),
    )

    shutdown = asyncio.Event()

    async def stop_now() -> None:
        await asyncio.sleep(0.02)
        shutdown.set()

    await asyncio.gather(bot.run(shutdown), stop_now())
    assert "SPY260511C00500000" in rm.open_positions
    assert rm.open_positions["SPY260511C00500000"].qty == 2


@pytest.mark.asyncio
async def test_kill_switch_still_allows_exits_and_unrealized_daily_loss_exits_position(bot_config) -> None:
    bot_config.risk.max_daily_loss_usd = 100.0
    bot_config.strategy.option_stop_loss_pct = 0.50  # higher than daily loss trigger

    class _ExitTrading:
        def __init__(self) -> None:
            self.orders = []

        def submit_order(self, req):
            self.orders.append(req)
            return SimpleNamespace(id="exit-1", status=OrderStatus.FILLED, filled_qty=str(req.qty), filled_avg_price="1.40")

        def get_order_by_id(self, order_id: str):
            return SimpleNamespace(id=order_id, status=OrderStatus.FILLED, filled_qty="2", filled_avg_price="1.40")

    class _QuoteData:
        def __init__(self, bid: float, ask: float) -> None:
            self.bid = bid
            self.ask = ask

        def get_option_latest_quote(self, req):
            return {
                sym: SimpleNamespace(
                    bid_price=self.bid,
                    ask_price=self.ask,
                    bid_size=10,
                    ask_size=10,
                    timestamp=None,
                )
                for sym in req.symbol_or_symbols
            }

    from trading_1m.models import ManagedPosition

    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    rm.trigger_kill_switch("simulated API degradation")
    rm.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=2,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
            current_price=2.00,
        )
    )
    trading = _ExitTrading()
    # Quote drops to $1.40 -> unrealized PnL = -$120 <= -$100 daily loss limit
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=_QuoteData(1.38, 1.42),  # type: ignore[arg-type]
        risk_manager=rm,
    )
    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=executor,
        clock=lambda: make_et_dt(2026, 5, 11, 10, 5),
    )
    await bot.handle_bar(make_bar(make_et_dt(2026, 5, 11, 10, 5), close=500.0))

    assert len(trading.orders) == 1
    assert len(rm.open_positions) == 0
    assert rm.realized_pnl_usd == pytest.approx(-120.0)


@pytest.mark.asyncio
async def test_reconcile_prunes_externally_closed_and_restores_persisted_entry_time(bot_config, tmp_path) -> None:
    bot_config.risk.state_file = str(tmp_path / "risk_state.json")
    from trading_1m.models import ManagedPosition

    orig_entry = make_et_dt(2026, 5, 11, 9, 45)
    rm1 = RiskManager(bot_config.risk, bot_config.session)
    rm1.reset_session(date(2026, 5, 11))
    rm1.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=orig_entry,
        )
    )
    rm1.record_position_opened(
        ManagedPosition(
            symbol="SPY260511P00495000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.PUT,
            qty=1,
            entry_price=1.80,
            entry_time=orig_entry,
        )
    )

    # Simulate restart: only CALL remains at broker; PUT was externally closed.
    rm2 = RiskManager(bot_config.risk, bot_config.session)
    rm2.record_position_opened(
        ManagedPosition(
            symbol="SPY260511P00495000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.PUT,
            qty=1,
            entry_price=1.80,
            entry_time=orig_entry,
        )
    )

    class _BrokerTrading:
        def get_all_positions(self):
            return [
                SimpleNamespace(
                    symbol="SPY260511C00500000",
                    qty="1",
                    avg_entry_price="2.00",
                    current_price="2.10",
                    asset_class="us_option",
                    underlying_symbol="SPY",
                )
            ]

    executor = OptionsExecutor(
        bot_config,
        trading_client=_BrokerTrading(),  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm2,
    )
    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm2,
        executor=executor,
        clock=lambda: make_et_dt(2026, 5, 11, 10, 10),
    )
    await bot.reconcile_broker_positions()

    assert "SPY260511P00495000" not in rm2.open_positions
    assert "SPY260511C00500000" in rm2.open_positions
    assert rm2.open_positions["SPY260511C00500000"].entry_time == orig_entry


@pytest.mark.asyncio
async def test_seed_session_indicators_excludes_forming_minute_and_after_hours(bot_config) -> None:
    captured_reqs = []

    class _CaptureStockData:
        def get_stock_bars(self, req):
            captured_reqs.append(req)
            return SimpleNamespace(data={"SPY": []})

    bot_mid = TradingBot(
        bot_config,
        dry_run=True,
        stock_data_client=_CaptureStockData(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0, 15),
    )
    await bot_mid.seed_session_indicators()
    assert len(captured_reqs) == 1
    assert captured_reqs[0].end.replace(tzinfo=timezone.utc) < make_et_dt(2026, 5, 11, 10, 0, 0)

    bot_after = TradingBot(
        bot_config,
        dry_run=True,
        stock_data_client=_CaptureStockData(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 16, 5, 0),
    )
    assert await bot_after.seed_session_indicators() == 0
    assert len(captured_reqs) == 1


@pytest.mark.asyncio
async def test_multi_position_exits_and_mid_entry_cancellation_on_shutdown(bot_config) -> None:
    bot_config.risk.max_concurrent_positions = 2
    bot_config.strategy.option_take_profit_pct = 0.20

    # Part A: 2 open positions evaluated independently on the same bar
    from trading_1m.models import ManagedPosition

    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    rm.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 9, 40),
        )
    )
    rm.record_position_opened(
        ManagedPosition(
            symbol="SPY260511P00495000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.PUT,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 9, 40),
        )
    )

    class _MultiExitTrading:
        def __init__(self) -> None:
            self.submitted = []

        def submit_order(self, req):
            self.submitted.append(req)
            return SimpleNamespace(id=f"ex-{len(self.submitted)}", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.50")

        def get_order_by_id(self, oid: str):
            return SimpleNamespace(id=oid, status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.50")

    class _MultiQuoteData:
        def get_option_latest_quote(self, req):
            sym = req.symbol_or_symbols[0]
            # CALL hits +25% TP, PUT stays flat
            px = (2.48, 2.52) if "C00500" in sym else (1.98, 2.02)
            return {sym: SimpleNamespace(bid_price=px[0], ask_price=px[1], bid_size=10, ask_size=10, timestamp=None)}

    trading_multi = _MultiExitTrading()
    exec_multi = OptionsExecutor(
        bot_config,
        trading_client=trading_multi,  # type: ignore[arg-type]
        option_data_client=_MultiQuoteData(),  # type: ignore[arg-type]
        risk_manager=rm,
    )
    bot_multi = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=exec_multi,
        clock=lambda: make_et_dt(2026, 5, 11, 9, 45),
    )
    await bot_multi.handle_bar(make_bar(make_et_dt(2026, 5, 11, 9, 45), close=500.0))
    assert [r.symbol for r in trading_multi.submitted] == ["SPY260511C00500000"]
    assert list(rm.open_positions.keys()) == ["SPY260511P00495000"]

    # Part B: Task cancelled mid-execute_limit_order (synchronized via polling_started event)
    loop = asyncio.get_running_loop()
    polling_started = asyncio.Event()

    class _SlowFillTrading:
        def __init__(self) -> None:
            self.filled_at_broker = False

        def submit_order(self, _req):
            self.filled_at_broker = True
            return SimpleNamespace(id="ord-inflight", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None)

        def get_order_by_id(self, oid: str):
            loop.call_soon_threadsafe(polling_started.set)
            return SimpleNamespace(id=oid, status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None)

        def cancel_orders(self):
            return [SimpleNamespace(id="ord-inflight", status=422)]

        def get_orders(self, _req=None):
            return []

        def get_all_positions(self):
            if self.filled_at_broker:
                return [
                    SimpleNamespace(
                        symbol="SPY260511C00501000",
                        qty="2",
                        avg_entry_price="2.00",
                        current_price="2.02",
                        asset_class="us_option",
                        underlying_symbol="SPY",
                    )
                ]
            return []

    rm_int = RiskManager(bot_config.risk, bot_config.session)
    trading_int = _SlowFillTrading()
    exec_int = OptionsExecutor(
        bot_config,
        trading_client=trading_int,  # type: ignore[arg-type]
        option_data_client=_MultiQuoteData(),  # type: ignore[arg-type]
        risk_manager=rm_int,
    )

    class _CancelMidOrderStream:
        def __init__(self, target_bot: TradingBot) -> None:
            self.target_bot = target_bot

        async def run(self, _shutdown_event: asyncio.Event) -> None:
            await self.target_bot.executor.execute_limit_order(
                symbol="SPY260511C00501000",
                qty=2,
                side=OrderSide.BUY,
            )

    bot_int = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_int,
        executor=exec_int,
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 9, 30),
    )
    bot_int.data_stream = _CancelMidOrderStream(bot_int)  # type: ignore[assignment]
    bot_int.config.options.order_timeout_seconds = 5.0

    run_task = asyncio.create_task(bot_int.run(asyncio.Event()))
    await asyncio.wait_for(polling_started.wait(), timeout=2.0)
    run_task.cancel()
    await run_task
    assert "SPY260511C00501000" in rm_int.open_positions


@pytest.mark.asyncio
async def test_live_clock_cutoff_filled_at_merge_dry_run_isolation_and_fatal_stream(bot_config, tmp_path) -> None:
    bot_config.indicators.rvol_window = 5
    bot_config.indicators.rvol_min_periods = 5
    bot_config.strategy.min_bars_since_open = 5
    bot_config.strategy.rvol_threshold = 1.5
    bot_config.risk.max_concurrent_positions = 2
    bot_config.risk.state_file = str(tmp_path / "live_state.json")

    # 1. Dry-run at 15:30 ET must NOT write flattened_today to the live state file
    bot_dry = TradingBot(bot_config, dry_run=True, clock=lambda: make_et_dt(2026, 5, 11, 15, 30))
    await bot_dry.watchdog_tick(now_et=make_et_dt(2026, 5, 11, 15, 30))
    assert bot_dry.risk_manager.flattened_today is True
    assert not (tmp_path / "live_state.json").exists()

    # 2. Live clock >= 15:15 ET blocks 15:14 bar entry cutoff
    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    bot_cutoff = TradingBot(
        bot_config,
        dry_run=True,
        risk_manager=rm,
        clock=lambda: make_et_dt(2026, 5, 11, 15, 15, 5),
    )
    for i in range(5):
        await bot_cutoff.handle_bar(
            make_bar(
                make_et_dt(2026, 5, 11, 15, 9 + i),
                open_=499.4,
                high=499.7,
                low=499.2,
                close=499.5,
                volume=1000.0,
                vwap=500.0 + (0.4 if i % 2 == 0 else -0.4),
            )
        )
    await bot_cutoff.handle_bar(
        make_bar(
            make_et_dt(2026, 5, 11, 15, 14),
            open_=499.6,
            high=500.8,
            low=499.5,
            close=500.6,
            volume=2500.0,
            vwap=500.1,
        )
    )
    assert len(rm.open_positions) == 0

    # 3. Spot moving outside cached strike window refreshes contract cache; broker filled_at sets entry_time;
    #    second entry in same contract merges qty & weighted-average basis rather than overwriting.
    fill_t1 = make_et_dt(2026, 5, 11, 9, 36, 12)
    fill_t2 = make_et_dt(2026, 5, 11, 9, 38, 15)

    class _ContractRefreshTrading:
        def __init__(self) -> None:
            self.contract_queries = 0
            self.orders = []

        def get_calendar(self, _req):
            return [
                SimpleNamespace(
                    date=date(2026, 5, 11),
                    open=make_et_dt(2026, 5, 11, 9, 30),
                    close=make_et_dt(2026, 5, 11, 16, 0),
                )
            ]

        def get_option_contracts(self, _req):
            self.contract_queries += 1
            strike = 500.0 if self.contract_queries == 1 else 520.0
            return SimpleNamespace(
                option_contracts=[
                    SimpleNamespace(
                        symbol="SPY260511C00500000",
                        underlying_symbol="SPY",
                        type=ContractType.CALL,
                        strike_price=strike,
                        expiration_date=date(2026, 5, 11),
                        open_interest="2000",
                        tradable=True,
                    )
                ],
                next_page_token=None,
            )

        def submit_order(self, req):
            self.orders.append(req)
            oid = f"ord-{len(self.orders)}"
            ft = fill_t1 if len(self.orders) == 1 else fill_t2
            px = "2.00" if len(self.orders) == 1 else "2.20"
            return SimpleNamespace(id=oid, status=OrderStatus.FILLED, filled_qty="2", filled_avg_price=px, filled_at=ft)

        def get_order_by_id(self, oid: str):
            idx = int(oid.split("-")[1]) - 1
            ft = fill_t1 if idx == 0 else fill_t2
            px = "2.00" if idx == 0 else "2.20"
            return SimpleNamespace(id=oid, status=OrderStatus.FILLED, filled_qty="2", filled_avg_price=px, filled_at=ft)

    class _QuoteData:
        def get_option_latest_quote(self, req):
            return {
                sym: SimpleNamespace(bid_price=1.98, ask_price=2.02, bid_size=10, ask_size=10, timestamp=None)
                for sym in req.symbol_or_symbols
            }

    tr = _ContractRefreshTrading()
    rm_merge = RiskManager(bot_config.risk, bot_config.session)
    exec_merge = OptionsExecutor(
        bot_config,
        trading_client=tr,  # type: ignore[arg-type]
        option_data_client=_QuoteData(),  # type: ignore[arg-type]
        risk_manager=rm_merge,
    )
    bot_merge = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_merge,
        executor=exec_merge,
        clock=lambda: make_et_dt(2026, 5, 11, 9, 36),
    )
    await exec_merge.refresh_contract_cache(date(2026, 5, 11), 500.0)
    assert exec_merge.cache_covers_spot(date(2026, 5, 11), 500.0) is True
    assert exec_merge.cache_covers_spot(date(2026, 5, 11), 520.0) is False  # outside 500 +/- 3%

    await bot_merge._handle_entry(
        OptionSideType.CALL,
        make_bar(make_et_dt(2026, 5, 11, 9, 35), close=500.0),
        "first entry",
    )
    await bot_merge._handle_entry(
        OptionSideType.CALL,
        make_bar(make_et_dt(2026, 5, 11, 9, 37), close=520.0),
        "second entry",
    )
    assert tr.contract_queries == 2
    pos_merged = rm_merge.open_positions["SPY260511C00500000"]
    assert pos_merged.qty == 4
    assert pos_merged.entry_price == pytest.approx(2.10)
    assert pos_merged.entry_time == fill_t1

    # 4. Fatal stream failure cancels watchdog and surfaces RuntimeError to caller
    class _FatalStream:
        _fatal_triggered = True

        async def run(self, _shutdown_event: asyncio.Event) -> None:
            return None

    bot_fatal = TradingBot(
        bot_config,
        dry_run=True,
        data_stream=_FatalStream(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0),
    )
    bot_fatal.config.watchdog_interval_seconds = 10.0
    with pytest.raises(RuntimeError, match="max consecutive failures"):
        await asyncio.wait_for(bot_fatal.run(asyncio.Event()), timeout=2.0)


@pytest.mark.asyncio
async def test_main_hardening_findings_coverage(bot_config, tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from alpaca.trading.enums import AssetClass, OrderSide, OrderStatus
    from trading_1m.models import ManagedPosition, OptionQuote, OptionSideType
    from trading_1m.options_executor import OptionsExecutor
    from trading_1m.risk_manager import RiskManager

    # 1. Watchdog 15:30 ET flatten incomplete due to unresolved exit -> reconciles so next tick flattens
    rm_wd = RiskManager(bot_config.risk, bot_config.session)
    rm_wd.reset_session(date(2026, 5, 11))
    rm_wd.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    rm_wd.register_unresolved_order("ord-stale", symbol="SPY260511C00500000", side="sell", qty=1, order_id="ord-stale", is_exit=True)

    class _WdTrading:
        def __init__(self) -> None:
            self.submitted = []

        def get_orders(self, _req=None):
            return []

        def get_order_by_id(self, oid: str):
            if oid == "ord-stale":
                return SimpleNamespace(id=oid, symbol="SPY260511C00500000", side=OrderSide.SELL, status=OrderStatus.CANCELED, filled_qty="0", filled_avg_price=None)
            return SimpleNamespace(id=oid, symbol="SPY260511C00500000", side=OrderSide.SELL, status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.05")

        def get_all_positions(self):
            if self.submitted:
                return []
            return [SimpleNamespace(symbol="SPY260511C00500000", qty="1", avg_entry_price="2.00", current_price="2.05", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")]

        def submit_order(self, req):
            self.submitted.append(req)
            return SimpleNamespace(id="flat-now", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.05")

    wd_trading = _WdTrading()
    exec_wd = OptionsExecutor(
        bot_config,
        trading_client=wd_trading,  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(get_option_latest_quote=lambda _r: {"SPY260511C00500000": SimpleNamespace(bid_price=2.02, ask_price=2.08, bid_size=10, ask_size=10, timestamp=None)}),  # type: ignore[arg-type]
        risk_manager=rm_wd,
    )
    bot_wd = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_wd,
        executor=exec_wd,
        clock=lambda: make_et_dt(2026, 5, 11, 15, 30),
    )
    await bot_wd.watchdog_tick()
    assert rm_wd.has_unresolved_orders is False
    assert rm_wd.flattened_today is False
    await bot_wd.watchdog_tick()
    assert len(wd_trading.submitted) == 1
    assert rm_wd.flattened_today is True

    # 2. Reconciled buy-to-cover (direction=-1, is_exit=True) books short-cover loss & cooldown
    rm_short = RiskManager(bot_config.risk, bot_config.session)
    rm_short.reset_session(date(2026, 5, 11))
    rm_short.register_unresolved_order(
        "cov-1",
        symbol="SPY260511C00500000",
        side="buy",
        qty=1,
        order_id="cov-1",
        entry_price=2.00,
        direction=-1,
        is_stop_out=True,
        is_exit=True,
    )

    class _ShortCovTrading:
        def get_order_by_id(self, oid: str):
            return SimpleNamespace(
                id=oid,
                symbol="SPY260511C00500000",
                side=OrderSide.BUY,
                qty="1",
                status=OrderStatus.FILLED,
                filled_qty="1",
                filled_avg_price="2.50",
                filled_at=make_et_dt(2026, 5, 11, 11, 0),
            )

        def get_all_positions(self):
            return []

    exec_short = OptionsExecutor(
        bot_config,
        trading_client=_ShortCovTrading(),  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm_short,
    )
    bot_short = TradingBot(bot_config, dry_run=False, risk_manager=rm_short, executor=exec_short, clock=lambda: make_et_dt(2026, 5, 11, 11, 1))
    await bot_short.reconcile_broker_positions()
    assert rm_short.realized_pnl_usd == pytest.approx(-50.0)
    assert rm_short.cooldown_until == make_et_dt(2026, 5, 11, 11, 5)
    assert rm_short.open_positions == {}

    # 3. Live entry missing avg_fill_price stays pending instead of using limit_price
    rm_unpriced = RiskManager(bot_config.risk, bot_config.session)
    rm_unpriced.reset_session(date(2026, 5, 11))
    order_fetch_count = 0

    def _get_unpriced_order(_id: str):
        nonlocal order_fetch_count
        order_fetch_count += 1
        avg_px = None if order_fetch_count == 1 else "1.95"
        return SimpleNamespace(
            id="ent-unp",
            symbol="SPY260511C00500000",
            side=OrderSide.BUY,
            qty="1",
            status=OrderStatus.FILLED,
            filled_qty="1",
            filled_avg_price=avg_px,
            filled_at=make_et_dt(2026, 5, 11, 10, 0),
        )

    tr_unpriced = SimpleNamespace(
        get_option_contracts=lambda _r: SimpleNamespace(
            option_contracts=[SimpleNamespace(symbol="SPY260511C00500000", underlying_symbol="SPY", type="call", strike_price="500.0", expiration_date=date(2026, 5, 11), open_interest="2000")],
            next_page_token=None,
        ),
        submit_order=lambda _r: SimpleNamespace(id="ent-unp", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price=None),
        get_order_by_id=_get_unpriced_order,
        get_all_positions=lambda: [SimpleNamespace(symbol="SPY260511C00500000", qty="1", avg_entry_price="1.95", current_price="1.95", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")],
    )
    od_unpriced = SimpleNamespace(
        get_option_latest_quote=lambda _r: {"SPY260511C00500000": SimpleNamespace(bid_price=2.00, ask_price=2.02, bid_size=10, ask_size=10, timestamp=None)}
    )
    exec_unpriced = OptionsExecutor(bot_config, trading_client=tr_unpriced, option_data_client=od_unpriced, risk_manager=rm_unpriced)  # type: ignore[arg-type]
    bot_unpriced = TradingBot(bot_config, dry_run=False, risk_manager=rm_unpriced, executor=exec_unpriced, clock=lambda: make_et_dt(2026, 5, 11, 10, 0))
    await bot_unpriced._handle_entry(OptionSideType.CALL, make_bar(make_et_dt(2026, 5, 11, 10, 0), close=500.0), "test")
    assert rm_unpriced.open_positions == {}
    assert "pending-price-ent-unp" in rm_unpriced.unresolved_orders
    await bot_unpriced.reconcile_broker_positions()
    assert rm_unpriced.open_positions["SPY260511C00500000"].entry_price == pytest.approx(1.95)
    assert "pending-price-ent-unp" not in rm_unpriced.unresolved_orders

    # 4. Watchdog 15:30 ET interrupts regular exit poll via _flatten_abort_event and samples post-lock clock
    now_clock = [make_et_dt(2026, 5, 11, 15, 29, 58)]
    bot_config.options.order_timeout_seconds = 5.0
    bot_config.options.poll_interval_seconds = 2.0
    rm_pre = RiskManager(bot_config.risk, bot_config.session)
    rm_pre.reset_session(date(2026, 5, 11))
    rm_pre.record_position_opened(
        ManagedPosition(symbol="SPY260511C00500000", underlying_symbol="SPY", contract_type=OptionSideType.CALL, qty=1, entry_price=2.00, entry_time=make_et_dt(2026, 5, 11, 10, 0))
    )
    pos_pre = rm_pre.open_positions["SPY260511C00500000"]
    poll_entered = asyncio.Event()
    loop = asyncio.get_running_loop()

    class _AbortableExitTrading:
        def __init__(self) -> None:
            self.canceled = []
            self.submitted = []

        def submit_order(self, req):
            self.submitted.append(req)
            oid = f"o-{len(self.submitted)}"
            return SimpleNamespace(id=oid, status=OrderStatus.NEW if len(self.submitted) == 1 else OrderStatus.FILLED, filled_qty="0" if len(self.submitted) == 1 else "1", filled_avg_price=None if len(self.submitted) == 1 else "2.02")

        def get_order_by_id(self, oid: str):
            loop.call_soon_threadsafe(poll_entered.set)
            st = OrderStatus.CANCELED if oid in self.canceled else (OrderStatus.NEW if oid == "o-1" else OrderStatus.FILLED)
            return SimpleNamespace(id=oid, status=st, filled_qty="0" if oid == "o-1" else "1", filled_avg_price=None if oid == "o-1" else "2.02")

        def cancel_order_by_id(self, oid: str):
            self.canceled.append(oid)

        def get_orders(self, _req=None):
            return []

        def get_all_positions(self):
            if len(self.submitted) >= 2:
                return []
            return [SimpleNamespace(symbol="SPY260511C00500000", qty="1", avg_entry_price="2.00", current_price="2.02", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")]

    tr_pre = _AbortableExitTrading()
    exec_pre = OptionsExecutor(
        bot_config,
        trading_client=tr_pre,  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(get_option_latest_quote=lambda _r: {"SPY260511C00500000": SimpleNamespace(bid_price=2.00, ask_price=2.04, bid_size=10, ask_size=10, timestamp=None)}),  # type: ignore[arg-type]
        risk_manager=rm_pre,
    )
    bot_pre = TradingBot(bot_config, dry_run=False, risk_manager=rm_pre, executor=exec_pre, clock=lambda: now_clock[0])

    async def _run_regular_exit():
        async with bot_pre._bar_lock:
            await bot_pre._handle_exit(pos_pre, now_clock[0], "tp", False)

    exit_task = asyncio.create_task(_run_regular_exit())
    await asyncio.wait_for(poll_entered.wait(), timeout=2.0)
    now_clock[0] = make_et_dt(2026, 5, 11, 15, 30, 1)
    await asyncio.wait_for(bot_pre.watchdog_tick(), timeout=2.0)
    await asyncio.wait_for(exit_task, timeout=2.0)
    assert tr_pre.canceled == ["o-1"]
    assert rm_pre.flattened_today is True

    # 5. Startup failure in seed_session_indicators does NOT cancel pre-existing broker orders
    cancel_calls = 0

    class _PreexistingTrading:
        def get_orders(self, _req=None):
            nonlocal cancel_calls
            cancel_calls += 1
            return []

        def cancel_orders(self):
            nonlocal cancel_calls
            cancel_calls += 1
            return []

    class _ExplodingStockClient:
        def get_stock_bars(self, _req):
            return SimpleNamespace(data={"SPY": ["bad-bar"]})

    bot_startup_fail = TradingBot(
        bot_config,
        dry_run=False,
        executor=OptionsExecutor(bot_config, trading_client=_PreexistingTrading(), option_data_client=SimpleNamespace()),  # type: ignore[arg-type]
        stock_data_client=_ExplodingStockClient(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 5),
    )
    with pytest.raises(AttributeError):
        await bot_startup_fail.run(asyncio.Event())
    assert cancel_calls == 0


@pytest.mark.asyncio
async def test_main_round3_alias_dedup_shutdown_pending_and_ownership(bot_config, tmp_path, caplog) -> None:
    import logging
    import threading
    from types import SimpleNamespace
    from alpaca.trading.enums import AssetClass, OrderSide, OrderStatus
    from trading_1m.models import ManagedPosition, OptionSideType
    from trading_1m.options_executor import OptionsExecutor
    from trading_1m.risk_manager import RiskManager

    # 1. Alias reconciliation in TradingBot.reconcile_broker_positions books partial fill once & clears both keys
    bot_config.risk.state_file = str(tmp_path / "rm_alias.json")
    rm_alias = RiskManager(bot_config.risk, bot_config.session)
    rm_alias.reset_session(date(2026, 5, 11))
    rm_alias.record_position_opened(
        ManagedPosition(
            symbol="SPY260511C00500000",
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=3,
            entry_price=3.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    rm_alias._unresolved_orders["t1m-exit-alias"] = {
        "symbol": "SPY260511C00500000",
        "side": "sell",
        "qty": 3,
        "client_order_id": "t1m-exit-alias",
        "order_id": "ord-alias",
        "is_stop_out": True,
        "entry_price": 3.00,
        "direction": 1,
        "order_chain": ["ord-alias"],
        "is_exit": True,
    }
    rm_alias._unresolved_orders["ord-alias"] = {
        "symbol": "SPY260511C00500000",
        "side": "sell",
        "qty": 0,
        "order_id": "ord-alias",
        "order_chain": ["ord-alias"],
        "is_exit": True,
    }
    tr_alias = SimpleNamespace(
        get_order_by_id=lambda oid: SimpleNamespace(
            id=oid,
            symbol="SPY260511C00500000",
            side=OrderSide.SELL,
            qty="3",
            status=OrderStatus.CANCELED,
            filled_qty="1",
            filled_avg_price="2.00",
            filled_at=make_et_dt(2026, 5, 11, 11, 0),
        ),
        get_all_positions=lambda: [
            SimpleNamespace(symbol="SPY260511C00500000", qty="2", avg_entry_price="3.00", current_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")
        ],
    )
    bot_alias = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_alias,
        executor=OptionsExecutor(bot_config, trading_client=tr_alias, option_data_client=SimpleNamespace(), risk_manager=rm_alias),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 11, 1),
    )
    await bot_alias.reconcile_broker_positions()
    assert rm_alias.realized_pnl_usd == pytest.approx(-100.0)
    assert rm_alias.unresolved_orders == {}
    assert rm_alias.open_positions["SPY260511C00500000"].qty == 2

    # 2. Shutdown with still-running submit_order persists pending mutation & logs incomplete cleanup
    bot_config.risk.state_file = str(tmp_path / "rm_shut.json")
    rm_shut = RiskManager(bot_config.risk, bot_config.session)
    rm_shut.reset_session(date(2026, 5, 11))
    submit_started = asyncio.Event()
    submit_release = threading.Event()
    loop = asyncio.get_running_loop()

    class _SlowSubmitTrading:
        def submit_order(self, _req):
            loop.call_soon_threadsafe(submit_started.set)
            submit_release.wait(timeout=2.0)
            return SimpleNamespace(id="ord-late", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None)

        def get_orders(self, _req=None):
            return []

        def get_all_positions(self):
            return []

    exec_shut = OptionsExecutor(
        bot_config,
        trading_client=_SlowSubmitTrading(),  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(get_option_latest_quote=lambda _r: {"SPY260511C00500000": SimpleNamespace(bid_price=2.00, ask_price=2.04, bid_size=10, ask_size=10, timestamp=None)}),  # type: ignore[arg-type]
        risk_manager=rm_shut,
    )

    class _SlowDrainBot(TradingBot):
        pass

    bot_shut = _SlowDrainBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_shut,
        executor=exec_shut,
        stock_data_client=SimpleNamespace(
            get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})
        ),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0),
    )

    # Reduce drain timeout so test finishes immediately while submit stays in flight
    orig_drain = exec_shut.drain_inflight_tasks
    exec_shut.drain_inflight_tasks = lambda timeout=0.01: orig_drain(timeout=0.01)  # type: ignore[method-assign]

    inflight_holder: list[asyncio.Task[Any]] = []

    class _TriggerInflightStream:
        async def run(self, _ev: asyncio.Event) -> None:
            task = asyncio.create_task(
                exec_shut.execute_limit_order(symbol="SPY260511C00500000", qty=1, side=OrderSide.BUY)
            )
            inflight_holder.append(task)
            await asyncio.wait_for(submit_started.wait(), timeout=1.0)
            return None

    bot_shut.data_stream = _TriggerInflightStream()  # type: ignore[assignment]
    bot_shut.config.watchdog_interval_seconds = 10.0
    try:
        with caplog.at_level(logging.ERROR, logger="trading_1m"):
            await bot_shut.run(asyncio.Event())
        assert any("Shutdown cleanup incomplete" in rec.message for rec in caplog.records)
        assert len(rm_shut.unresolved_orders) == 1
        saved = next(iter(rm_shut.unresolved_orders.values()))
        assert saved["symbol"] == "SPY260511C00500000"
        assert saved["client_order_id"] is not None
    finally:
        submit_release.set()
        for t in inflight_holder:
            if not t.done():
                t.cancel()
        if inflight_holder:
            await asyncio.gather(*inflight_holder, return_exceptions=True)
        await orig_drain(timeout=1.0)

    # 3. exclusive_target_control=False skips adopting foreign option positions
    bot_config.broker.exclusive_target_control = False
    bot_config.risk.state_file = str(tmp_path / "rm_foreign.json")
    rm_foreign = RiskManager(bot_config.risk, bot_config.session)
    rm_foreign.reset_session(date(2026, 5, 11))
    bot_foreign = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_foreign,
        executor=OptionsExecutor(
            bot_config,
            trading_client=SimpleNamespace(
                get_all_positions=lambda: [
                    SimpleNamespace(symbol="SPY260511C00500000", qty="2", avg_entry_price="2.00", current_price="2.05", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")
                ]
            ),  # type: ignore[arg-type]
            option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
            risk_manager=rm_foreign,
        ),
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0),
    )
    await bot_foreign.reconcile_broker_positions()
    assert rm_foreign.open_positions == {}


@pytest.mark.asyncio
async def test_shared_account_overlap_coalesce_guard_and_state_context_isolation(bot_config, tmp_path, caplog) -> None:
    import logging

    sym = "SPY260511C00500000"

    # 1. Shared-account overlap caps reconciled qty and blocks new entries into externally held contract
    bot_config.broker.exclusive_target_control = False
    bot_config.risk.max_concurrent_positions = 2
    bot_config.risk.state_file = str(tmp_path / "rm_overlap.json")
    rm_ov = RiskManager(bot_config.risk, bot_config.session)
    rm_ov.reset_session(date(2026, 5, 11))
    rm_ov.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    submitted: list[Any] = []
    tr_ov = SimpleNamespace(
        get_all_positions=lambda: [
            SimpleNamespace(
                symbol=sym,
                qty="3",
                avg_entry_price="2.50",
                current_price="2.60",
                asset_class=AssetClass.US_OPTION,
                underlying_symbol="SPY",
            )
        ],
        submit_order=lambda req: submitted.append(req) or SimpleNamespace(id="should-not-submit", status=OrderStatus.NEW),
    )
    bot_ov = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_ov,
        executor=OptionsExecutor(
            bot_config,
            trading_client=tr_ov,  # type: ignore[arg-type]
            option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
            risk_manager=rm_ov,
        ),
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 5),
    )
    assert await bot_ov.reconcile_broker_positions() is True
    assert rm_ov.open_positions[sym].qty == 1
    assert rm_ov.open_positions[sym].entry_price == pytest.approx(2.00)

    # Externally held contract without bot ownership is blocked before submit_order
    sym_ext = "SPY260511C00501000"
    tr_ov.get_all_positions = lambda: [
        SimpleNamespace(
            symbol=sym_ext,
            qty="2",
            avg_entry_price="2.00",
            current_price="2.05",
            asset_class=AssetClass.US_OPTION,
            underlying_symbol="SPY",
        )
    ]
    bot_ov.executor._cached_contracts = []
    from trading_1m.models import OptionContractCandidate, OptionQuote

    cand = OptionContractCandidate(
        symbol=sym_ext,
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        strike_price=501.0,
        expiration_date=date(2026, 5, 11),
        dte=0,
        open_interest=1000,
    )
    quote = OptionQuote(symbol=sym_ext, bid_price=1.98, ask_price=2.02, bid_size=10, ask_size=10)
    bot_ov.executor.select_contract = lambda *_a, **_kw: asyncio.sleep(0, result=(cand, quote))  # type: ignore[method-assign]
    bar = make_bar(make_et_dt(2026, 5, 11, 10, 6), open_=500.0, high=500.5, low=499.8, close=500.2, volume=1000.0, vwap=500.0)
    with caplog.at_level(logging.WARNING, logger="trading_1m"):
        await bot_ov._handle_entry(OptionSideType.CALL, bar, "test_external_overlap")
    assert submitted == []
    assert any("external broker position detected on shared account" in rec.message for rec in caplog.records)

    # 2. Coalesced group never picks smaller priced successor alias over larger unpriced chain view
    for reverse_order in (False, True):
        rm_coal = RiskManager(RiskConfig(state_file=str(tmp_path / f"rm_coal_{reverse_order}.json")), bot_config.session)
        rm_coal.reset_session(date(2026, 5, 11))
        orders_map = {
            "ord-prev": SimpleNamespace(
                id="ord-prev",
                symbol=sym,
                side=OrderSide.SELL,
                qty="2",
                status=OrderStatus.FILLED,
                filled_qty="2",
                filled_avg_price=None,
                replaced_by="ord-succ",
                filled_at=make_et_dt(2026, 5, 11, 11, 0),
            ),
            "ord-succ": SimpleNamespace(
                id="ord-succ",
                symbol=sym,
                side=OrderSide.SELL,
                qty="1",
                status=OrderStatus.FILLED,
                filled_qty="1",
                filled_avg_price="2.00",
                replaced_by=None,
                filled_at=make_et_dt(2026, 5, 11, 11, 0),
            ),
        }
        if not reverse_order:
            rm_coal.register_unresolved_order("k-prev", symbol=sym, side="sell", qty=2, order_id="ord-prev", entry_price=1.50, is_exit=True)
            rm_coal.register_unresolved_order("k-succ", symbol=sym, side="sell", qty=1, order_id="ord-succ", entry_price=1.50, is_exit=True)
        else:
            rm_coal.register_unresolved_order("k-succ", symbol=sym, side="sell", qty=1, order_id="ord-succ", entry_price=1.50, is_exit=True)
            rm_coal.register_unresolved_order("k-prev", symbol=sym, side="sell", qty=2, order_id="ord-prev", entry_price=1.50, is_exit=True)

        bot_coal = TradingBot(
            bot_config,
            dry_run=False,
            risk_manager=rm_coal,
            executor=OptionsExecutor(
                bot_config,
                trading_client=SimpleNamespace(
                    get_order_by_id=lambda oid: orders_map[oid],
                    get_all_positions=lambda: [],
                ),  # type: ignore[arg-type]
                option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
                risk_manager=rm_coal,
            ),
            stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
            clock=lambda: make_et_dt(2026, 5, 11, 11, 5),
        )
        from trading_1m.models import ExecutionResult

        async def _fake_reconcile(*, now_et=None):
            pair_a = (
                "k-prev",
                ExecutionResult(
                    success=True,
                    symbol=sym,
                    side="sell",
                    requested_qty=2,
                    filled_qty=2,
                    avg_fill_price=None,
                    order_id="ord-prev",
                    status="filled",
                    attempts=1,
                    order_chain=("ord-prev", "ord-succ"),
                ),
                dict(rm_coal.unresolved_orders["k-prev"]),
            )
            pair_b = (
                "k-succ",
                ExecutionResult(
                    success=True,
                    symbol=sym,
                    side="sell",
                    requested_qty=1,
                    filled_qty=1,
                    avg_fill_price=2.00,
                    order_id="ord-succ",
                    status="filled",
                    attempts=1,
                    order_chain=("ord-succ",),
                ),
                dict(rm_coal.unresolved_orders["k-succ"]),
            )
            return [pair_b, pair_a] if reverse_order else [pair_a, pair_b]

        bot_coal.executor.reconcile_unresolved_orders = _fake_reconcile  # type: ignore[method-assign]
        assert await bot_coal.reconcile_broker_positions() is True
        assert rm_coal.realized_pnl_usd == pytest.approx(0.0)
        assert len(rm_coal.unresolved_orders) == 2

    # 3. TradingBot state-context isolation across PAPER->LIVE / credential switch
    shared_state = tmp_path / "shared_mode_state.json"
    cfg_paper = bot_config.model_copy(deep=True)
    cfg_paper.risk.state_file = str(shared_state)
    cfg_paper.broker.paper = True
    bot_paper = TradingBot(
        cfg_paper,
        dry_run=False,
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
    )
    bot_paper.risk_manager.reset_session(date(2026, 5, 11))
    bot_paper.risk_manager.record_fill_pnl(
        sym,
        filled_qty=1,
        fill_price=4.00,
        entry_price=2.00,
        direction=1,
        exit_time=make_et_dt(2026, 5, 11, 10, 30),
        is_stop_out=False,
    )
    assert bot_paper.risk_manager.realized_pnl_usd == pytest.approx(200.0)

    cfg_live = cfg_paper.model_copy(deep=True)
    cfg_live.broker.paper = False
    cfg_live.broker.allow_live_trading = True
    bot_live = TradingBot(
        cfg_live,
        dry_run=False,
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
    )
    assert bot_live.risk_manager.realized_pnl_usd == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_shutdown_reconciles_completed_fill_and_flags_failed_reconcile(bot_config, tmp_path, caplog) -> None:
    import logging
    import threading

    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.02
    bot_config.broker.exclusive_target_control = False
    bot_config.risk.state_file = str(tmp_path / "rm_comp_shut.json")

    sym = "SPY260511C00500000"
    loop = asyncio.get_running_loop()
    submit_started = asyncio.Event()
    submit_release = threading.Event()
    submitted_coids: list[str] = []

    class _FillDuringDrainTrading:
        def submit_order(self, req):
            submitted_coids.append(req.client_order_id)
            loop.call_soon_threadsafe(submit_started.set)
            submit_release.wait(timeout=2.0)
            return SimpleNamespace(
                id="ord-filled-drain",
                client_order_id=req.client_order_id,
                symbol=sym,
                side=OrderSide.BUY,
                qty="1",
                status=OrderStatus.FILLED,
                filled_qty="1",
                filled_avg_price="2.00",
                filled_at=make_et_dt(2026, 5, 11, 10, 0),
            )

        def get_order_by_id(self, oid):
            return SimpleNamespace(
                id=oid,
                symbol=sym,
                side=OrderSide.BUY,
                qty="1",
                status=OrderStatus.FILLED,
                filled_qty="1",
                filled_avg_price="2.00",
                filled_at=make_et_dt(2026, 5, 11, 10, 0),
            )

        def get_orders(self, _req=None):
            return []

        def get_all_positions(self):
            return [
                SimpleNamespace(
                    symbol=sym,
                    qty="1",
                    avg_entry_price="2.00",
                    current_price="2.05",
                    asset_class=AssetClass.US_OPTION,
                    underlying_symbol="SPY",
                )
            ]

    rm_drain = RiskManager(bot_config.risk, bot_config.session)
    rm_drain.reset_session(date(2026, 5, 11))
    exec_drain = OptionsExecutor(
        bot_config,
        trading_client=_FillDuringDrainTrading(),  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(
            get_option_latest_quote=lambda _r: {
                sym: SimpleNamespace(bid_price=1.98, ask_price=2.02, bid_size=10, ask_size=10, timestamp=None)
            }
        ),  # type: ignore[arg-type]
        risk_manager=rm_drain,
    )

    # Intercept drain_inflight_tasks to release submit_order during drain so it finishes mid-drain
    orig_drain = exec_drain.drain_inflight_tasks

    async def _release_and_drain(timeout=1.0):
        submit_release.set()
        return await orig_drain(timeout=timeout)

    exec_drain.drain_inflight_tasks = _release_and_drain  # type: ignore[method-assign]

    bot_drain = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_drain,
        executor=exec_drain,
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0),
    )

    inflight_buy: list[asyncio.Task[Any]] = []

    class _CancelMidSubmitStream:
        async def run(self, _ev: asyncio.Event) -> None:
            t = asyncio.create_task(
                exec_drain.execute_limit_order(symbol=sym, qty=1, side=OrderSide.BUY)
            )
            inflight_buy.append(t)
            await asyncio.wait_for(submit_started.wait(), timeout=1.0)
            # Cancel execute_limit_order before submit returns, then trigger shutdown
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
            return None

    bot_drain.data_stream = _CancelMidSubmitStream()  # type: ignore[assignment]
    bot_drain.config.watchdog_interval_seconds = 10.0
    await bot_drain.run(asyncio.Event())

    assert len(submitted_coids) == 1
    assert rm_drain.is_owned_position(sym) is True
    assert rm_drain.owned_position_qty(sym) == 1
    assert rm_drain.open_positions[sym].qty == 1

    # 2. Failed reconcile_broker_positions during shutdown reports incomplete cleanup
    bot_config.risk.state_file = str(tmp_path / "rm_fail_rec.json")
    rm_fail = RiskManager(bot_config.risk, bot_config.session)
    rm_fail.reset_session(date(2026, 5, 11))

    class _FailReconcileTrading:
        def __init__(self) -> None:
            self.calls = 0

        def get_orders(self, _req=None):
            return []

        def get_all_positions(self):
            self.calls += 1
            if self.calls == 1:
                return []
            raise RuntimeError("shutdown positions failure")

    exec_fail = OptionsExecutor(
        bot_config,
        trading_client=_FailReconcileTrading(),  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm_fail,
    )
    bot_fail = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_fail,
        executor=exec_fail,
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0),
    )

    class _ImmediateExitStream:
        async def run(self, _ev: asyncio.Event) -> None:
            return None

    bot_fail.data_stream = _ImmediateExitStream()  # type: ignore[assignment]
    bot_fail.config.watchdog_interval_seconds = 10.0
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="trading_1m"):
        await bot_fail.run(asyncio.Event())
    assert any("incomplete broker cleanup" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_cli_review_config_calendar_startup_locks_and_shutdown_registration(
    bot_config, tmp_path, caplog, monkeypatch
) -> None:
    import logging
    from datetime import time
    from trading_1m.config import BotConfig, IndicatorConfig, SessionConfig
    from trading_1m.models import ManagedPosition, OptionQuote

    # 1. Config validation: infinite risk limit, impossible RVOL warmup, and missing explicit env file
    with pytest.raises(ValidationError):
        RiskConfig(max_daily_loss_usd=float("inf"))
    with pytest.raises(ValidationError):
        IndicatorConfig(rvol_window=390, rvol_min_periods=390)
    ok_ind = IndicatorConfig(rvol_window=390, rvol_min_periods=389)
    assert ok_ind.rvol_min_periods == 389
    with pytest.raises(ValidationError):
        BotConfig(
            session=SessionConfig(
                market_open=time(9, 30),
                entry_cutoff_time=time(10, 0),
                flatten_time=time(10, 15),
                market_close=time(10, 30),  # 60 bars -> max 59 prior bars
            ),
            indicators=IndicatorConfig(rvol_window=60, rvol_min_periods=60),
        )
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "does_not_exist.env", require_credentials=False)
    # env_file=None loads from a controlled environment cleanly without inheriting PAPER=false
    monkeypatch.setenv("PAPER", "true")
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    monkeypatch.setenv("MAX_DAILY_LOSS_USD", "425")
    env_cfg = load_config(None, require_credentials=False)
    assert isinstance(env_cfg, BotConfig)
    assert env_cfg.risk.max_daily_loss_usd == pytest.approx(425.0)

    # 2. Half-day calendar (13:00 ET close) shifts entry_cutoff -> 12:15 & flatten -> 12:30; full day stays 15:30
    half_day = date(2026, 11, 27)
    rm_cal = RiskManager(bot_config.risk, bot_config.session)
    rm_cal.reset_session(half_day)
    tr_cal = SimpleNamespace(
        get_calendar=lambda _r: [
            SimpleNamespace(
                date=half_day,
                open=make_et_dt(2026, 11, 27, 9, 30),
                close=make_et_dt(2026, 11, 27, 13, 0),
            )
        ],
        get_orders=lambda _r=None: [],
        get_all_positions=lambda: [],
    )
    bot_cal = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_cal,
        executor=OptionsExecutor(bot_config, trading_client=tr_cal, option_data_client=SimpleNamespace(), risk_manager=rm_cal),  # type: ignore[arg-type]
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
    )
    await bot_cal._ensure_session_schedule(half_day)
    assert rm_cal.can_submit_entry(make_et_dt(2026, 11, 27, 12, 14)) is True
    assert rm_cal.can_submit_entry(make_et_dt(2026, 11, 27, 12, 15)) is False
    assert rm_cal.should_flatten(make_et_dt(2026, 11, 27, 12, 29)) is False
    assert rm_cal.should_flatten(make_et_dt(2026, 11, 27, 12, 30)) is True

    # 3. Startup at 15:30 ET prioritizes broker reconcile & flatten BEFORE slow seed_session_indicators
    call_order: list[str] = []
    sym = "SPY260511C00500000"
    rm_prio = RiskManager(bot_config.risk, bot_config.session)
    rm_prio.reset_session(date(2026, 5, 11))

    class _PrioTrading:
        def get_calendar(self, _r):
            return [SimpleNamespace(date=date(2026, 5, 11), open=make_et_dt(2026, 5, 11, 9, 30), close=make_et_dt(2026, 5, 11, 16, 0))]

        def get_orders(self, _r=None):
            return []

        def get_all_positions(self):
            return []

    class _PrioBot(TradingBot):
        async def reconcile_broker_positions(self, **kwargs):
            call_order.append("reconcile")
            return await super().reconcile_broker_positions(**kwargs)

        async def seed_session_indicators(self, **kwargs):
            call_order.append("seed")
            return await super().seed_session_indicators(**kwargs)

    class _SlowStockClient:
        def get_stock_bars(self, _r):
            call_order.append("stock_bars")
            return SimpleNamespace(data={"SPY": []})

    class _ExitStream:
        async def run(self, _ev: asyncio.Event) -> None:
            return None

    exec_prio = OptionsExecutor(bot_config, trading_client=_PrioTrading(), option_data_client=SimpleNamespace(), risk_manager=rm_prio)  # type: ignore[arg-type]
    bot_prio = _PrioBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_prio,
        executor=exec_prio,
        data_stream=_ExitStream(),  # type: ignore[arg-type]
        stock_data_client=_SlowStockClient(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 15, 30, 5),
    )
    bot_prio.config.watchdog_interval_seconds = 10.0
    await bot_prio.run(asyncio.Event())
    assert call_order[0] == "reconcile"
    assert "seed" not in call_order
    assert rm_prio.flattened_today is True

    # 4. Startup buffering + gap fill merges historical + buffered live bars with zero missed minutes
    rm_buf = RiskManager(bot_config.risk, bot_config.session)
    rm_buf.reset_session(date(2026, 5, 11))
    bot_buf = TradingBot(
        bot_config,
        dry_run=True,
        risk_manager=rm_buf,
        clock=lambda: make_et_dt(2026, 5, 11, 9, 34, 10),
    )
    hist_calls: list[tuple[datetime, datetime]] = []

    class _GapStockClient:
        def get_stock_bars(self, req):
            hist_calls.append((req.start, req.end))
            # First call (seed): 09:30, 09:31; second call (gap fill): 09:32
            if len(hist_calls) == 1:
                return SimpleNamespace(
                    data={
                        "SPY": [
                            make_bar(make_et_dt(2026, 5, 11, 9, 30), close=500.0),
                            make_bar(make_et_dt(2026, 5, 11, 9, 31), close=500.1),
                        ]
                    }
                )
            return SimpleNamespace(data={"SPY": [make_bar(make_et_dt(2026, 5, 11, 9, 32), close=500.2)]})

    bot_buf.stock_data_client = _GapStockClient()  # type: ignore[assignment]
    bot_buf.config.watchdog_interval_seconds = 10.0
    orig_seed = bot_buf.seed_session_indicators
    live_bar_injected = asyncio.Event()

    async def _seed_and_trigger_live_bar(*, now_et=None):
        res = await orig_seed(now_et=now_et)
        await bot_buf.data_stream.handle_raw_bar(make_bar(make_et_dt(2026, 5, 11, 9, 33), close=500.3))
        live_bar_injected.set()
        return res

    bot_buf.seed_session_indicators = _seed_and_trigger_live_bar  # type: ignore[method-assign]

    class _WaitBufferedStream:
        def __init__(self, inner):
            self._inner = inner

        async def run(self, ev: asyncio.Event) -> None:
            await asyncio.wait_for(live_bar_injected.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            ev.set()

    bot_buf.data_stream.run = lambda ev: _WaitBufferedStream(bot_buf.data_stream).run(ev)  # type: ignore[method-assign]
    await bot_buf.run(asyncio.Event())
    assert [b.minute_key.strftime("%H:%M") for b in bot_buf.data_stream.bars] == [
        "09:30",
        "09:31",
        "09:32",
        "09:33",
    ]
    assert bot_buf.indicators.last_minute == make_et_dt(2026, 5, 11, 9, 33)

    # 5. Stalled mark refresh near 15:30 ET does NOT block watchdog flatten
    import threading

    bot_config.options.order_timeout_seconds = 0.08
    mark_started = asyncio.Event()
    mark_release = threading.Event()
    loop = asyncio.get_running_loop()
    rm_lock = RiskManager(bot_config.risk, bot_config.session)
    rm_lock.reset_session(date(2026, 5, 11))
    rm_lock.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    flat_submitted: list[Any] = []

    class _LockTrading:
        def get_calendar(self, _r):
            return [SimpleNamespace(date=date(2026, 5, 11), open=make_et_dt(2026, 5, 11, 9, 30), close=make_et_dt(2026, 5, 11, 16, 0))]

        def get_orders(self, _r=None):
            return []

        def get_all_positions(self):
            return (
                []
                if flat_submitted
                else [SimpleNamespace(symbol=sym, qty="1", avg_entry_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")]
            )

        def submit_order(self, req):
            flat_submitted.append(req)
            return SimpleNamespace(id="flat-lock-1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.05")

        def get_order_by_id(self, oid: str):
            return SimpleNamespace(id=oid, symbol=sym, side=OrderSide.SELL, status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.05")

    mark_clock = [make_et_dt(2026, 5, 11, 15, 29, 59)]

    class _SlowMarkOptData:
        def get_option_latest_quote(self, _req):
            if mark_clock[0].minute < 30:
                loop.call_soon_threadsafe(mark_started.set)
                mark_release.wait(timeout=2.0)
            return {sym: SimpleNamespace(bid_price=2.02, ask_price=2.08, bid_size=10, ask_size=10, timestamp=None)}

    bot_lock = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_lock,
        executor=OptionsExecutor(bot_config, trading_client=_LockTrading(), option_data_client=_SlowMarkOptData(), risk_manager=rm_lock),  # type: ignore[arg-type]
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
        clock=lambda: mark_clock[0],
    )
    bar_task = asyncio.create_task(
        bot_lock.handle_bar(make_bar(make_et_dt(2026, 5, 11, 15, 29), close=500.0))
    )
    await asyncio.wait_for(mark_started.wait(), timeout=2.0)
    mark_clock[0] = make_et_dt(2026, 5, 11, 15, 30, 0)
    try:
        # Watchdog acquires _bar_lock immediately without waiting for slow mark quote
        await asyncio.wait_for(bot_lock.watchdog_tick(), timeout=0.5)
        assert rm_lock.flattened_today is True
        assert len(flat_submitted) == 1
    finally:
        mark_release.set()
        await asyncio.wait_for(bar_task, timeout=2.0)

    # 6. Shutdown registers scoped remaining orders even when another remaining order is unscoped
    rm_mix = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_mix.json")), bot_config.session)
    rm_mix.reset_session(date(2026, 5, 11))
    exec_mix = OptionsExecutor(
        bot_config,
        trading_client=SimpleNamespace(get_all_positions=lambda: [], get_orders=lambda _r=None: []),  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm_mix,
    )
    exec_mix.cancel_and_confirm_all_open_orders_detailed = lambda: asyncio.sleep(  # type: ignore[method-assign]
        0,
        result=(
            False,
            ["ord-scoped", "ord-unscoped"],
            {"ord-scoped": sym},
            {"ord-scoped": "sell", "ord-unscoped": "unknown"},
        ),
    )
    bot_mix = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_mix,
        executor=exec_mix,
        data_stream=_ExitStream(),  # type: ignore[arg-type]
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0),
    )
    bot_mix.config.watchdog_interval_seconds = 10.0
    await bot_mix.run(asyncio.Event())
    assert "ord-scoped" in rm_mix.unresolved_orders
    assert rm_mix.unresolved_orders["ord-scoped"]["symbol"] == sym
    assert rm_mix.unresolved_orders["ord-scoped"]["unscoped"] is False
    assert "ord-unscoped" in rm_mix.unresolved_orders
    assert rm_mix.unresolved_orders["ord-unscoped"]["unscoped"] is True

    # 7. Shared-account restart skips adopting foreign opposite-side short and restores persisted bot entry price
    bot_config.broker.exclusive_target_control = False
    rm_sa = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_sa.json")), bot_config.session)
    rm_sa.reset_session(date(2026, 5, 11))
    sym_short = "SPY260511P00495000"
    rm_sa.record_position_opened(
        ManagedPosition(symbol=sym, underlying_symbol="SPY", contract_type=OptionSideType.CALL, qty=1, entry_price=2.00, entry_time=make_et_dt(2026, 5, 11, 10, 0))
    )
    rm_sa.record_position_opened(
        ManagedPosition(symbol=sym_short, underlying_symbol="SPY", contract_type=OptionSideType.PUT, qty=1, entry_price=1.80, entry_time=make_et_dt(2026, 5, 11, 10, 1))
    )
    # Reload fresh RiskManager (simulating process restart with empty open_positions)
    rm_sa_restarted = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_sa.json")), bot_config.session)
    bot_sa = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_sa_restarted,
        executor=OptionsExecutor(
            bot_config,
            trading_client=SimpleNamespace(
                get_all_positions=lambda: [
                    SimpleNamespace(symbol=sym, qty="3", avg_entry_price="2.50", current_price="2.40", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY"),
                    SimpleNamespace(symbol=sym_short, qty="-1", avg_entry_price="1.50", current_price="1.40", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY"),
                ]
            ),  # type: ignore[arg-type]
            option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
            risk_manager=rm_sa_restarted,
        ),
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 10),
    )
    assert await bot_sa.reconcile_broker_positions() is True
    assert rm_sa_restarted.open_positions[sym].qty == 1
    assert rm_sa_restarted.open_positions[sym].entry_price == pytest.approx(2.00)
    assert sym_short not in rm_sa_restarted.open_positions

    # 8. Uniform finite validation rejects inf/nan across OptionsExecutionConfig, StrategyConfig, ReconnectConfig, BotConfig
    from trading_1m.config import OptionsExecutionConfig, ReconnectConfig, StrategyConfig

    with pytest.raises(ValidationError):
        OptionsExecutionConfig(order_timeout_seconds=float("inf"))
    with pytest.raises(ValidationError):
        StrategyConfig(rvol_threshold=float("nan"))
    with pytest.raises(ValidationError):
        ReconnectConfig(max_delay_seconds=float("inf"))
    with pytest.raises(ValidationError):
        BotConfig(watchdog_interval_seconds=float("nan"))

    # 9. Transient mid-session seed failure with empty live buffer marks history_degraded=True
    rm_deg = RiskManager(bot_config.risk, bot_config.session)
    rm_deg.reset_session(date(2026, 5, 11))

    class _FailStockClient:
        def get_stock_bars(self, _req):
            raise OSError("historical bars unavailable")

    bot_deg = TradingBot(
        bot_config,
        dry_run=True,
        risk_manager=rm_deg,
        stock_data_client=_FailStockClient(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 5),
    )
    bot_deg.data_stream.run = lambda ev: asyncio.sleep(0)  # type: ignore[method-assign]
    bot_deg.config.watchdog_interval_seconds = 10.0
    await bot_deg.run(asyncio.Event())
    assert bot_deg.data_stream.history_degraded is True


@pytest.mark.asyncio
async def test_pr_review_round_6_main_config_and_model_fixes(bot_config, tmp_path) -> None:
    import math
    from datetime import time
    from trading_1m.config import BotConfig, IndicatorConfig, SessionConfig
    from trading_1m.models import OptionQuote

    # 1. Sub-minute & microsecond session boundaries count only minute starts inside [open, close)
    sub_sess = SessionConfig(
        market_open=time(9, 30, 0, 1),
        entry_cutoff_time=time(9, 31, 0),
        flatten_time=time(9, 31, 30),
        market_close=time(9, 32, 0),
    )
    assert sub_sess.max_session_bars() == 1
    with pytest.raises(ValidationError):
        BotConfig(
            session=sub_sess,
            indicators=IndicatorConfig(rvol_window=2, rvol_min_periods=1),
        )

    # 2. OptionQuote.mid_price avoids float overflow on large finite prices and underflow on subnormal prices
    big_q = OptionQuote(
        symbol="SPY260511C00500000",
        bid_price=1e308,
        ask_price=1.2e308,
        bid_size=1,
        ask_size=1,
    )
    assert math.isfinite(big_q.mid_price)
    assert big_q.mid_price == pytest.approx(1.1e308)
    tiny_q = OptionQuote(
        symbol="SPY260511C00500000",
        bid_price=5e-324,
        ask_price=5e-324,
        bid_size=1,
        ask_size=1,
    )
    assert tiny_q.mid_price == 5e-324
    assert tiny_q.spread_pct == 0.0

    # 3. Shared-mode adoption with missing basis marks basis_known=False and skips fake PnL on close
    bot_config.broker.exclusive_target_control = False
    rm_unk = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_unk.json")), bot_config.session)
    rm_unk.reset_session(date(2026, 5, 11))
    sym = "SPY260511C00500000"
    rm_unk._owned_position_symbols.add(sym)
    rm_unk._owned_position_qtys[sym] = 1
    rm_unk._owned_position_directions[sym] = 1
    bot_unk = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_unk,
        executor=OptionsExecutor(
            bot_config,
            trading_client=SimpleNamespace(
                get_all_positions=lambda: [
                    SimpleNamespace(
                        symbol=sym,
                        qty="3",
                        avg_entry_price="2.50",
                        current_price="2.40",
                        asset_class=AssetClass.US_OPTION,
                        underlying_symbol="SPY",
                    )
                ]
            ),  # type: ignore[arg-type]
            option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
            risk_manager=rm_unk,
        ),
        stock_data_client=SimpleNamespace(get_stock_bars=lambda _r: SimpleNamespace(data={"SPY": []})),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 10),
    )
    assert await bot_unk.reconcile_broker_positions() is True
    pos_unk = rm_unk.open_positions[sym]
    assert pos_unk.qty == 1
    assert pos_unk.basis_known is False
    assert pos_unk.unrealized_pnl_usd == 0.0
    assert rm_unk.has_unknown_pnl is True
    assert rm_unk.check_entry_allowed(make_et_dt(2026, 5, 11, 10, 12), 1.00)[0] is False
    assert rm_unk.record_position_closed(sym, exit_price=2.40, exit_time=make_et_dt(2026, 5, 11, 10, 15), is_stop_out=False) == 0.0
    assert rm_unk.realized_pnl_usd == 0.0
    assert rm_unk.has_unknown_pnl is True
    assert rm_unk.check_entry_allowed(make_et_dt(2026, 5, 11, 10, 16), 1.00)[0] is False

    # 4. Unavailable calendar blocks new entries and applies conservative 12:30 flatten
    bot_config.broker.exclusive_target_control = True
    bot_config.indicators.rvol_window = 2
    bot_config.indicators.rvol_min_periods = 1
    bot_config.strategy.min_bars_since_open = 1
    bot_config.strategy.rvol_threshold = 0.5
    rm_uncal = RiskManager(bot_config.risk, bot_config.session)
    rm_uncal.reset_session(date(2026, 5, 11))
    submitted_uncal: list[Any] = []

    class _ErrCalTrading:
        def get_calendar(self, _r):
            raise OSError("calendar timeout")

        def get_option_contracts(self, _r):
            raise AssertionError("Should not query contracts when calendar is unverified")

        def submit_order(self, req):
            submitted_uncal.append(req)
            return SimpleNamespace(id="flat-uncal-1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.00")

        def get_orders(self, _r=None):
            return []

        def get_all_positions(self):
            return []

    clk_uncal = [make_et_dt(2026, 5, 11, 10, 0)]
    bot_uncal = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_uncal,
        executor=OptionsExecutor(bot_config, trading_client=_ErrCalTrading(), option_data_client=SimpleNamespace(), risk_manager=rm_uncal),  # type: ignore[arg-type]
        clock=lambda: clk_uncal[0],
    )
    await bot_uncal.handle_bar(make_bar(make_et_dt(2026, 5, 11, 9, 30), open_=500.0, close=499.5, volume=1000.0, vwap=500.0))
    await bot_uncal.handle_bar(make_bar(make_et_dt(2026, 5, 11, 9, 31), open_=499.6, close=500.5, volume=2000.0, vwap=500.0))
    assert rm_uncal.open_positions == {}
    assert submitted_uncal == []
    clk_uncal[0] = make_et_dt(2026, 5, 11, 12, 30)
    await bot_uncal.watchdog_tick()
    assert rm_uncal.flattened_today is True

    # 5. backfill_bar_gap rejects incomplete minute coverage
    bot_cov = TradingBot(
        bot_config,
        dry_run=True,
        stock_data_client=SimpleNamespace(
            get_stock_bars=lambda _r: SimpleNamespace(
                data={"SPY": [make_bar(make_et_dt(2026, 5, 11, 10, 1), close=500.0)]}
            )
        ),  # type: ignore[arg-type]
    )
    assert await bot_cov.backfill_bar_gap(make_et_dt(2026, 5, 11, 10, 0), make_et_dt(2026, 5, 11, 10, 3)) is False
    assert await bot_cov.backfill_bar_gap(make_et_dt(2026, 5, 11, 10, 0), make_et_dt(2026, 5, 11, 10, 2)) is True

    # 6. Watchdog starts before stalled seed_session_indicators and entries stay gated until flush finishes
    rm_wd = RiskManager(bot_config.risk, bot_config.session)
    rm_wd.reset_session(date(2026, 5, 11))
    rm_wd.record_position_opened(
        ManagedPosition(symbol=sym, underlying_symbol="SPY", contract_type=OptionSideType.CALL, qty=1, entry_price=2.0, entry_time=make_et_dt(2026, 5, 11, 10, 0))
    )
    seed_started = asyncio.Event()
    release_seed = asyncio.Event()
    wd_clock = [make_et_dt(2026, 5, 11, 15, 29, 55)]

    class _SlowSeedClient:
        def get_stock_bars(self, _r):
            return SimpleNamespace(data={"SPY": []})

    bot_wd = TradingBot(
        bot_config,
        dry_run=True,
        risk_manager=rm_wd,
        stock_data_client=_SlowSeedClient(),  # type: ignore[arg-type]
        clock=lambda: wd_clock[0],
    )
    bot_wd.config.watchdog_interval_seconds = 0.02

    async def _stalled_seed(*, now_et=None):
        seed_started.set()
        await release_seed.wait()
        return 0

    bot_wd.seed_session_indicators = _stalled_seed  # type: ignore[method-assign]
    sh_wd = asyncio.Event()

    async def _wait_stream(ev: asyncio.Event) -> None:
        await ev.wait()

    bot_wd.data_stream.run = _wait_stream  # type: ignore[method-assign]
    run_task = asyncio.create_task(bot_wd.run(sh_wd))
    await asyncio.wait_for(seed_started.wait(), timeout=2.0)
    wd_clock[0] = make_et_dt(2026, 5, 11, 15, 30, 1)
    for _ in range(40):
        if rm_wd.flattened_today:
            break
        await asyncio.sleep(0.02)
    assert rm_wd.flattened_today is True
    release_seed.set()
    sh_wd.set()
    await asyncio.wait_for(run_task, timeout=2.0)

    # 7. Startup replay advances strategy history via seed_snapshot without triggering entries
    rm_rep = RiskManager(bot_config.risk, bot_config.session)
    rm_rep.reset_session(date(2026, 5, 11))
    bot_rep = TradingBot(bot_config, dry_run=True, risk_manager=rm_rep, clock=lambda: make_et_dt(2026, 5, 11, 9, 33))
    bot_rep._startup_ready = False
    seeded_minutes: list[datetime] = []
    orig_seed_snapshot = bot_rep.strategy.seed_snapshot

    def _spy_seed(snap):
        seeded_minutes.append(snap.bar.minute_key)
        orig_seed_snapshot(snap)

    bot_rep.strategy.seed_snapshot = _spy_seed  # type: ignore[method-assign]
    # Bar 9:31 below VWAP
    await bot_rep.handle_bar(make_bar(make_et_dt(2026, 5, 11, 9, 31), open_=500.0, close=499.5, volume=1000.0, vwap=500.0))
    # Bar 9:32 reclaims VWAP during startup replay (entry blocked, but strategy history must advance)
    await bot_rep.handle_bar(make_bar(make_et_dt(2026, 5, 11, 9, 32), open_=499.6, close=500.5, volume=2000.0, vwap=500.0))
    assert seeded_minutes == [make_et_dt(2026, 5, 11, 9, 31), make_et_dt(2026, 5, 11, 9, 32)]
    assert rm_rep.open_positions == {}
    bot_rep._startup_ready = True
    # Bar 9:33 stays completely above VWAP -> must NOT produce a false reclaim using stale 9:31 prev bar
    await bot_rep.handle_bar(make_bar(make_et_dt(2026, 5, 11, 9, 33), open_=500.6, low=500.5, close=500.7, volume=2000.0, vwap=500.1))
    assert rm_rep.open_positions == {}

    # 8. Corrupt contextual state file at 15:31 ET still reconciles, flattens broker exposure, and preserves file
    corrupt_state = tmp_path / "corrupt_cleanup.json"
    corrupt_state.write_text("{corrupt-json", encoding="utf-8")
    bot_config.risk.state_file = str(corrupt_state)
    rm_cor = RiskManager(bot_config.risk, bot_config.session, state_context="paper:SPY:corrupt")
    assert rm_cor.persistence_degraded is True
    assert rm_cor.kill_switch_active is True
    cor_submitted: list[Any] = []

    class _CorruptFlattenTrading:
        def get_calendar(self, _r):
            return [SimpleNamespace(date=date(2026, 5, 11), open=make_et_dt(2026, 5, 11, 9, 30), close=make_et_dt(2026, 5, 11, 16, 0))]

        def get_orders(self, _r=None):
            return []

        def get_all_positions(self):
            return (
                []
                if cor_submitted
                else [SimpleNamespace(symbol=sym, qty="1", avg_entry_price="2.00", current_price="2.05", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")]
            )

        def submit_order(self, req):
            cor_submitted.append(req)
            return SimpleNamespace(id="flat-cor-1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.05")

        def get_order_by_id(self, oid: str):
            return SimpleNamespace(id=oid, symbol=sym, side=OrderSide.SELL, status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.05")

    bot_cor = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_cor,
        executor=OptionsExecutor(
            bot_config,
            trading_client=_CorruptFlattenTrading(),  # type: ignore[arg-type]
            option_data_client=SimpleNamespace(get_option_latest_quote=lambda _r: {sym: SimpleNamespace(bid_price=2.03, ask_price=2.07, bid_size=10, ask_size=10, timestamp=None)}),  # type: ignore[arg-type]
            risk_manager=rm_cor,
        ),
        clock=lambda: make_et_dt(2026, 5, 11, 15, 31),
    )
    bot_cor.data_stream.run = lambda ev: asyncio.sleep(0)  # type: ignore[method-assign]
    bot_cor.config.watchdog_interval_seconds = 10.0
    await bot_cor.run(asyncio.Event())
    assert len(cor_submitted) == 1
    assert rm_cor.flattened_today is True
    assert rm_cor.kill_switch_active is True
    assert corrupt_state.read_text(encoding="utf-8") == "{corrupt-json"


@pytest.mark.asyncio
async def test_pr_review_round_7_unknown_basis_reconcile_and_startup_replay_errors(bot_config, tmp_path) -> None:
    from trading_1m.models import ExecutionResult

    sym = "SPY260511C00500000"

    # 1. Reconciled exit for an unknown-basis tracked position books no PnL and keeps the entry gate closed
    rm = RiskManager(RiskConfig(state_file=str(tmp_path / "unk_recon.json")), bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    rm.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=0.0,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
            basis_known=False,
        )
    )
    rm.register_unresolved_order(
        "k-unk",
        symbol=sym,
        side="sell",
        qty=1,
        order_id="o-unk",
        is_exit=True,
    )
    positions_checked: list[bool] = []

    def _positions_after_settlement():
        positions_checked.append((sym not in rm.open_positions) and ("k-unk" not in rm.unresolved_orders))
        return []

    ex = OptionsExecutor(
        bot_config,
        trading_client=SimpleNamespace(get_all_positions=_positions_after_settlement),  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm,
    )

    async def _fake_reconcile(*, now_et=None):
        return [
            (
                "k-unk",
                ExecutionResult(
                    success=True,
                    symbol=sym,
                    side="sell",
                    requested_qty=1,
                    filled_qty=1,
                    avg_fill_price=2.40,
                    order_id="o-unk",
                    status="filled",
                    attempts=1,
                ),
                {"entry_price": None, "direction": 1, "is_exit": True},
            )
        ]

    ex.reconcile_unresolved_orders = _fake_reconcile  # type: ignore[method-assign]
    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=ex,
        clock=lambda: make_et_dt(2026, 5, 11, 10, 10),
    )
    assert await bot.reconcile_broker_positions() is True
    assert positions_checked == [True]
    assert rm.realized_pnl_usd == 0.0
    assert sym not in rm.open_positions
    assert rm.has_unknown_pnl is True
    assert rm.check_entry_allowed(make_et_dt(2026, 5, 11, 10, 11), 1.00)[0] is False

    # 1b. Prior-session unknown-basis exit settles exposure and retires unresolved key without blocking today's entries
    rm_prev = RiskManager(RiskConfig(state_file=str(tmp_path / "unk_prev.json")), bot_config.session)
    rm_prev.reset_session(date(2026, 5, 11))
    rm_prev.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=0.0,
            entry_time=make_et_dt(2026, 5, 10, 15, 0),
            basis_known=False,
        )
    )
    rm_prev.reset_session(date(2026, 5, 11))
    rm_prev.register_unresolved_order("k-prev", symbol=sym, side="sell", qty=1, order_id="o-prev", is_exit=True)
    ex_prev = OptionsExecutor(
        bot_config,
        trading_client=SimpleNamespace(get_all_positions=lambda: []),  # type: ignore[arg-type]
        option_data_client=SimpleNamespace(),  # type: ignore[arg-type]
        risk_manager=rm_prev,
    )

    async def _fake_prev_reconcile(*, now_et=None):
        return [
            (
                "k-prev",
                ExecutionResult(
                    success=True,
                    symbol=sym,
                    side="sell",
                    requested_qty=1,
                    filled_qty=1,
                    avg_fill_price=2.40,
                    order_id="o-prev",
                    status="filled",
                    attempts=1,
                    filled_at=make_et_dt(2026, 5, 10, 15, 30),
                ),
                {"entry_price": None, "direction": 1, "is_exit": True},
            )
        ]

    ex_prev.reconcile_unresolved_orders = _fake_prev_reconcile  # type: ignore[method-assign]
    bot_prev = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_prev,
        executor=ex_prev,
        clock=lambda: make_et_dt(2026, 5, 11, 10, 10),
    )
    assert await bot_prev.reconcile_broker_positions() is True
    assert sym not in rm_prev.open_positions
    assert "k-prev" not in rm_prev.unresolved_orders
    assert rm_prev.has_unknown_pnl is False
    assert rm_prev.check_entry_allowed(make_et_dt(2026, 5, 11, 10, 11), 1.00)[0] is True

    # 2. A TypeError raised during startup replay propagates instead of being retried on an emptied buffer
    rm_err = RiskManager(bot_config.risk, bot_config.session)
    rm_err.reset_session(date(2026, 5, 11))
    bot_err = TradingBot(
        bot_config,
        dry_run=True,
        risk_manager=rm_err,
        clock=lambda: make_et_dt(2026, 5, 11, 10, 5),
    )
    flush_calls: list[int] = []

    async def _boom_flush(on_before_flush=None, *, shutdown_event=None):
        flush_calls.append(1)
        raise TypeError("historical normalization failed")

    async def _noop_seed(*, now_et=None):
        return 0

    bot_err.seed_session_indicators = _noop_seed  # type: ignore[method-assign]
    bot_err.data_stream.flush_buffered_bars = _boom_flush  # type: ignore[method-assign]
    bot_err.data_stream.run = lambda ev: asyncio.sleep(0)  # type: ignore[method-assign]
    bot_err.config.watchdog_interval_seconds = 10.0
    with pytest.raises(TypeError):
        await bot_err.run(asyncio.Event())
    assert flush_calls == [1]


@pytest.mark.asyncio
async def test_dry_run_uses_live_contract_selection_and_mtm(bot_config, caplog) -> None:
    from trading_1m.models import OptionContractCandidate, OptionQuote

    bot_config.indicators.rvol_min_periods = 2
    bot_config.strategy.min_bars_since_open = 2
    bot_config.strategy.rvol_threshold = 1.2
    bot_config.options.slippage_offset = 0.01

    live_sym = "SPY260511C00500000"
    cand = OptionContractCandidate(
        symbol=live_sym,
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        strike_price=500.0,
        expiration_date=date(2026, 5, 11),
        open_interest=2500,
        dte=0,
    )
    entry_quote = OptionQuote(
        symbol=live_sym,
        bid_price=2.10,
        ask_price=2.14,
        bid_size=20,
        ask_size=20,
        timestamp=make_et_dt(2026, 5, 11, 9, 32),
    )
    mtm_quote = OptionQuote(
        symbol=live_sym,
        bid_price=2.38,
        ask_price=2.42,
        bid_size=20,
        ask_size=20,
        timestamp=make_et_dt(2026, 5, 11, 9, 33),
    )

    class _LiveReadOnlyExecutor:
        def __init__(self) -> None:
            self.select_calls = 0
            self.quote_calls: list[list[str]] = []
            self.has_broker_mutation = False

        async def select_contract(self, contract_type, spot_price, session_date):
            self.select_calls += 1
            return cand, entry_quote

        async def get_latest_quotes(self, symbols):
            self.quote_calls.append(list(symbols))
            return {live_sym: mtm_quote}

    exec_mock = _LiveReadOnlyExecutor()
    cur_ts = [make_et_dt(2026, 5, 11, 9, 30)]
    bot = TradingBot(
        bot_config,
        dry_run=True,
        executor=exec_mock,  # type: ignore[arg-type]
        clock=lambda: cur_ts[0],
    )
    with caplog.at_level("INFO", logger="trading_1m"):
        # Bar 1-2: warmup below VWAP
        for i, c in enumerate([499.8, 499.6]):
            ts = make_et_dt(2026, 5, 11, 9, 30 + i)
            cur_ts[0] = ts
            await bot.handle_bar(make_bar(ts, open_=500.0, high=500.1, low=499.5, close=c, volume=1000.0, vwap=500.0))

        # Bar 3: VWAP reclaim with RVOL spike -> live contract selected
        ts3 = make_et_dt(2026, 5, 11, 9, 32)
        cur_ts[0] = ts3
        await bot.handle_bar(make_bar(ts3, open_=499.7, high=500.3, low=499.6, close=500.2, volume=2000.0, vwap=500.0))

        assert exec_mock.select_calls == 1
        assert live_sym in bot.risk_manager.open_positions
        pos = bot.risk_manager.open_positions[live_sym]
        assert pos.entry_price == pytest.approx(2.13)
        assert any(live_sym in rec.message and "mid=2.12" in rec.message for rec in caplog.records)

        # Bar 4: open dry-run position marks to live quote mid (2.40)
        ts4 = make_et_dt(2026, 5, 11, 9, 33)
        cur_ts[0] = ts4
        await bot.handle_bar(make_bar(ts4, open_=500.4, high=500.6, low=500.2, close=500.5, volume=1000.0, vwap=500.2))
        assert exec_mock.quote_calls == [[live_sym]]
        assert pos.current_price == pytest.approx(2.40)


@pytest.mark.asyncio
async def test_dry_run_falls_back_to_150_when_offline_or_unconfigured(bot_config) -> None:
    from pydantic import SecretStr

    bot_config.indicators.rvol_min_periods = 2
    bot_config.strategy.min_bars_since_open = 2
    bot_config.strategy.rvol_threshold = 1.2

    # Case 1: unconfigured credentials -> $1.50 fallback without calling executor
    bot_config.broker.api_key_id = SecretStr("")
    bot_config.broker.api_secret_key = SecretStr("")
    cur_ts = [make_et_dt(2026, 5, 11, 9, 30)]
    bot_unconf = TradingBot(bot_config, dry_run=True, clock=lambda: cur_ts[0])
    for i, c in enumerate([499.8, 499.6]):
        ts = make_et_dt(2026, 5, 11, 9, 30 + i)
        cur_ts[0] = ts
        await bot_unconf.handle_bar(make_bar(ts, open_=500.0, high=500.1, low=499.5, close=c, volume=1000.0, vwap=500.0))
    ts3 = make_et_dt(2026, 5, 11, 9, 32)
    cur_ts[0] = ts3
    await bot_unconf.handle_bar(make_bar(ts3, open_=499.7, high=500.3, low=499.6, close=500.2, volume=2000.0, vwap=500.0))
    assert len(bot_unconf.risk_manager.open_positions) == 1
    pos1 = next(iter(bot_unconf.risk_manager.open_positions.values()))
    assert pos1.entry_price == pytest.approx(1.50)

    # Case 2: offline/failing select_contract -> $1.50 fallback
    class _FailingExecutor:
        has_broker_mutation = False

        async def select_contract(self, contract_type, spot_price, session_date):
            raise ConnectionError("offline")

        async def get_latest_quotes(self, symbols):
            raise ConnectionError("offline")

    cur_ts2 = [make_et_dt(2026, 5, 11, 9, 30)]
    bot_off = TradingBot(
        bot_config,
        dry_run=True,
        executor=_FailingExecutor(),  # type: ignore[arg-type]
        clock=lambda: cur_ts2[0],
    )
    for i, c in enumerate([499.8, 499.6]):
        ts = make_et_dt(2026, 5, 11, 9, 30 + i)
        cur_ts2[0] = ts
        await bot_off.handle_bar(make_bar(ts, open_=500.0, high=500.1, low=499.5, close=c, volume=1000.0, vwap=500.0))
    cur_ts2[0] = ts3
    await bot_off.handle_bar(make_bar(ts3, open_=499.7, high=500.3, low=499.6, close=500.2, volume=2000.0, vwap=500.0))
    assert len(bot_off.risk_manager.open_positions) == 1
    pos2 = next(iter(bot_off.risk_manager.open_positions.values()))
    assert pos2.entry_price == pytest.approx(1.50)


def test_trailing_and_position_monitor_config_env_overrides(tmp_path, monkeypatch) -> None:
    from trading_1m.config import load_config

    env_file = tmp_path / ".env"
    env_file.write_text(
        "APCA_API_KEY_ID=k\n"
        "APCA_API_SECRET_KEY=s\n"
        "BREAKEVEN_TRIGGER_PCT=0.10\n"
        "TRAILING_STOP_ACTIVATION_PCT=0.20\n"
        "TRAILING_STOP_DISTANCE_PCT=0.07\n"
        "POSITION_MONITOR_INTERVAL_SECONDS=1.5\n",
        encoding="utf-8",
    )
    for k in (
        "BREAKEVEN_TRIGGER_PCT",
        "TRAILING_STOP_ACTIVATION_PCT",
        "TRAILING_STOP_DISTANCE_PCT",
        "POSITION_MONITOR_INTERVAL_SECONDS",
    ):
        monkeypatch.delenv(k, raising=False)
    cfg = load_config(env_file, require_credentials=True)
    assert cfg.strategy.breakeven_trigger_pct == pytest.approx(0.10)
    assert cfg.strategy.trailing_stop_activation_pct == pytest.approx(0.20)
    assert cfg.strategy.trailing_stop_distance_pct == pytest.approx(0.07)
    assert cfg.position_monitor_interval_seconds == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_position_monitor_subminute_exit_and_flatten_preemption(bot_config) -> None:
    from alpaca.trading.enums import OrderSide
    from trading_1m.models import ExecutionResult, ManagedPosition, OptionQuote

    bot_config.strategy.option_stop_loss_pct = 0.15
    bot_config.strategy.trailing_stop_activation_pct = 0.18
    bot_config.strategy.trailing_stop_distance_pct = 0.08
    bot_config.position_monitor_interval_seconds = 2.0

    # 1. Sub-minute batched quote polling triggers trailing stop & stop-loss without waiting for 1m bar
    sym1 = "SPY260511C00500000"
    sym2 = "SPY260511P00500000"
    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    rm.record_position_opened(
        ManagedPosition(
            symbol=sym1,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    rm.record_position_opened(
        ManagedPosition(
            symbol=sym2,
            underlying_symbol="SPY",
            contract_type=OptionSideType.PUT,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )

    quote_batches: list[list[str]] = []
    exit_calls: list[tuple[str, bool]] = []
    current_quotes = {
        sym1: OptionQuote(symbol=sym1, bid_price=2.39, ask_price=2.41, bid_size=10, ask_size=10),
        sym2: OptionQuote(symbol=sym2, bid_price=1.99, ask_price=2.01, bid_size=10, ask_size=10),
    }

    class _MonitorExecutor:
        has_broker_mutation = False

        async def get_latest_quotes(self, symbols):
            quote_batches.append(list(symbols))
            return {s: current_quotes[s] for s in symbols if s in current_quotes}

        async def execute_limit_order(self, *, symbol, qty, side, urgent=False, is_stop_out=False, **kwargs):
            exit_calls.append((symbol, is_stop_out))
            return ExecutionResult(
                success=True,
                symbol=symbol,
                side=side.value,
                requested_qty=qty,
                filled_qty=qty,
                avg_fill_price=current_quotes[symbol].bid_price,
                order_id=f"ord-{symbol}",
                status="filled",
                attempts=1,
                filled_at=make_et_dt(2026, 5, 11, 10, 0, 12),
            )

        async def get_session_calendar(self, _d):
            return None

        async def flatten_all_positions(self):
            return True, []

    cur_ts = [make_et_dt(2026, 5, 11, 10, 0, 5)]
    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=_MonitorExecutor(),  # type: ignore[arg-type]
        clock=lambda: cur_ts[0],
    )
    bot._schedule_checked_date = date(2026, 5, 11)

    # Tick 1: sym1 hits +20% (activates trailing stop), sym2 flat -> 1 batched request, 0 exits
    await bot.position_monitor_tick()
    assert len(quote_batches) == 1
    assert set(quote_batches[0]) == {sym1, sym2}
    assert rm.open_positions[sym1].trailing_stop_active is True
    assert exit_calls == []

    # Tick 2 (12s later, intra-minute): sym1 drops to 2.18 (-9.2% from 2.40 HWM), sym2 drops to 1.65 (-17.5% <= -15% SL)
    cur_ts[0] = make_et_dt(2026, 5, 11, 10, 0, 17)
    current_quotes[sym1] = OptionQuote(symbol=sym1, bid_price=2.17, ask_price=2.19, bid_size=10, ask_size=10)
    current_quotes[sym2] = OptionQuote(symbol=sym2, bid_price=1.64, ask_price=1.66, bid_size=10, ask_size=10)
    await bot.position_monitor_tick()
    assert len(quote_batches) == 2
    assert set(exit_calls) == {(sym1, False), (sym2, True)}
    assert rm.open_positions == {}

    # Tick 3 when flat: 0 quote requests emitted
    await bot.position_monitor_tick()
    assert len(quote_batches) == 2

    # 2. 15:30 ET flatten preempts in-flight monitor quote polling without blocking
    rm_flat = RiskManager(bot_config.risk, bot_config.session)
    rm_flat.reset_session(date(2026, 5, 11))
    rm_flat.record_position_opened(
        ManagedPosition(
            symbol=sym1,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 15, 10),
        )
    )
    poll_started = asyncio.Event()
    flatten_called = asyncio.Event()

    class _SlowQuoteFlattenExec:
        has_broker_mutation = False

        async def get_latest_quotes(self, symbols):
            poll_started.set()
            await asyncio.sleep(5.0)
            return {}

        async def get_session_calendar(self, _d):
            return None

        async def flatten_all_positions(self):
            flatten_called.set()
            return True, []

    flat_clock = [make_et_dt(2026, 5, 11, 15, 29, 59)]
    bot_flat = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm_flat,
        executor=_SlowQuoteFlattenExec(),  # type: ignore[arg-type]
        clock=lambda: flat_clock[0],
    )
    bot_flat._schedule_checked_date = date(2026, 5, 11)

    monitor_coro = asyncio.create_task(bot_flat.position_monitor_tick())
    await asyncio.wait_for(poll_started.wait(), timeout=1.0)
    flat_clock[0] = make_et_dt(2026, 5, 11, 15, 30, 0)
    await asyncio.wait_for(bot_flat.watchdog_tick(), timeout=1.0)
    await asyncio.wait_for(monitor_coro, timeout=1.0)
    assert flatten_called.is_set()
    assert rm_flat.flattened_today is True


@pytest.mark.asyncio
async def test_position_monitor_triggers_daily_loss_exit_and_respects_rate_budget(bot_config) -> None:
    from trading_1m.models import ExecutionResult, ManagedPosition, OptionQuote

    # Default interval 2.0s -> <= 30 req/min
    assert 60.0 / bot_config.position_monitor_interval_seconds <= 30.0

    bot_config.risk.max_daily_loss_usd = 100.0
    bot_config.strategy.option_stop_loss_pct = 0.50
    sym = "SPY260511C00500000"
    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(date(2026, 5, 11))
    rm.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=2,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    exits: list[tuple[str, bool]] = []

    class _DailyLossExec:
        has_broker_mutation = False

        async def get_latest_quotes(self, symbols):
            # -0.60 * 2 * 100 = -$120 unrealized loss > $100 daily limit
            return {sym: OptionQuote(symbol=sym, bid_price=1.39, ask_price=1.41, bid_size=10, ask_size=10)}

        async def execute_limit_order(self, *, symbol, qty, side, is_stop_out=False, **kwargs):
            exits.append((symbol, is_stop_out))
            return ExecutionResult(
                success=True,
                symbol=symbol,
                side=side.value,
                requested_qty=qty,
                filled_qty=qty,
                avg_fill_price=1.39,
                order_id="ord-dl",
                status="filled",
                attempts=1,
                filled_at=make_et_dt(2026, 5, 11, 10, 0, 4),
            )

    bot = TradingBot(
        bot_config,
        dry_run=False,
        risk_manager=rm,
        executor=_DailyLossExec(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 10, 0, 4),
    )
    bot._schedule_checked_date = date(2026, 5, 11)
    await bot.position_monitor_tick()
    assert exits == [(sym, True)]
    assert rm.open_positions == {}


@pytest.mark.asyncio
async def test_live_iex_warning_logged_on_startup_and_regime_env_config(bot_config, tmp_path, caplog, monkeypatch) -> None:
    from trading_1m.config import DataFeedChoice, load_config

    env_file = tmp_path / ".env"
    env_file.write_text(
        "APCA_API_KEY_ID=k\n"
        "APCA_API_SECRET_KEY=s\n"
        "PAPER=false\n"
        "ALLOW_LIVE_TRADING=true\n"
        "DATA_FEED=IEX\n"
        "RVOL_MODE=rolling\n"
        "MAX_VWAP_CROSSES_30M=3\n"
        "REQUIRE_HTF_TREND_ALIGNMENT=false\n"
        "VWAP_STOP_ATR_BUFFER=0.75\n"
        "MACRO_BLACKOUT_WINDOWS_ET=08:25-08:40,13:55-14:30\n",
        encoding="utf-8",
    )
    for k in (
        "PAPER",
        "ALLOW_LIVE_TRADING",
        "DATA_FEED",
        "RVOL_MODE",
        "MAX_VWAP_CROSSES_30M",
        "REQUIRE_HTF_TREND_ALIGNMENT",
        "VWAP_STOP_ATR_BUFFER",
        "MACRO_BLACKOUT_WINDOWS_ET",
    ):
        monkeypatch.delenv(k, raising=False)

    cfg = load_config(env_file, require_credentials=True)
    assert cfg.broker.paper is False
    assert cfg.broker.data_feed == DataFeedChoice.IEX
    assert cfg.strategy.rvol_mode == "rolling"
    assert cfg.strategy.max_vwap_crosses_30m == 3
    assert cfg.strategy.require_htf_trend_alignment is False
    assert cfg.strategy.vwap_stop_atr_buffer == pytest.approx(0.75)
    assert len(cfg.strategy.macro_blackout_windows_et) == 2

    bot_config.broker.paper = False
    bot_config.broker.allow_live_trading = True
    bot_config.broker.data_feed = DataFeedChoice.IEX
    bot_config.risk.state_file = None

    class _NoopExec:
        has_broker_mutation = False

        async def get_session_calendar(self, _d):
            return None

        async def flatten_all_positions(self):
            return True, []

        async def reconcile_unresolved_orders(self, **_kw):
            return []

        async def _call_with_retry(self, _name, fn, *a, **kw):
            return fn(*a, **kw)

        async def drain_inflight_tasks(self):
            return []

        def pop_completed_unacknowledged_mutations(self):
            return []

        async def cancel_and_confirm_all_open_orders_detailed(self):
            return True, [], {}, {}

        trading_client = SimpleNamespace(get_all_positions=lambda: [])

    class _NoopStream:
        history_degraded = False

        async def run(self, _ev):
            return None

    bot = TradingBot(
        bot_config,
        dry_run=False,
        executor=_NoopExec(),  # type: ignore[arg-type]
        data_stream=_NoopStream(),  # type: ignore[arg-type]
        clock=lambda: make_et_dt(2026, 5, 11, 15, 35),
    )
    with caplog.at_level("WARNING", logger="trading_1m"):
        await bot.run(asyncio.Event())
    assert any("DATA_FEED=IEX" in r.message and "DATA_FEED=SIP" in r.message for r in caplog.records)


def test_delta_staleness_and_risk_sizing_config_env_overrides(tmp_path, monkeypatch) -> None:
    from datetime import time
    from trading_1m.config import OptionsExecutionConfig, load_config

    env_file = tmp_path / ".env"
    env_file.write_text(
        "APCA_API_KEY_ID=k\n"
        "APCA_API_SECRET_KEY=s\n"
        "TARGET_DELTA=0.45\n"
        "MIN_DELTA=0.30\n"
        "MAX_DELTA=0.60\n"
        "MAX_QUOTE_AGE_SECONDS=6.5\n"
        "ROLL_TO_1DTE_AFTER_ET=14:00\n"
        "SIZING_MODE=notional\n"
        "RISK_PER_TRADE_USD=150.0\n",
        encoding="utf-8",
    )
    for k in (
        "TARGET_DELTA",
        "MIN_DELTA",
        "MAX_DELTA",
        "MAX_QUOTE_AGE_SECONDS",
        "ROLL_TO_1DTE_AFTER_ET",
        "SIZING_MODE",
        "RISK_PER_TRADE_USD",
    ):
        monkeypatch.delenv(k, raising=False)

    cfg = load_config(env_file, require_credentials=True)
    assert cfg.options.target_delta == pytest.approx(0.45)
    assert cfg.options.min_delta == pytest.approx(0.30)
    assert cfg.options.max_delta == pytest.approx(0.60)
    assert cfg.options.max_quote_age_seconds == pytest.approx(6.5)
    assert cfg.options.roll_to_1dte_after_et == time(14, 0)
    assert cfg.risk.sizing_mode == "notional"
    assert cfg.risk.risk_per_trade_usd == pytest.approx(150.0)

    with pytest.raises(ValueError, match="target_delta"):
        OptionsExecutionConfig(target_delta=0.80, min_delta=0.35, max_delta=0.65)


async def test_position_monitor_rechecks_flatten_deadline_after_quote_fetch(bot_config, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    before = make_et_dt(2026, 5, 11, 15, 29, 59)
    deadline = make_et_dt(2026, 5, 11, 15, 30)
    current = before
    symbol = "SPY260511C00500000"
    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.reset_session(before.date())
    position = ManagedPosition(
        symbol=symbol,
        underlying_symbol="SPY",
        contract_type=OptionSideType.CALL,
        qty=1,
        entry_price=2.0,
        entry_time=before,
    )
    rm.record_position_opened(position)
    flatten = AsyncMock(return_value=(True, []))
    executor = SimpleNamespace(flatten_all_positions=flatten)
    bot = TradingBot(bot_config, risk_manager=rm, executor=executor, clock=lambda: current)

    async def fetch_marks(symbols):
        nonlocal current
        assert symbols == [symbol]
        assert not bot._bar_lock.locked()
        current = deadline
        return {symbol: 1.0}  # Would trigger an ordinary stop if applied.

    ordinary_exit = AsyncMock()
    monkeypatch.setattr(bot, "_fetch_position_marks", fetch_marks)
    monkeypatch.setattr(bot, "_handle_exit", ordinary_exit)

    await bot.position_monitor_tick()

    flatten.assert_awaited_once()
    ordinary_exit.assert_not_awaited()
    assert rm.flattened_today
    assert position.current_price is None
