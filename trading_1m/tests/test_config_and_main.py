"""Unit tests for config loading/validation and end-to-end TradingBot orchestration."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from alpaca.trading.enums import ContractType, OrderSide, OrderStatus
from pydantic import ValidationError

from trading_1m.config import BrokerConfig, DataFeedChoice, load_config
from trading_1m.main import TradingBot, setup_logging
from trading_1m.models import OptionSideType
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

    setup_logging(bot_config.logging)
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
