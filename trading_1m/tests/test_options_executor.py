"""Unit tests for OptionsExecutor contract selection, limit order replace, and retries."""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import AssetClass, ContractType, OrderSide, OrderStatus
from alpaca.trading.requests import LimitOrderRequest, ReplaceOrderRequest

from trading_1m.config import RiskConfig
from trading_1m.models import ManagedPosition, OptionQuote, OptionSideType
from trading_1m.options_executor import OptionsExecutor, compute_limit_price
from trading_1m.risk_manager import RiskManager

from conftest import make_et_dt


def _make_contract(
    symbol: str,
    *,
    ctype: ContractType,
    strike: float,
    exp_date: date,
    oi: str = "1200",
    tradable: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=symbol,
        underlying_symbol="SPY",
        type=ctype,
        strike_price=strike,
        expiration_date=exp_date,
        open_interest=oi,
        tradable=tradable,
    )


def _make_quote(bid: float, ask: float, bid_size: int = 10, ask_size: int = 10) -> SimpleNamespace:
    return SimpleNamespace(
        bid_price=bid,
        ask_price=ask,
        bid_size=bid_size,
        ask_size=ask_size,
        timestamp=None,
    )


class _FakeTradingClient:
    def __init__(self, contracts: list[SimpleNamespace]) -> None:
        self.contracts = contracts
        self.get_contracts_calls = 0
        self.submitted_orders: list[LimitOrderRequest] = []
        self.replaced_orders: list[tuple[str, ReplaceOrderRequest]] = []
        self.canceled_ids: list[str] = []
        self.cancel_all_calls = 0
        self.close_position_calls = 0
        self.order_snapshots: dict[str, list[SimpleNamespace]] = {}
        self.positions: list[SimpleNamespace] = []
        self.error_on_contracts: list[Exception] = []

    def get_option_contracts(self, _req):
        self.get_contracts_calls += 1
        if self.error_on_contracts:
            raise self.error_on_contracts.pop(0)
        return SimpleNamespace(option_contracts=self.contracts, next_page_token=None)

    def submit_order(self, req: LimitOrderRequest):
        assert isinstance(req, LimitOrderRequest), "Only LimitOrderRequest is allowed!"
        self.submitted_orders.append(req)
        oid = f"ord-{len(self.submitted_orders)}"
        return SimpleNamespace(id=oid, status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None)

    def get_order_by_id(self, order_id: str):
        queue = self.order_snapshots.get(order_id, [])
        if len(queue) > 1:
            return queue.pop(0)
        if queue:
            return queue[0]
        return SimpleNamespace(id=order_id, status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None)

    def replace_order_by_id(self, order_id: str, order_data: ReplaceOrderRequest):
        self.replaced_orders.append((order_id, order_data))
        new_id = f"{order_id}-r{len(self.replaced_orders)}"
        return SimpleNamespace(id=new_id, status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None)

    def cancel_order_by_id(self, order_id: str):
        self.canceled_ids.append(order_id)
        prior = self.order_snapshots.get(order_id, [])
        last_snap = prior[-1] if prior else None
        filled_qty = getattr(last_snap, "filled_qty", "0") if last_snap is not None else "0"
        filled_avg_price = getattr(last_snap, "filled_avg_price", None) if last_snap is not None else None
        self.order_snapshots[order_id] = [
            SimpleNamespace(
                id=order_id,
                status=OrderStatus.CANCELED,
                filled_qty=filled_qty,
                filled_avg_price=filled_avg_price,
            )
        ]

    def cancel_orders(self):
        self.cancel_all_calls += 1
        return []

    def get_orders(self, _req=None):
        return []

    def get_all_positions(self):
        return self.positions

    def close_position(self, *_args, **_kwargs):
        self.close_position_calls += 1
        raise AssertionError("close_position() must never be used for options!")


class _FakeOptionDataClient:
    def __init__(self, quotes_by_symbol: dict[str, SimpleNamespace]) -> None:
        self.quotes_by_symbol = quotes_by_symbol
        self.quote_calls = 0

    def get_option_latest_quote(self, req):
        self.quote_calls += 1
        return {
            sym: self.quotes_by_symbol[sym]
            for sym in req.symbol_or_symbols
            if sym in self.quotes_by_symbol
        }


@pytest.mark.asyncio
async def test_select_contract_filters_dte_strike_oi_spread_and_caches(bot_config) -> None:
    session_day = date(2026, 5, 11)
    next_day = date(2026, 5, 12)
    contracts = [
        # Illiquid (OI too low)
        _make_contract("SPY260511C00500000_LOWOI", ctype=ContractType.CALL, strike=500.0, exp_date=session_day, oi="100"),
        # Wide spread 500C
        _make_contract("SPY260511C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=session_day, oi="2500"),
        # Tight spread 499C (1-strike ITM)
        _make_contract("SPY260511C00499000", ctype=ContractType.CALL, strike=499.0, exp_date=session_day, oi="1800"),
        # 1DTE 500C
        _make_contract("SPY260512C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=next_day, oi="3000"),
    ]
    quotes = {
        "SPY260511C00500000": _make_quote(1.80, 2.20),  # spread 0.40 > max 0.10 -> rejected
        "SPY260511C00499000": _make_quote(2.45, 2.51),  # spread 0.06, 2.4% -> accepted
        "SPY260512C00500000": _make_quote(2.90, 2.96),
    }

    trading = _FakeTradingClient(contracts)
    opt_data = _FakeOptionDataClient(quotes)
    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_data)

    selected = await executor.select_contract(OptionSideType.CALL, spot_price=500.2, session_date=session_day)
    assert selected is not None
    cand, quote = selected
    assert cand.symbol == "SPY260511C00499000"
    assert quote.mid_price == pytest.approx(2.48)
    assert trading.get_contracts_calls == 1

    # Second call same day hits cache
    bot_config.options.target_dte = 1
    selected_1dte = await executor.select_contract(OptionSideType.CALL, spot_price=500.2, session_date=session_day)
    assert selected_1dte is not None
    assert selected_1dte[0].symbol == "SPY260512C00500000"
    assert trading.get_contracts_calls == 1


@pytest.mark.asyncio
async def test_select_contract_itm1_ranking(bot_config) -> None:
    session_day = date(2026, 5, 11)
    bot_config.options.strike_selection = "ITM_1"
    contracts = [
        _make_contract("SPY260511P00500000", ctype=ContractType.PUT, strike=500.0, exp_date=session_day, oi="1500"),
        _make_contract("SPY260511P00501000", ctype=ContractType.PUT, strike=501.0, exp_date=session_day, oi="1500"),
    ]
    quotes = {
        "SPY260511P00500000": _make_quote(2.00, 2.04),
        "SPY260511P00501000": _make_quote(2.60, 2.64),
    }
    executor = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient(contracts),
        option_data_client=_FakeOptionDataClient(quotes),
    )
    selected = await executor.select_contract(OptionSideType.PUT, spot_price=500.2, session_date=session_day)
    assert selected is not None
    # For PUT at spot 500.2, 501 is strictly ITM
    assert selected[0].symbol == "SPY260511P00501000"


@pytest.mark.asyncio
async def test_execute_limit_order_replaces_on_timeout_and_fills(bot_config) -> None:
    bot_config.options.slippage_offset = 0.01
    bot_config.options.max_order_replaces = 2
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.02

    trading = _FakeTradingClient([])
    trading.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
    ]
    trading.order_snapshots["ord-1-r1"] = [
        SimpleNamespace(id="ord-1-r1", status=OrderStatus.FILLED, filled_qty="2", filled_avg_price="2.02"),
    ]
    opt_data = _FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)})

    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_data)
    res = await executor.execute_limit_order(
        symbol="SPY260511C00500000",
        qty=2,
        side=OrderSide.BUY,
    )

    assert res.success is True
    assert res.filled_qty == 2
    assert res.avg_fill_price == pytest.approx(2.02)
    assert res.attempts == 2
    # First limit price = mid (2.01) + 0.01 = 2.02
    assert trading.submitted_orders[0].limit_price == pytest.approx(2.02)
    # Replace stepped limit price = mid (2.01) + 0.02 = 2.03
    assert trading.replaced_orders[0][1].limit_price == pytest.approx(2.03)


@pytest.mark.asyncio
async def test_execute_limit_order_cancels_after_exhausted_replaces_with_partial_fill(bot_config) -> None:
    bot_config.options.max_order_replaces = 1
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.02

    trading = _FakeTradingClient([])
    trading.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
    ]
    trading.order_snapshots["ord-1-r1"] = [
        SimpleNamespace(id="ord-1-r1", status=OrderStatus.PARTIALLY_FILLED, filled_qty="1", filled_avg_price="2.02"),
    ]
    opt_data = _FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)})

    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_data)
    res = await executor.execute_limit_order(
        symbol="SPY260511C00500000",
        qty=3,
        side=OrderSide.BUY,
    )

    assert res.success is False
    assert res.filled_qty == 1
    assert res.avg_fill_price == pytest.approx(2.02)
    assert trading.canceled_ids == ["ord-1-r1"]


@pytest.mark.asyncio
async def test_rate_limit_429_retries_and_recovers(bot_config) -> None:
    bot_config.risk.rate_limit_max_retries = 2
    http_err = SimpleNamespace(response=SimpleNamespace(status_code=429, headers={"Retry-After": "0.01"}))
    rate_err = APIError("rate limited", http_error=http_err)

    trading = _FakeTradingClient([
        _make_contract("SPY260511C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=date(2026, 5, 11))
    ])
    trading.error_on_contracts = [rate_err]
    rm = RiskManager(bot_config.risk, bot_config.session)
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm,
    )

    cands = await executor.refresh_contract_cache(date(2026, 5, 11), 500.0)
    assert len(cands) == 1
    assert trading.get_contracts_calls == 2
    assert rm.consecutive_api_errors == 0
    assert rm.kill_switch_active is False


@pytest.mark.asyncio
async def test_flatten_all_positions_uses_limit_orders_only(bot_config) -> None:
    class _ScopedFlattenTrading(_FakeTradingClient):
        def __init__(self) -> None:
            super().__init__([])
            self.open_polls = 0

        def get_orders(self, _req=None):
            self.open_polls += 1
            if self.open_polls == 1:
                return [
                    SimpleNamespace(
                        id="open-opt-1",
                        symbol="SPY260511C00500000",
                        asset_class=AssetClass.US_OPTION,
                    )
                ]
            return []

    trading = _ScopedFlattenTrading()
    trading.positions = [
        SimpleNamespace(symbol="SPY260511C00500000", qty="2", asset_class=AssetClass.US_OPTION),
        SimpleNamespace(symbol="AAPL", qty="10", asset_class=AssetClass.US_EQUITY),  # ignored non-SPY option
    ]
    trading.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="2", filled_avg_price="1.99"),
    ]
    opt_data = _FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.02)})

    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_data)
    all_flat, results = await executor.flatten_all_positions()

    assert all_flat is True
    assert trading.canceled_ids == ["open-opt-1"]
    assert trading.cancel_all_calls == 0  # never calls account-wide cancel_orders when get_orders exists
    assert trading.close_position_calls == 0
    assert len(results) == 1
    assert trading.submitted_orders[0].side == OrderSide.SELL
    assert trading.submitted_orders[0].limit_price == pytest.approx(1.99)


def test_compute_limit_price_respects_bbo_and_tick_size() -> None:
    q = OptionQuote(symbol="SPY260511C00500000", bid_price=1.98, ask_price=2.04, bid_size=10, ask_size=10)
    # mid = 2.01
    assert compute_limit_price(q, OrderSide.BUY, 0.01) == pytest.approx(2.02)
    assert compute_limit_price(q, OrderSide.BUY, 0.10) == pytest.approx(2.04)  # capped at ask
    assert compute_limit_price(q, OrderSide.BUY, 0.01, aggressive=True) == pytest.approx(2.04)
    assert compute_limit_price(q, OrderSide.SELL, 0.01) == pytest.approx(2.00)
    assert compute_limit_price(q, OrderSide.SELL, 0.10) == pytest.approx(1.98)  # floored at bid
    assert compute_limit_price(q, OrderSide.SELL, 0.01, aggressive=True) == pytest.approx(1.98)

    # Nickel tick ($0.05) must never cross BBO after rounding!
    q_nickel = OptionQuote(symbol="SPY260511C00500000", bid_price=1.01, ask_price=1.03, bid_size=10, ask_size=10)
    assert compute_limit_price(q_nickel, OrderSide.BUY, 0.01, tick_size=0.05, aggressive=True) == pytest.approx(1.00)
    assert compute_limit_price(q_nickel, OrderSide.SELL, 0.01, tick_size=0.05, aggressive=True) == pytest.approx(1.05)


@pytest.mark.asyncio
async def test_stopped_order_continues_polling_until_filled(bot_config) -> None:
    trading = _FakeTradingClient([])
    trading.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.STOPPED, filled_qty="0", filled_avg_price=None),
        SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.01"),
    ]
    opt_data = _FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)})
    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_data)

    res = await executor.execute_limit_order(symbol="SPY260511C00500000", qty=1, side=OrderSide.BUY)
    assert res.success is True
    assert res.filled_qty == 1
    assert res.avg_fill_price == pytest.approx(2.01)


@pytest.mark.asyncio
async def test_submit_timeout_does_not_replay_and_reconciles_client_order_id(bot_config) -> None:
    class _AmbiguousSubmitTrading(_FakeTradingClient):
        def __init__(self) -> None:
            super().__init__([])
            self.submit_calls = 0

        def submit_order(self, req: LimitOrderRequest):
            self.submit_calls += 1
            self.submitted_orders.append(req)
            raise TimeoutError("gateway timeout after POST")

        def get_order_by_client_id(self, client_id: str):
            assert client_id == self.submitted_orders[0].client_order_id
            filled = SimpleNamespace(
                id="ord-recovered",
                status=OrderStatus.FILLED,
                filled_qty="2",
                filled_avg_price="2.02",
            )
            self.order_snapshots["ord-recovered"] = [filled]
            return filled

    trading = _AmbiguousSubmitTrading()
    opt_data = _FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)})
    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_data)

    res = await executor.execute_limit_order(symbol="SPY260511C00500000", qty=2, side=OrderSide.BUY)
    assert trading.submit_calls == 1
    assert trading.submitted_orders[0].client_order_id.startswith("t1m-")
    assert res.success is True
    assert res.order_id == "ord-recovered"
    assert res.filled_qty == 2


@pytest.mark.asyncio
async def test_reprice_respects_max_notional_usd_cap(bot_config) -> None:
    bot_config.options.slippage_offset = 0.01
    bot_config.options.max_order_replaces = 2
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.02

    class _RisingQuoteData:
        def __init__(self) -> None:
            self.calls = 0

        def get_option_latest_quote(self, _req):
            self.calls += 1
            # Initial mid=2.48 -> limit=2.49 (4 contracts = $996 <= $1000)
            # Reprice quote rises to mid=2.55 -> limit=2.57 (4 contracts = $1028 > $1000 -> cap to 3!)
            if self.calls == 1:
                return {"SPY260511C00500000": _make_quote(2.46, 2.50)}
            return {"SPY260511C00500000": _make_quote(2.53, 2.57)}

    trading = _FakeTradingClient([])
    trading.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
    ]
    trading.order_snapshots["ord-1-r1"] = [
        SimpleNamespace(id="ord-1-r1", status=OrderStatus.FILLED, filled_qty="3", filled_avg_price="2.57"),
    ]
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=_RisingQuoteData(),  # type: ignore[arg-type]
    )

    res = await executor.execute_limit_order(
        symbol="SPY260511C00500000",
        qty=4,
        side=OrderSide.BUY,
        max_notional_usd=1000.0,
    )
    assert res.success is True
    assert res.filled_qty == 3
    assert trading.replaced_orders[0][1].qty == 3
    assert 3 * trading.replaced_orders[0][1].limit_price * 100.0 <= 1000.0


@pytest.mark.asyncio
async def test_rejected_replacement_reconciles_predecessor_fills(bot_config) -> None:
    bot_config.options.max_order_replaces = 1
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.10

    trading = _FakeTradingClient([])
    # Original order timed out during poll, then filled right as replace arrived;
    # replacement is subsequently REJECTED with 0 fills.
    trading.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
        SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="2", filled_avg_price="1.99"),
    ]
    trading.order_snapshots["ord-1-r1"] = [
        SimpleNamespace(id="ord-1-r1", status=OrderStatus.REJECTED, filled_qty="0", filled_avg_price=None),
    ]
    opt_data = _FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)})
    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_data)

    res = await executor.execute_limit_order(symbol="SPY260511C00500000", qty=2, side=OrderSide.SELL)
    assert res.success is True
    assert res.order_id == "ord-1"
    assert res.filled_qty == 2
    assert res.avg_fill_price == pytest.approx(1.99)


@pytest.mark.asyncio
async def test_pending_cancel_returns_unresolved_instead_of_unconfirmed_partial_fill(bot_config) -> None:
    bot_config.options.max_order_replaces = 0
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.cancel_confirm_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.02

    class _PendingCancelTrading(_FakeTradingClient):
        def cancel_order_by_id(self, order_id: str):
            self.canceled_ids.append(order_id)
            # Keep status as PENDING_CANCEL instead of transitioning to CANCELED

    trading = _PendingCancelTrading([])
    trading.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.PENDING_CANCEL, filled_qty="1", filled_avg_price="2.00"),
    ]
    rm = RiskManager(bot_config.risk, bot_config.session)
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=_FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)}),
        risk_manager=rm,
    )

    res = await executor.execute_limit_order(symbol="SPY260511C00500000", qty=4, side=OrderSide.SELL)
    assert res.success is False
    assert res.unresolved is True
    assert res.filled_qty == 0
    assert rm.has_unresolved_orders is True


@pytest.mark.asyncio
async def test_polling_failure_registers_unresolved_order(bot_config) -> None:
    bot_config.risk.rate_limit_max_retries = 0

    class _BrokenPollTrading(_FakeTradingClient):
        def get_order_by_id(self, order_id: str):
            raise ConnectionError("network lost during poll")

    rm = RiskManager(bot_config.risk, bot_config.session)
    executor = OptionsExecutor(
        bot_config,
        trading_client=_BrokenPollTrading([]),
        option_data_client=_FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)}),
        risk_manager=rm,
    )

    res = await executor.execute_limit_order(symbol="SPY260511C00500000", qty=1, side=OrderSide.BUY)
    assert res.unresolved is True
    assert res.order_id == "ord-1"
    assert "ord-1" in rm.unresolved_orders


@pytest.mark.asyncio
async def test_flatten_ignores_spyg_and_preserves_completed_fills_and_checks_bulk_cancel(bot_config) -> None:
    class _MixedFlattenTrading(_FakeTradingClient):
        def cancel_orders(self):
            self.cancel_all_calls += 1
            return [SimpleNamespace(id="open-1", status=200)]

        def get_option_contract(self, symbol_or_id: str):
            underlying = "SPYG" if symbol_or_id.startswith("SPYG") else "SPY"
            return SimpleNamespace(symbol=symbol_or_id, underlying_symbol=underlying)

    trading = _MixedFlattenTrading([])
    trading.positions = [
        SimpleNamespace(symbol="SPYG260511C00080000", qty="3", asset_class=AssetClass.US_OPTION),
        SimpleNamespace(symbol="SPY260511C00500000", qty="2", asset_class=AssetClass.US_OPTION),
        SimpleNamespace(symbol="SPY260511P00495000", qty="1", asset_class=AssetClass.US_OPTION),
    ]
    trading.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="2", filled_avg_price="1.99"),
    ]
    # Second position has invalid/missing quote -> fails, while first filled result must be preserved!
    opt_data = _FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.02)})
    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_data)

    all_flat, results = await executor.flatten_all_positions()
    assert all_flat is False
    # SPYG must not be touched; SPY260511C00500000 filled; SPY260511P00495000 failed
    assert [r.symbol for r in results] == ["SPY260511C00500000", "SPY260511P00495000"]
    assert results[0].filled_qty == 2
    assert results[1].filled_qty == 0

    # Bulk cancel failure prevents reporting flat
    class _FailedBulkCancelTrading(_FakeTradingClient):
        def cancel_orders(self):
            return [SimpleNamespace(id="stuck-1", status=500)]

        def get_orders(self, _req=None):
            return [
                SimpleNamespace(
                    id="stuck-1",
                    symbol="SPY260511C00500000",
                    asset_class=AssetClass.US_OPTION,
                )
            ]

    bot_config.options.cancel_confirm_timeout_seconds = 0.08
    exec_stuck = OptionsExecutor(
        bot_config,
        trading_client=_FailedBulkCancelTrading([]),
        option_data_client=opt_data,
    )
    all_flat_stuck, _ = await exec_stuck.flatten_all_positions()
    assert all_flat_stuck is False


@pytest.mark.asyncio
async def test_lifecycle_deadline_bounds_transport_timeout_and_retries(bot_config) -> None:
    bot_config.options.http_timeout_seconds = 5.0
    bot_config.risk.rate_limit_max_retries = 3
    bot_config.risk.rate_limit_base_backoff_seconds = 1.0

    executor = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient([]),
        option_data_client=_FakeOptionDataClient({}),
    )
    observed_timeouts: list[float | None] = []

    def slow_or_failing():
        observed_timeouts.append(getattr(executor._http_session._local, "timeout", None))
        raise TimeoutError("simulated timeout")

    import asyncio
    deadline = asyncio.get_running_loop().time() + 0.08
    with pytest.raises(TimeoutError):
        await executor._call_with_retry("bounded_call", slow_or_failing, deadline=deadline)

    assert len(observed_timeouts) >= 1
    assert observed_timeouts[0] is not None
    assert observed_timeouts[0] <= 0.10


@pytest.mark.asyncio
async def test_replaced_predecessor_and_partial_chain_aggregation(bot_config) -> None:
    bot_config.options.max_order_replaces = 1
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.10

    # Case 1: ord-1 has status REPLACED with 1 fill; ord-1-r1 is CANCELED with 0 fills -> returns 1 fill cleanly.
    trading1 = _FakeTradingClient([])
    trading1.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
        SimpleNamespace(id="ord-1", status=OrderStatus.REPLACED, filled_qty="1", filled_avg_price="2.00"),
    ]
    trading1.order_snapshots["ord-1-r1"] = [
        SimpleNamespace(id="ord-1-r1", status=OrderStatus.CANCELED, filled_qty="0", filled_avg_price=None),
    ]
    opt_data = _FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)})
    exec1 = OptionsExecutor(bot_config, trading_client=trading1, option_data_client=opt_data)
    res1 = await exec1.execute_limit_order(symbol="SPY260511C00500000", qty=3, side=OrderSide.BUY)
    assert res1.unresolved is False
    assert res1.filled_qty == 1
    assert res1.avg_fill_price == pytest.approx(2.00)

    # Case 2: ord-1 has 1 fill @ 2.00 (REPLACED) and ord-1-r1 has 2 fills @ 2.06 (CANCELED) -> 3 fills @ 2.04 VWAP.
    trading2 = _FakeTradingClient([])
    trading2.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
        SimpleNamespace(id="ord-1", status=OrderStatus.REPLACED, filled_qty="1", filled_avg_price="2.00"),
    ]
    trading2.order_snapshots["ord-1-r1"] = [
        SimpleNamespace(id="ord-1-r1", status=OrderStatus.CANCELED, filled_qty="2", filled_avg_price="2.06"),
    ]
    exec2 = OptionsExecutor(bot_config, trading_client=trading2, option_data_client=opt_data)
    res2 = await exec2.execute_limit_order(symbol="SPY260511C00500000", qty=3, side=OrderSide.BUY)
    assert res2.success is True
    assert res2.filled_qty == 3
    assert res2.avg_fill_price == pytest.approx(2.04)


@pytest.mark.asyncio
async def test_scoped_cancel_preserves_sibling_equity_orders_and_clears_recovered_failures(bot_config) -> None:
    bot_config.options.cancel_confirm_timeout_seconds = 0.05
    bot_config.options.poll_interval_seconds = 0.01

    class _MixedOpenOrdersTrading(_FakeTradingClient):
        def __init__(self) -> None:
            super().__init__([])
            self.open_polls = 0

        def get_orders(self, _req=None):
            self.open_polls += 1
            if self.open_polls == 1:
                return [
                    SimpleNamespace(id="tlt-1", symbol="TLT", asset_class=AssetClass.US_EQUITY),
                    SimpleNamespace(id="spy-opt-1", symbol="SPY260511C00500000", asset_class=AssetClass.US_OPTION),
                ]
            # Only TLT remains open on second poll -> SPY option cancel succeeded!
            return [SimpleNamespace(id="tlt-1", symbol="TLT", asset_class=AssetClass.US_EQUITY)]

        def cancel_order_by_id(self, order_id: str):
            self.canceled_ids.append(order_id)
            raise RuntimeError("transient cancel response glitch, though cancel landed")

    trading = _MixedOpenOrdersTrading()
    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=_FakeOptionDataClient({}))
    confirmed, remaining = await executor.cancel_and_confirm_all_open_orders()

    assert confirmed is True
    assert remaining == []
    assert trading.cancel_all_calls == 0  # must NOT bulk-cancel TLT
    assert trading.canceled_ids == ["spy-opt-1"]


@pytest.mark.asyncio
async def test_reconcile_unresolved_orders_uses_actual_broker_symbol_and_side(bot_config) -> None:
    rm = RiskManager(bot_config.risk, bot_config.session)
    rm.register_unresolved_order("ord-sell-1", symbol="SPY", side="unknown", qty=0, order_id="ord-sell-1")
    rm.register_unresolved_order("ord-unk-2", symbol="SPY", side="unknown", qty=0, order_id="ord-unk-2")

    trading = _FakeTradingClient([])
    trading.order_snapshots["ord-sell-1"] = [
        SimpleNamespace(
            id="ord-sell-1",
            symbol="SPY260511C00500000",
            side=OrderSide.SELL,
            qty="2",
            status=OrderStatus.FILLED,
            filled_qty="2",
            filled_avg_price="2.35",
        )
    ]
    trading.order_snapshots["ord-unk-2"] = [
        SimpleNamespace(
            id="ord-unk-2",
            symbol="SPY260511C00500000",
            side=None,
            qty="1",
            status=OrderStatus.FILLED,
            filled_qty="1",
            filled_avg_price="2.10",
        )
    ]
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm,
    )
    reconciled = await executor.reconcile_unresolved_orders()
    assert len(reconciled) == 2
    key1, res1, _ = reconciled[0]
    key2, res2, _ = reconciled[1]
    assert key1 == "ord-sell-1"
    assert res1 is not None
    assert res1.symbol == "SPY260511C00500000"
    assert res1.side == "sell"
    assert res1.filled_qty == 2
    assert key2 == "ord-unk-2"
    assert res2 is None
    # Unresolved keys stay intact until caller persists PnL and clears them
    assert rm.has_unresolved_orders is True


@pytest.mark.asyncio
async def test_target_dte_1_without_fallback_rejects_3dte_monday(bot_config) -> None:
    friday = date(2026, 5, 15)
    monday = date(2026, 5, 18)  # dte = 3
    bot_config.options.target_dte = 1
    bot_config.options.fallback_to_next_dte = False

    contracts = [
        _make_contract("SPY260518C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=monday, oi="2000")
    ]
    executor = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient(contracts),
        option_data_client=_FakeOptionDataClient({"SPY260518C00500000": _make_quote(2.00, 2.04)}),
    )
    assert await executor.select_contract(OptionSideType.CALL, spot_price=500.0, session_date=friday) is None


@pytest.mark.asyncio
async def test_invalid_refreshed_quote_stops_repricing_and_real_slow_worker_hits_deadline(bot_config) -> None:
    bot_config.options.max_order_replaces = 2
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.02

    class _DegradingQuoteData:
        def __init__(self) -> None:
            self.calls = 0

        def get_option_latest_quote(self, _req):
            self.calls += 1
            if self.calls == 1:
                return {"SPY260511C00500000": _make_quote(1.98, 2.02)}
            return {"SPY260511C00500000": _make_quote(0.0, 0.0, bid_size=0, ask_size=0)}

    trading = _FakeTradingClient([])
    executor = OptionsExecutor(
        bot_config,
        trading_client=trading,
        option_data_client=_DegradingQuoteData(),  # type: ignore[arg-type]
    )
    res = await executor.execute_limit_order(symbol="SPY260511C00500000", qty=1, side=OrderSide.BUY)
    assert trading.replaced_orders == []
    assert trading.canceled_ids == ["ord-1"]
    assert res.success is False

    # Caller deadline interrupts even a blocking synchronous worker before it returns
    import asyncio
    import time as time_mod

    bot_config.risk.rate_limit_max_retries = 0

    def slow_blocking_worker():
        time_mod.sleep(0.25)
        return "too-late"

    deadline = asyncio.get_running_loop().time() + 0.05
    t0 = asyncio.get_running_loop().time()
    with pytest.raises(TimeoutError):
        await executor._call_with_retry("slow_worker", slow_blocking_worker, deadline=deadline)
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 0.18


@pytest.mark.asyncio
async def test_ambiguous_submit_404_stays_unresolved_and_reconcile_follows_replaced_by(bot_config) -> None:
    class _Ambiguous404Trading(_FakeTradingClient):
        def submit_order(self, req: LimitOrderRequest):
            self.submitted_orders.append(req)
            raise TimeoutError("submit timeout")

        def get_order_by_client_id(self, _cid: str):
            http_err = SimpleNamespace(response=SimpleNamespace(status_code=404, headers={}))
            raise APIError("not yet visible", http_error=http_err)

    rm = RiskManager(bot_config.risk, bot_config.session)
    executor = OptionsExecutor(
        bot_config,
        trading_client=_Ambiguous404Trading([]),
        option_data_client=_FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.02)}),
        risk_manager=rm,
    )
    res = await executor.execute_limit_order(symbol="SPY260511C00500000", qty=1, side=OrderSide.BUY)
    assert res.unresolved is True
    assert rm.has_unresolved_orders is True

    # Follow replaced_by chain in reconcile_unresolved_orders
    rm2 = RiskManager(bot_config.risk, bot_config.session)
    rm2.register_unresolved_order("ord-1", symbol="SPY260511C00500000", side="sell", qty=2, order_id="ord-1")
    trading2 = _FakeTradingClient([])
    trading2.order_snapshots["ord-1"] = [
        SimpleNamespace(
            id="ord-1",
            symbol="SPY260511C00500000",
            side=OrderSide.SELL,
            qty="2",
            status=OrderStatus.REPLACED,
            replaced_by="ord-2",
            filled_qty="1",
            filled_avg_price="2.00",
        )
    ]
    trading2.order_snapshots["ord-2"] = [
        SimpleNamespace(
            id="ord-2",
            symbol="SPY260511C00500000",
            side=OrderSide.SELL,
            qty="2",
            status=OrderStatus.FILLED,
            replaced_by=None,
            filled_qty="1",
            filled_avg_price="2.10",
        )
    ]
    exec2 = OptionsExecutor(bot_config, trading_client=trading2, option_data_client=_FakeOptionDataClient({}), risk_manager=rm2)
    reconciled = await exec2.reconcile_unresolved_orders()
    assert len(reconciled) == 1
    _, r_res, _ = reconciled[0]
    assert r_res is not None
    assert r_res.filled_qty == 2
    assert r_res.avg_fill_price == pytest.approx(2.05)


@pytest.mark.asyncio
async def test_executor_hardening_findings_coverage(bot_config) -> None:
    import asyncio
    import time as time_mod

    # 1. Partial missing price in chain returns avg_fill_price=None + retains order_chain (both execute and reconcile)
    bot_config.options.max_order_replaces = 1
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.10
    trading_partial = _FakeTradingClient([])
    trading_partial.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
        SimpleNamespace(id="ord-1", status=OrderStatus.REPLACED, filled_qty="1", filled_avg_price="2.00"),
    ]
    trading_partial.order_snapshots["ord-1-r1"] = [
        SimpleNamespace(id="ord-1-r1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price=None),
    ]
    exec_partial = OptionsExecutor(
        bot_config,
        trading_client=trading_partial,
        option_data_client=_FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)}),
    )
    res_partial = await exec_partial.execute_limit_order(symbol="SPY260511C00500000", qty=2, side=OrderSide.BUY)
    assert res_partial.filled_qty == 2
    assert res_partial.avg_fill_price is None
    assert res_partial.order_chain == ("ord-1", "ord-1-r1")

    rm_partial = RiskManager(bot_config.risk, bot_config.session)
    rm_partial.register_unresolved_order(
        "pending-price-ord-1-r1",
        symbol="SPY260511C00500000",
        side="sell",
        qty=2,
        order_id="ord-1-r1",
        order_chain=["ord-1", "ord-1-r1"],
        is_exit=True,
    )
    exec_rec_partial = OptionsExecutor(
        bot_config,
        trading_client=trading_partial,
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm_partial,
    )
    rec_partial = await exec_rec_partial.reconcile_unresolved_orders()
    assert len(rec_partial) == 1
    assert rec_partial[0][1] is not None
    assert rec_partial[0][1].filled_qty == 2
    assert rec_partial[0][1].avg_fill_price is None
    assert rec_partial[0][1].order_chain == ("ord-1", "ord-1-r1")

    # 2. HTTP 500 on replace_order_by_id follows replaced_by successor instead of returning predecessor
    class _Replace500Trading(_FakeTradingClient):
        def replace_order_by_id(self, order_id: str, order_data: ReplaceOrderRequest):
            self.replaced_orders.append((order_id, order_data))
            http_err = SimpleNamespace(response=SimpleNamespace(status_code=500, headers={}))
            raise APIError("server error", http_error=http_err)

    trading_500 = _Replace500Trading([])
    trading_500.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
        SimpleNamespace(
            id="ord-1",
            status=OrderStatus.REPLACED,
            replaced_by="ord-2",
            filled_qty="0",
            filled_avg_price=None,
        ),
        SimpleNamespace(
            id="ord-1",
            status=OrderStatus.REPLACED,
            replaced_by="ord-2",
            filled_qty="0",
            filled_avg_price=None,
        ),
    ]
    trading_500.order_snapshots["ord-2"] = [
        SimpleNamespace(id="ord-2", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.04"),
    ]
    exec_500 = OptionsExecutor(
        bot_config,
        trading_client=trading_500,
        option_data_client=_FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)}),
    )
    res_500 = await exec_500.execute_limit_order(symbol="SPY260511C00500000", qty=1, side=OrderSide.BUY)
    assert res_500.success is True
    assert res_500.order_id == "ord-2"
    assert res_500.order_chain == ("ord-1", "ord-2")

    # 3. should_abort checked after quote refresh before replace_order_by_id
    abort_flag = False

    class _FlippingQuoteClient:
        def get_option_latest_quote(self, _req):
            nonlocal abort_flag
            if len(trading_abort.submitted_orders) >= 1:
                abort_flag = True
            return {"SPY260511C00500000": _make_quote(1.98, 2.04)}

    trading_abort = _FakeTradingClient([])
    trading_abort.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
    ]
    exec_abort = OptionsExecutor(
        bot_config,
        trading_client=trading_abort,
        option_data_client=_FlippingQuoteClient(),  # type: ignore[arg-type]
    )
    res_abort = await exec_abort.execute_limit_order(
        symbol="SPY260511C00500000",
        qty=1,
        side=OrderSide.BUY,
        should_abort=lambda: abort_flag,
    )
    assert trading_abort.replaced_orders == []
    assert trading_abort.canceled_ids == ["ord-1"]
    assert res_abort.success is False

    # 4. can_submit aborts before 429 retry without re-submitting order
    bot_config.risk.rate_limit_max_retries = 1
    bot_config.risk.rate_limit_base_backoff_seconds = 0.005
    can_submit_flag = True

    class _RateLimitedTrading(_FakeTradingClient):
        def submit_order(self, req: LimitOrderRequest):
            nonlocal can_submit_flag
            self.submitted_orders.append(req)
            can_submit_flag = False
            http_err = SimpleNamespace(response=SimpleNamespace(status_code=429, headers={"Retry-After": "0.005"}))
            raise APIError("rate limited", http_error=http_err)

    trading_429 = _RateLimitedTrading([])
    exec_429 = OptionsExecutor(
        bot_config,
        trading_client=trading_429,
        option_data_client=_FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.04)}),
    )
    res_429 = await exec_429.execute_limit_order(
        symbol="SPY260511C00500000",
        qty=1,
        side=OrderSide.BUY,
        can_submit=lambda: can_submit_flag,
    )
    assert len(trading_429.submitted_orders) == 1
    assert res_429.status == "aborted_before_submit"
    assert res_429.unresolved is False

    # 5. Scoped unconfirmed cancel on contract A still flattens contract B; lacks get_orders fails closed; deadline expires classification -> incomplete
    bot_config.options.cancel_confirm_timeout_seconds = 0.10
    bot_config.options.poll_interval_seconds = 0.02

    class _ScopedCancelFlattenTrading(_FakeTradingClient):
        def get_orders(self, _req=None):
            return [
                SimpleNamespace(
                    id="stuck-a",
                    symbol="SPY260511C00500000",
                    side=OrderSide.SELL,
                    asset_class=AssetClass.US_OPTION,
                    underlying_symbol="SPY",
                )
            ]

    trading_scoped = _ScopedCancelFlattenTrading([])
    trading_scoped.positions = [
        SimpleNamespace(symbol="SPY260511C00500000", qty="1", avg_entry_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY"),
        SimpleNamespace(symbol="SPY260511P00495000", qty="2", avg_entry_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY"),
    ]
    trading_scoped.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="2", filled_avg_price="2.10"),
    ]
    rm_scoped = RiskManager(bot_config.risk, bot_config.session)
    rm_scoped.register_unresolved_order("stuck-a", symbol="SPY260511C00500000", side="sell", qty=1, order_id="stuck-a", entry_price=1.80)
    exec_scoped = OptionsExecutor(
        bot_config,
        trading_client=trading_scoped,
        option_data_client=_FakeOptionDataClient({"SPY260511P00495000": _make_quote(2.08, 2.12)}),
        risk_manager=rm_scoped,
    )
    all_flat, flat_res = await exec_scoped.flatten_all_positions()
    assert all_flat is False
    assert [r.symbol for r in flat_res] == ["SPY260511P00495000"]
    assert rm_scoped.unresolved_orders["stuck-a"]["entry_price"] == pytest.approx(1.80)
    assert rm_scoped.unresolved_orders["stuck-a"]["unscoped"] is False

    # Missing get_orders refuses unsafe bulk cancel
    class _NoListTrading:
        def cancel_orders(self):
            raise AssertionError("cancel_orders must never be called when get_orders is missing")

    exec_nolist = OptionsExecutor(bot_config, trading_client=_NoListTrading(), option_data_client=_FakeOptionDataClient({}))  # type: ignore[arg-type]
    confirmed_nl, rem_nl = await exec_nolist.cancel_and_confirm_all_open_orders()
    assert confirmed_nl is False
    assert rem_nl == []

    # Classification lookup timing out returns incomplete confirmation without persisting AAPL non-target order
    class _SlowClassifyTrading(_FakeTradingClient):
        def __init__(self) -> None:
            super().__init__([])
            self.fail_classify = True
            self.positions = [
                SimpleNamespace(
                    symbol="SPY260511C00500000",
                    qty="1",
                    avg_entry_price="2.00",
                    asset_class=AssetClass.US_OPTION,
                    underlying_symbol="SPY",
                )
            ]
            self.order_snapshots["ord-1"] = [
                SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.05"),
            ]

        def get_orders(self, _req=None):
            if not self.fail_classify:
                return []
            return [
                SimpleNamespace(id="aapl-eq", symbol="AAPL", asset_class=AssetClass.US_EQUITY),
                SimpleNamespace(id="slow-ord", symbol="CUSTOMOPT", asset_class=AssetClass.US_OPTION),
            ]

        def get_option_contract(self, _sym: str):
            time_mod.sleep(0.15)
            return SimpleNamespace(underlying_symbol="QQQ")

    bot_config.options.cancel_confirm_timeout_seconds = 0.04
    bot_config.risk.rate_limit_max_retries = 0
    rm_cls = RiskManager(bot_config.risk, bot_config.session)
    tr_cls = _SlowClassifyTrading()
    exec_slow_cls = OptionsExecutor(
        bot_config,
        trading_client=tr_cls,
        option_data_client=_FakeOptionDataClient({"SPY260511C00500000": _make_quote(2.02, 2.08)}),
        risk_manager=rm_cls,
    )
    confirmed_sc, rem_sc, _, _ = await exec_slow_cls.cancel_and_confirm_all_open_orders_detailed()
    assert confirmed_sc is False
    assert rem_sc == []
    flat_cls, _ = await exec_slow_cls.flatten_all_positions()
    assert flat_cls is False
    assert "aapl-eq" not in rm_cls.unresolved_orders
    assert "slow-ord" not in rm_cls.unresolved_orders
    # Later healthy scan flattens SPY without any stale non-target blocker
    tr_cls.fail_classify = False
    bot_config.options.cancel_confirm_timeout_seconds = 0.10
    flat_cls2, flat_res2 = await exec_slow_cls.flatten_all_positions()
    assert flat_cls2 is True
    assert len(flat_res2) == 1

    # 6. Exact deadline (wait_timeout < 0.05s) & shielded no-deadline tracking via threading.Event + drain reporting
    import threading

    started = asyncio.Event()
    release_event = threading.Event()
    loop = asyncio.get_running_loop()

    def _shielded_worker():
        loop.call_soon_threadsafe(started.set)
        release_event.wait(timeout=2.0)
        return "done"

    call_task = asyncio.create_task(
        exec_slow_cls._call_with_retry(
            "no_deadline_shielded",
            _shielded_worker,
            deadline=None,
            track_inflight=True,
            inflight_metadata={"order_key": "t1m-inflight-1", "symbol": "SPY260511C00500000", "side": "buy", "qty": 1},
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1.0)
    call_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call_task
    try:
        assert len(exec_slow_cls._inflight_tasks) == 1
        pending_meta = await exec_slow_cls.drain_inflight_tasks(timeout=0.01)
        assert len(exec_slow_cls._inflight_tasks) == 1
        assert [m.get("order_key") for m in pending_meta] == ["t1m-inflight-1"]
    finally:
        release_event.set()
    pending_after = await exec_slow_cls.drain_inflight_tasks(timeout=1.0)
    assert pending_after == []
    assert len(exec_slow_cls._inflight_tasks) == 0

    def _fast_after_20ms():
        time_mod.sleep(0.03)
        return "too-late"

    tight_deadline = loop.time() + 0.005
    with pytest.raises(TimeoutError):
        await exec_slow_cls._call_with_retry("exact_deadline", _fast_after_20ms, deadline=tight_deadline)


@pytest.mark.asyncio
async def test_executor_round3_abort_dispatch_cancel_and_ownership(bot_config) -> None:
    import asyncio
    from trading_1m.options_executor import _SubmissionAbortedError, _call_with_thread_timeout

    # 1. Pre-dispatch guard inside _call_with_thread_timeout blocks queued worker after cutoff
    session = _FakeTradingClient([])
    from trading_1m.options_executor import _TimeoutSession

    called = False

    def _never_run():
        nonlocal called
        called = True
        return "ok"

    with pytest.raises(_SubmissionAbortedError):
        _call_with_thread_timeout(_TimeoutSession(1.0), 1.0, lambda: False, _never_run)
    assert called is False

    # 2. Initial quote wait aborted before regular submit (while flatten submit ignores abort flags)
    abort_evt = asyncio.Event()
    loop = asyncio.get_running_loop()

    class _AbortQuoteData:
        def get_option_latest_quote(self, _req):
            loop.call_soon_threadsafe(abort_evt.set)
            return {"SPY260511C00500000": _make_quote(1.98, 2.02)}

    tr_pre = _FakeTradingClient([])
    exec_pre = OptionsExecutor(
        bot_config,
        trading_client=tr_pre,
        option_data_client=_AbortQuoteData(),  # type: ignore[arg-type]
    )
    res_pre = await exec_pre.execute_limit_order(
        symbol="SPY260511C00500000",
        qty=1,
        side=OrderSide.SELL,
        abort_event=abort_evt,
    )
    assert tr_pre.submitted_orders == []
    assert res_pre.status == "aborted_before_submit"

    # 3. replace_order_by_id hitting 429 rechecks should_abort/abort_event before retrying
    bot_config.options.max_order_replaces = 2
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.poll_interval_seconds = 0.10
    bot_config.risk.rate_limit_max_retries = 1
    bot_config.risk.rate_limit_base_backoff_seconds = 0.005
    replace_abort = False

    class _Replace429AbortTrading(_FakeTradingClient):
        def replace_order_by_id(self, order_id: str, order_data: ReplaceOrderRequest):
            nonlocal replace_abort
            self.replaced_orders.append((order_id, order_data))
            replace_abort = True
            http_err = SimpleNamespace(response=SimpleNamespace(status_code=429, headers={"Retry-After": "0.005"}))
            raise APIError("429 on replace", http_error=http_err)

    tr_r429 = _Replace429AbortTrading([])
    tr_r429.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.NEW, filled_qty="0", filled_avg_price=None),
    ]
    exec_r429 = OptionsExecutor(
        bot_config,
        trading_client=tr_r429,
        option_data_client=_FakeOptionDataClient({"SPY260511C00500000": _make_quote(1.98, 2.02)}),
    )
    await exec_r429.execute_limit_order(
        symbol="SPY260511C00500000",
        qty=1,
        side=OrderSide.SELL,
        should_abort=lambda: replace_abort,
    )
    assert len(tr_r429.replaced_orders) == 1
    assert tr_r429.canceled_ids == ["ord-1"]

    # 4. Poll 2 timeout in cancel_and_confirm fails closed (returns [], {}) so flatten won't double-sell
    bot_config.options.cancel_confirm_timeout_seconds = 0.50
    bot_config.options.poll_interval_seconds = 0.01
    bot_config.risk.rate_limit_max_retries = 0

    class _FailSecondPollTrading(_FakeTradingClient):
        def __init__(self) -> None:
            super().__init__([])
            self.calls = 0
            self.positions = [
                SimpleNamespace(symbol="SPY260511C00500000", qty="1", avg_entry_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY"),
                SimpleNamespace(symbol="SPY260511P00495000", qty="1", avg_entry_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY"),
            ]

        def get_orders(self, _req=None):
            self.calls += 1
            if self.calls <= 2:
                return [
                    SimpleNamespace(
                        id="open-a",
                        symbol="SPY260511C00500000",
                        side=OrderSide.SELL,
                        asset_class=AssetClass.US_OPTION,
                        underlying_symbol="SPY",
                    )
                ]
            raise OSError("poll 2 transient failure")

    tr_f2 = _FailSecondPollTrading()
    exec_f2 = OptionsExecutor(
        bot_config,
        trading_client=tr_f2,
        option_data_client=_FakeOptionDataClient({"SPY260511P00495000": _make_quote(2.00, 2.04)}),
    )
    flat_f2, res_f2 = await exec_f2.flatten_all_positions()
    assert tr_f2.calls == 3
    assert flat_f2 is False
    assert tr_f2.submitted_orders == []
    assert res_f2 == []

    # 5. REPLACED order without confirmed successor stays unresolved in reconcile_unresolved_orders
    rm_rep = RiskManager(bot_config.risk, bot_config.session)
    rm_rep.register_unresolved_order("rep-1", symbol="SPY260511C00500000", side="sell", qty=1, order_id="rep-1", is_exit=True)
    tr_rep = _FakeTradingClient([])
    tr_rep.order_snapshots["rep-1"] = [
        SimpleNamespace(
            id="rep-1",
            symbol="SPY260511C00500000",
            side=OrderSide.SELL,
            qty="1",
            status=OrderStatus.REPLACED,
            replaced_by=None,
            filled_qty="0",
            filled_avg_price=None,
        )
    ]
    exec_rep = OptionsExecutor(bot_config, trading_client=tr_rep, option_data_client=_FakeOptionDataClient({}), risk_manager=rm_rep)
    assert await exec_rep.reconcile_unresolved_orders() == []

    # 6. exclusive_target_control=False ignores foreign SPY orders and foreign SPY positions
    bot_config.broker.exclusive_target_control = False
    rm_own = RiskManager(bot_config.risk, bot_config.session)
    rm_own.reset_session(date(2026, 5, 11))

    class _SharedAccountTrading(_FakeTradingClient):
        def get_orders(self, _req=None):
            return [
                SimpleNamespace(
                    id="foreign-ord",
                    client_order_id="other-bot-123",
                    symbol="SPY260511C00500000",
                    side=OrderSide.SELL,
                    asset_class=AssetClass.US_OPTION,
                    underlying_symbol="SPY",
                )
            ]

    tr_own = _SharedAccountTrading([])
    tr_own.positions = [
        SimpleNamespace(symbol="SPY260511C00500000", qty="2", avg_entry_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")
    ]
    exec_own = OptionsExecutor(bot_config, trading_client=tr_own, option_data_client=_FakeOptionDataClient({}), risk_manager=rm_own)
    flat_own, res_own = await exec_own.flatten_all_positions()
    assert flat_own is True
    assert tr_own.canceled_ids == []
    assert tr_own.submitted_orders == []
    assert res_own == []


@pytest.mark.asyncio
async def test_accounting_pending_price_allows_residual_flatten_and_shared_account_qty_caps(bot_config, tmp_path) -> None:
    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.max_order_replaces = 0
    bot_config.options.poll_interval_seconds = 0.02
    bot_config.risk.state_file = str(tmp_path / "exec_round4.json")

    # 1. Terminal pending-price record must NOT block closing a broker-confirmed residual contract
    rm_res = RiskManager(bot_config.risk, bot_config.session)
    rm_res.reset_session(date(2026, 5, 11))
    sym = "SPY260511C00500000"
    rm_res.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=2,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    rm_res.register_unresolved_order(
        "pending-price-ord-partial",
        symbol=sym,
        side="sell",
        qty=1,
        order_id="ord-partial",
        entry_price=2.00,
        direction=1,
        is_exit=True,
        broker_final=True,
    )
    tr_res = _FakeTradingClient([])
    tr_res.positions = [
        SimpleNamespace(symbol=sym, qty="1", avg_entry_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")
    ]
    tr_res.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.10")
    ]
    exec_res = OptionsExecutor(
        bot_config,
        trading_client=tr_res,
        option_data_client=_FakeOptionDataClient({sym: _make_quote(2.08, 2.12)}),
        risk_manager=rm_res,
    )
    done = await rm_res.enforce_flatten_if_due(make_et_dt(2026, 5, 11, 15, 30), exec_res)
    assert len(tr_res.submitted_orders) == 1
    assert int(tr_res.submitted_orders[0].qty) == 1
    assert done is False  # pending-price-ord-partial still unresolved -> flattened_today remains False
    assert rm_res.flattened_today is False

    # 2. exclusive_target_control=False caps flatten close to bot-owned qty on overlapping contracts
    bot_config.broker.exclusive_target_control = False
    bot_config.risk.state_file = str(tmp_path / "exec_round4_cap.json")
    rm_cap = RiskManager(bot_config.risk, bot_config.session)
    rm_cap.reset_session(date(2026, 5, 11))
    rm_cap.record_position_opened(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.00,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        )
    )
    tr_cap = _FakeTradingClient([])
    tr_cap.positions = [
        SimpleNamespace(symbol=sym, qty="3", avg_entry_price="2.50", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")
    ]
    tr_cap.order_snapshots["ord-1"] = [
        SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.60")
    ]
    exec_cap = OptionsExecutor(
        bot_config,
        trading_client=tr_cap,
        option_data_client=_FakeOptionDataClient({sym: _make_quote(2.58, 2.62)}),
        risk_manager=rm_cap,
    )
    flat_cap, res_cap = await exec_cap.flatten_all_positions()
    assert flat_cap is True
    assert len(tr_cap.submitted_orders) == 1
    assert int(tr_cap.submitted_orders[0].qty) == 1
    assert res_cap[0].position_entry_price == pytest.approx(2.00)

    # 3. exclusive_target_control=False refuses automated close when owned_position_qty is unattributed (0)
    bot_config.risk.state_file = str(tmp_path / "exec_round4_unattr.json")
    rm_unattr = RiskManager(bot_config.risk, bot_config.session)
    rm_unattr.reset_session(date(2026, 5, 11))
    rm_unattr._owned_position_symbols.add("SPY260511P00495000")
    tr_unattr = _FakeTradingClient([])
    tr_unattr.positions = [
        SimpleNamespace(symbol="SPY260511P00495000", qty="2", avg_entry_price="2.00", asset_class=AssetClass.US_OPTION, underlying_symbol="SPY")
    ]
    exec_unattr = OptionsExecutor(
        bot_config,
        trading_client=tr_unattr,
        option_data_client=_FakeOptionDataClient({"SPY260511P00495000": _make_quote(1.98, 2.02)}),
        risk_manager=rm_unattr,
    )
    flat_unattr, res_unattr = await exec_unattr.flatten_all_positions()
    assert flat_unattr is False
    assert tr_unattr.submitted_orders == []
    assert res_unattr == []


@pytest.mark.asyncio
async def test_cli_review_hardening_quote_replace_cursor_and_404_chain(bot_config, tmp_path) -> None:
    import asyncio
    from datetime import datetime, timezone
    from trading_1m.config import RiskConfig

    bot_config.options.order_timeout_seconds = 0.08
    bot_config.options.max_order_replaces = 1
    bot_config.options.poll_interval_seconds = 0.02
    bot_config.risk.rate_limit_max_retries = 0
    sym = "SPY260511C00500000"

    # 1. Non-finite ask_price (inf) rejected safely by OptionQuote.is_valid and direct execute_limit_order
    inf_quote = OptionQuote(symbol=sym, bid_price=2.00, ask_price=float("inf"), bid_size=10, ask_size=10)
    assert inf_quote.is_valid is False
    tr_inf = _FakeTradingClient([])
    exec_inf = OptionsExecutor(
        bot_config,
        trading_client=tr_inf,
        option_data_client=_FakeOptionDataClient({sym: _make_quote(2.00, float("inf"))}),
    )
    res_inf = await exec_inf.execute_limit_order(symbol=sym, qty=1, side=OrderSide.SELL)
    assert res_inf.status == "no_valid_quote"
    assert tr_inf.submitted_orders == []

    # 2. Replacement orders carry a prefixed bot-owned client_order_id + timed-out replace hands off successor ID
    import threading

    bot_config.risk.state_file = str(tmp_path / "rm_rep_handoff.json")
    rm_rep = RiskManager(bot_config.risk, bot_config.session)
    rm_rep.reset_session(date(2026, 5, 11))
    replace_started = asyncio.Event()
    replace_release = threading.Event()
    loop = asyncio.get_running_loop()

    class _SlowReplaceTrading(_FakeTradingClient):
        def replace_order_by_id(self, order_id: str, order_data: ReplaceOrderRequest):
            self.replaced_orders.append((order_id, order_data))
            loop.call_soon_threadsafe(replace_started.set)
            replace_release.wait(timeout=2.0)
            return SimpleNamespace(
                id="ord-1-r1-handoff",
                client_order_id=order_data.client_order_id,
                status=OrderStatus.NEW,
                filled_qty="0",
                filled_avg_price=None,
            )

    tr_sr = _SlowReplaceTrading([])
    exec_sr = OptionsExecutor(
        bot_config,
        trading_client=tr_sr,
        option_data_client=_FakeOptionDataClient({sym: _make_quote(1.98, 2.02)}),
        risk_manager=rm_rep,
    )
    exec_task = asyncio.create_task(
        exec_sr.execute_limit_order(symbol=sym, qty=1, side=OrderSide.SELL, is_exit=True)
    )
    await asyncio.wait_for(replace_started.wait(), timeout=2.0)
    res_sr = await exec_task
    assert res_sr.unresolved is True
    assert len(tr_sr.replaced_orders) == 1
    assert tr_sr.replaced_orders[0][1].client_order_id.startswith(bot_config.broker.client_order_id_prefix)
    # Release shielded replace worker -> _on_inflight_done hands off successor ID into RiskManager
    replace_release.set()
    await exec_sr.drain_inflight_tasks(timeout=1.0)
    unresolved_vals = list(rm_rep.unresolved_orders.values())
    assert len(unresolved_vals) == 1
    assert unresolved_vals[0]["order_id"] == "ord-1-r1-handoff"
    assert "ord-1-r1-handoff" in unresolved_vals[0]["order_chain"]

    # 3. _list_all_open_orders uses after_order_id via trading_client.get without skipping identical timestamps
    class _CursorTrading:
        def __init__(self) -> None:
            self.get_calls: list[tuple[str, dict]] = []

        def get(self, path: str, data=None):
            self.get_calls.append((path, dict(data or {})))
            after_id = (data or {}).get("after_order_id")
            same_ts = datetime(2026, 5, 11, 14, 0, tzinfo=timezone.utc).isoformat()
            if after_id is None:
                return [
                    {
                        "id": f"id-{i:03d}",
                        "client_order_id": f"coid-{i:03d}",
                        "symbol": sym,
                        "side": "sell",
                        "submitted_at": same_ts,
                    }
                    for i in range(500)
                ]
            if after_id == "id-499":
                return [
                    {
                        "id": "id-500",
                        "client_order_id": "coid-500",
                        "symbol": sym,
                        "side": "sell",
                        "submitted_at": same_ts,
                    }
                ]
            return []

    tr_cur = _CursorTrading()
    exec_cur = OptionsExecutor(bot_config, trading_client=tr_cur, option_data_client=_FakeOptionDataClient({}))  # type: ignore[arg-type]
    orders_listed, scan_ok = await exec_cur._list_all_open_orders()
    assert scan_ok is True
    assert len(orders_listed) == 501
    assert tr_cur.get_calls[1][1].get("after_order_id") == "id-499"

    # 4. 404 reconciliation checks full order_chain against open orders & retains when open-order listing is unavailable
    rm_404 = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_404.json")), bot_config.session)
    rm_404.reset_session(date(2026, 5, 11))
    old_created = datetime(2026, 5, 11, 10, 0, tzinfo=timezone.utc)
    rm_404.register_unresolved_order(
        "k-404",
        symbol=sym,
        side="sell",
        qty=1,
        client_order_id="t1m-orig",
        order_id="ord-B",
        order_chain=["ord-A", "ord-B"],
        created_at=old_created,
        is_exit=True,
    )

    class _Chain404Trading:
        def __init__(self, with_get_orders: bool) -> None:
            self._with = with_get_orders

        def get_order_by_id(self, _oid: str):
            err_resp = SimpleNamespace(status_code=404, headers={})
            raise APIError("not found", http_error=SimpleNamespace(response=err_resp))

        if True:
            def get_orders(self, _req=None):
                return [
                    SimpleNamespace(id="ord-A", client_order_id="t1m-different", symbol=sym, side=OrderSide.SELL)
                ]

    exec_404_open = OptionsExecutor(
        bot_config,
        trading_client=_Chain404Trading(True),  # type: ignore[arg-type]
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm_404,
    )
    # ord-A is still open on broker with a different client_order_id -> must NOT return (key, None, info)
    rec_404 = await exec_404_open.reconcile_unresolved_orders(now_et=make_et_dt(2026, 5, 11, 10, 5))
    assert rec_404 == []

    # Client lacking open-order listing must retain 404 order as well
    class _NoList404Trading:
        def get_order_by_id(self, _oid: str):
            err_resp = SimpleNamespace(status_code=404, headers={})
            raise APIError("not found", http_error=SimpleNamespace(response=err_resp))

    exec_404_nolist = OptionsExecutor(
        bot_config,
        trading_client=_NoList404Trading(),  # type: ignore[arg-type]
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm_404,
    )
    rec_nolist = await exec_404_nolist.reconcile_unresolved_orders(now_et=make_et_dt(2026, 5, 11, 10, 5))
    assert rec_nolist == []

    # 5. reconcile_unresolved_orders drains completed unacknowledged mutations even if unresolved_orders starts empty
    rm_drain_empty = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_drain_empty.json")), bot_config.session)
    rm_drain_empty.reset_session(date(2026, 5, 11))

    class _FilledDrainTrading(_FakeTradingClient):
        def get_order_by_id(self, oid: str):
            return SimpleNamespace(
                id=oid,
                symbol=sym,
                side=OrderSide.SELL,
                qty="1",
                status=OrderStatus.FILLED,
                filled_qty="1",
                filled_avg_price="2.10",
            )

    exec_drain_empty = OptionsExecutor(
        bot_config,
        trading_client=_FilledDrainTrading([]),
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm_drain_empty,
    )
    exec_drain_empty._unacknowledged_mutations["t1m-unacked-1"] = {
        "order_key": "t1m-unacked-1",
        "symbol": sym,
        "side": "sell",
        "qty": 1,
        "client_order_id": "t1m-unacked-1",
        "client_order_ids": ["t1m-unacked-1"],
        "order_id": "ord-unacked-1",
        "order_chain": ["ord-unacked-1"],
        "is_exit": True,
        "completed": True,
    }
    rec_empty = await exec_drain_empty.reconcile_unresolved_orders(now_et=make_et_dt(2026, 5, 11, 10, 5))
    assert len(rec_empty) == 1
    assert rec_empty[0][1] is not None and rec_empty[0][1].filled_qty == 1

    # 6. 404 scan retains unresolved order when replacement client_order_id is still open
    rm_coid = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_coid.json")), bot_config.session)
    rm_coid.reset_session(date(2026, 5, 11))
    rm_coid.register_unresolved_order(
        "k-coid-404",
        symbol=sym,
        side="sell",
        qty=1,
        client_order_id="t1m-orig-coid",
        client_order_ids=["t1m-orig-coid", "t1m-rep-coid-99"],
        order_id="ord-orig",
        created_at=old_created,
        is_exit=True,
    )

    class _RepCoid404Trading:
        def get_order_by_id(self, _oid: str):
            err_resp = SimpleNamespace(status_code=404, headers={})
            raise APIError("not found", http_error=SimpleNamespace(response=err_resp))

        def get_orders(self, _req=None):
            return [
                SimpleNamespace(
                    id="ord-new-unknown-id",
                    client_order_id="t1m-rep-coid-99",
                    symbol=sym,
                    side=OrderSide.SELL,
                )
            ]

    exec_rep_coid = OptionsExecutor(
        bot_config,
        trading_client=_RepCoid404Trading(),  # type: ignore[arg-type]
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm_coid,
    )
    assert await exec_rep_coid.reconcile_unresolved_orders(now_et=make_et_dt(2026, 5, 11, 10, 5)) == []

    # 7. Unacknowledged mutation is retained if handoff fails and popped once handoff succeeds
    rm_handoff = RiskManager(RiskConfig(state_file=str(tmp_path / "rm_handoff.json")), bot_config.session)
    rm_handoff.reset_session(date(2026, 5, 11))
    exec_handoff = OptionsExecutor(
        bot_config,
        trading_client=_FilledDrainTrading([]),
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm_handoff,
    )
    exec_handoff._unacknowledged_mutations["tok-retry"] = {
        "order_key": "tok-retry",
        "symbol": sym,
        "side": "sell",
        "qty": 1,
        "client_order_id": "t1m-retry-1",
        "order_id": "ord-unacked-1",
        "is_exit": True,
        "completed": True,
    }
    orig_reg = rm_handoff.register_unresolved_order
    fail_reg = [True]

    def _flaky_reg(*args, **kwargs):
        if fail_reg[0]:
            raise OSError("disk full")
        return orig_reg(*args, **kwargs)

    rm_handoff.register_unresolved_order = _flaky_reg  # type: ignore[method-assign]
    assert await exec_handoff.reconcile_unresolved_orders(now_et=make_et_dt(2026, 5, 11, 10, 5)) == []
    assert "tok-retry" in exec_handoff._unacknowledged_mutations
    fail_reg[0] = False
    rec_retry = await exec_handoff.reconcile_unresolved_orders(now_et=make_et_dt(2026, 5, 11, 10, 5))
    assert "tok-retry" not in exec_handoff._unacknowledged_mutations
    assert len(rec_retry) == 1

    # 8. Shared mode requires corroborated ownership (rejects both uncorroborated default & custom prefixes)
    #    and recovers pre-dispatch persisted order intents after restart
    bot_config.broker.exclusive_target_control = False
    intent_path = tmp_path / "rm_intent_restart.json"
    rm_sib = RiskManager(RiskConfig(state_file=str(intent_path)), bot_config.session)
    rm_sib.reset_session(date(2026, 5, 11))
    exec_sib = OptionsExecutor(bot_config, trading_client=_FakeTradingClient([]), option_data_client=_FakeOptionDataClient({}), risk_manager=rm_sib)
    exec_sib._known_order_ids.add("my-ord-1")
    assert exec_sib.is_bot_owned_order(SimpleNamespace(id="sibling-ord-9", client_order_id="t1m-sibling-9")) is False
    assert exec_sib.is_bot_owned_order(SimpleNamespace(id="my-ord-1", client_order_id="t1m-mine-1")) is True
    bot_config.broker.client_order_id_prefix = "bot-"
    assert exec_sib.is_bot_owned_order(SimpleNamespace(id="other-id", client_order_id="bot-2-123")) is False

    # Crash after pre-dispatch intent persistence -> restarted executor owns & reconciles the working order
    rm_sib.record_order_intent(
        "t1m-crash-1",
        symbol=sym,
        side="buy",
        qty=1,
        client_order_id="t1m-crash-1",
        client_order_ids=["t1m-crash-1"],
    )
    rm_sib_restarted = RiskManager(RiskConfig(state_file=str(intent_path)), bot_config.session)
    exec_sib_restarted = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient([]),
        option_data_client=_FakeOptionDataClient({}),
        risk_manager=rm_sib_restarted,
    )
    assert exec_sib_restarted.is_bot_owned_order(SimpleNamespace(id="broker-assigned-99", client_order_id="t1m-crash-1")) is True


@pytest.mark.asyncio
async def test_shared_mode_entry_requires_durable_intent_and_filled_intent_is_retained(bot_config, tmp_path) -> None:
    sym = "SPY260511C00500000"
    bot_config.broker.exclusive_target_control = False
    bot_config.options.order_timeout_seconds = 0.3
    bot_config.options.max_order_replaces = 0
    bot_config.options.poll_interval_seconds = 0.02
    filled = SimpleNamespace(id="ord-1", status=OrderStatus.FILLED, filled_qty="1", filled_avg_price="2.02")

    # 1. Without durable state, a shared-account entry is refused before dispatch; emergency exits still go out
    rm_off = RiskManager(RiskConfig(), bot_config.session)
    tr_off = _FakeTradingClient([])
    ex_off = OptionsExecutor(
        bot_config,
        trading_client=tr_off,
        option_data_client=_FakeOptionDataClient({sym: _make_quote(2.00, 2.04)}),
        risk_manager=rm_off,
    )
    buy = await ex_off.execute_limit_order(symbol=sym, qty=1, side=OrderSide.BUY, is_exit=False)
    assert buy.status == "intent_persist_failed"
    assert tr_off.submitted_orders == []
    tr_off.order_snapshots["ord-1"] = [filled]
    sell = await ex_off.execute_limit_order(symbol=sym, qty=1, side=OrderSide.SELL, is_exit=True)
    assert len(tr_off.submitted_orders) == 1
    assert sell.filled_qty == 1

    # 2. A filled order keeps its durable intent until the caller retires it with the fill record
    rm_on = RiskManager(RiskConfig(state_file=str(tmp_path / "intent_fill.json")), bot_config.session)
    rm_on.reset_session(date(2026, 5, 11))
    tr_on = _FakeTradingClient([])
    tr_on.order_snapshots["ord-1"] = [filled]
    ex_on = OptionsExecutor(
        bot_config,
        trading_client=tr_on,
        option_data_client=_FakeOptionDataClient({sym: _make_quote(2.00, 2.04)}),
        risk_manager=rm_on,
    )
    res = await ex_on.execute_limit_order(symbol=sym, qty=1, side=OrderSide.BUY, is_exit=False)
    assert res.filled_qty == 1 and res.client_order_id
    assert res.client_order_id in rm_on.active_order_identities
    rm_on.record_or_merge_position(
        ManagedPosition(
            symbol=sym,
            underlying_symbol="SPY",
            contract_type=OptionSideType.CALL,
            qty=1,
            entry_price=2.02,
            entry_time=make_et_dt(2026, 5, 11, 10, 0),
        ),
        clear_intent_key=res.client_order_id,
    )
    assert rm_on.active_order_identities == {}

    # 3. Initial False from can_submit aborts immediately without skipping intent write or dispatching later
    tr_flip = _FakeTradingClient([])
    ex_flip = OptionsExecutor(
        bot_config,
        trading_client=tr_flip,
        option_data_client=_FakeOptionDataClient({sym: _make_quote(2.00, 2.04)}),
        risk_manager=rm_on,
    )
    checks = [False, True, True]
    res_flip = await ex_flip.execute_limit_order(
        symbol=sym,
        qty=1,
        side=OrderSide.BUY,
        is_exit=False,
        can_submit=lambda: checks.pop(0) if checks else True,
    )
    assert res_flip.status == "aborted_before_submit"
    assert tr_flip.submitted_orders == []


def test_option_quote_greeks_fields_optional_and_preserved() -> None:
    q_default = OptionQuote(symbol="SPY260511C00500000", bid_price=1.95, ask_price=2.05, bid_size=10, ask_size=10)
    assert q_default.is_valid is True
    assert q_default.delta is None
    assert q_default.gamma is None
    assert q_default.theta is None
    assert q_default.implied_volatility is None

    q_greeks = OptionQuote(
        symbol="SPY260511C00500000",
        bid_price=1.95,
        ask_price=2.05,
        bid_size=10,
        ask_size=10,
        timestamp=make_et_dt(2026, 5, 11, 10, 0),
        delta=0.51,
        gamma=0.08,
        theta=-0.12,
        implied_volatility=0.19,
    )
    assert q_greeks.is_valid is True
    assert q_greeks.delta == pytest.approx(0.51)
    assert q_greeks.gamma == pytest.approx(0.08)
    assert q_greeks.theta == pytest.approx(-0.12)
    assert q_greeks.implied_volatility == pytest.approx(0.19)


@pytest.mark.asyncio
async def test_select_contract_delta_ranking_staleness_and_snapshot_fallback(bot_config) -> None:
    session_day = date(2026, 5, 11)
    next_day = date(2026, 5, 12)
    now = make_et_dt(2026, 5, 11, 11, 0, 0)
    contracts = [
        _make_contract("SPY260511C00499000", ctype=ContractType.CALL, strike=499.0, exp_date=session_day, oi="2000"),
        _make_contract("SPY260511C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=session_day, oi="2500"),
        _make_contract("SPY260511C00501000", ctype=ContractType.CALL, strike=501.0, exp_date=session_day, oi="1800"),
        _make_contract("SPY260512C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=next_day, oi="2000"),
    ]

    class _SnapshotClient:
        def __init__(self, snaps, fail_snapshot: bool = False):
            self.snaps = snaps
            self.fail_snapshot = fail_snapshot
            self.snapshot_calls = 0
            self.quote_calls = 0

        def get_option_snapshot(self, _req):
            self.snapshot_calls += 1
            if self.fail_snapshot:
                raise RuntimeError("snapshot unavailable")
            return self.snaps

        def get_option_latest_quote(self, _req):
            self.quote_calls += 1
            return {
                "SPY260511C00500000": SimpleNamespace(
                    bid_price=2.00,
                    ask_price=2.04,
                    bid_size=10,
                    ask_size=10,
                    timestamp=now - timedelta(seconds=2),
                )
            }

    def _snap(bid, ask, delta, age_sec):
        return SimpleNamespace(
            latest_quote=SimpleNamespace(
                bid_price=bid,
                ask_price=ask,
                bid_size=10,
                ask_size=10,
                timestamp=now - timedelta(seconds=age_sec),
            ),
            greeks=SimpleNamespace(delta=delta, gamma=0.05, theta=-0.10),
            implied_volatility=0.20,
        )

    # 1. Ranks by abs(|delta| - target_delta=0.50), rejecting delta outside [0.35, 0.65] and stale > 10s
    trading = _FakeTradingClient(contracts)
    snaps = {
        "SPY260511C00499000": _snap(2.90, 2.94, 0.60, 2),   # |0.60 - 0.50| = 0.10
        "SPY260511C00500000": _snap(2.10, 2.14, 0.51, 15),  # STALE (15s > 10s) -> must reject!
        "SPY260511C00501000": _snap(1.45, 1.49, 0.48, 3),   # |0.48 - 0.50| = 0.02 -> WINNER
    }
    opt_client = _SnapshotClient(snaps)
    executor = OptionsExecutor(bot_config, trading_client=trading, option_data_client=opt_client)
    res = await executor.select_contract(OptionSideType.CALL, 500.0, session_day, now_et=now)
    assert res is not None
    cand, quote = res
    assert cand.symbol == "SPY260511C00501000"
    assert quote.delta == pytest.approx(0.48)
    assert opt_client.snapshot_calls == 1

    # 2. All quotes stale -> returns None (100% stale-quote rejection)
    snaps_all_stale = {
        "SPY260511C00499000": _snap(2.90, 2.94, 0.52, 11),
        "SPY260511C00500000": _snap(2.10, 2.14, 0.50, 12),
        "SPY260511C00501000": _snap(1.45, 1.49, 0.48, 25),
    }
    ex_stale = OptionsExecutor(bot_config, trading_client=trading, option_data_client=_SnapshotClient(snaps_all_stale))
    assert await ex_stale.select_contract(OptionSideType.CALL, 500.0, session_day, now_et=now) is None

    # 3. Snapshot API failure falls back gracefully to OptionLatestQuoteRequest
    fallback_client = _SnapshotClient({}, fail_snapshot=True)
    ex_fb = OptionsExecutor(bot_config, trading_client=trading, option_data_client=fallback_client)
    res_fb = await ex_fb.select_contract(OptionSideType.CALL, 500.0, session_day, now_et=now)
    assert res_fb is not None
    assert res_fb[0].symbol == "SPY260511C00500000"
    assert fallback_client.quote_calls == 1


@pytest.mark.asyncio
async def test_select_contract_rolls_0dte_to_1dte_at_1330_et(bot_config) -> None:
    session_day = date(2026, 5, 11)
    next_day = date(2026, 5, 12)
    contracts = [
        _make_contract("SPY260511C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=session_day, oi="2000"),
        _make_contract("SPY260512C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=next_day, oi="2000"),
    ]
    quotes = {
        "SPY260511C00500000": _make_quote(2.00, 2.04),
        "SPY260512C00500000": _make_quote(3.10, 3.14),
    }
    executor = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient(contracts),
        option_data_client=_FakeOptionDataClient(quotes),
    )

    before_roll = await executor.select_contract(
        OptionSideType.CALL,
        500.0,
        session_day,
        now_et=make_et_dt(2026, 5, 11, 13, 29, 59),
    )
    assert before_roll is not None
    assert before_roll[0].dte == 0
    assert before_roll[0].symbol == "SPY260511C00500000"

    at_roll = await executor.select_contract(
        OptionSideType.CALL,
        500.0,
        session_day,
        now_et=make_et_dt(2026, 5, 11, 13, 30, 0),
    )
    assert at_roll is not None
    assert at_roll[0].dte == 1
    assert at_roll[0].symbol == "SPY260512C00500000"


@pytest.mark.asyncio
async def test_select_contract_rejects_delta_outside_min_max_band(bot_config) -> None:
    session_day = date(2026, 5, 11)
    now = make_et_dt(2026, 5, 11, 10, 30)
    contracts = [
        _make_contract("SPY260511C00495000", ctype=ContractType.CALL, strike=495.0, exp_date=session_day, oi="2000"),
        _make_contract("SPY260511C00505000", ctype=ContractType.CALL, strike=505.0, exp_date=session_day, oi="2000"),
    ]

    class _OutOfBandSnapClient:
        def get_option_snapshot(self, _req):
            return {
                "SPY260511C00495000": SimpleNamespace(
                    latest_quote=SimpleNamespace(bid_price=5.10, ask_price=5.14, bid_size=10, ask_size=10, timestamp=now),
                    greeks=SimpleNamespace(delta=0.80, gamma=0.02, theta=-0.10),
                    implied_volatility=0.20,
                ),
                "SPY260511C00505000": SimpleNamespace(
                    latest_quote=SimpleNamespace(bid_price=0.50, ask_price=0.52, bid_size=10, ask_size=10, timestamp=now),
                    greeks=SimpleNamespace(delta=0.20, gamma=0.04, theta=-0.08),
                    implied_volatility=0.20,
                ),
            }

    executor = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient(contracts),
        option_data_client=_OutOfBandSnapClient(),
    )
    assert await executor.select_contract(OptionSideType.CALL, 500.0, session_day, now_et=now) is None


@pytest.mark.asyncio
async def test_get_option_snapshots_parses_greeks_and_handles_missing_greeks(bot_config) -> None:
    now = make_et_dt(2026, 5, 11, 10, 30)

    class _PartialSnapClient:
        def get_option_snapshot(self, _req):
            return {
                "SPY260511C00500000": SimpleNamespace(
                    latest_quote=SimpleNamespace(
                        bid_price=2.00,
                        ask_price=2.04,
                        bid_size=10,
                        ask_size=10,
                        timestamp=now,
                    ),
                    greeks=None,
                    implied_volatility=float("nan"),
                )
            }

    ex = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient([]),
        option_data_client=_PartialSnapClient(),
    )
    snaps = await ex.get_option_snapshots(["SPY260511C00500000"])
    q = snaps["SPY260511C00500000"]
    assert q.is_valid is True
    assert q.delta is None
    assert q.implied_volatility is None


@pytest.mark.asyncio
async def test_select_contract_respects_disabled_1dte_rollover(bot_config) -> None:
    bot_config.options.roll_to_1dte_after_et = None
    session_day = date(2026, 5, 11)
    next_day = date(2026, 5, 12)
    contracts = [
        _make_contract("SPY260511C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=session_day, oi="2000"),
        _make_contract("SPY260512C00500000", ctype=ContractType.CALL, strike=500.0, exp_date=next_day, oi="2000"),
    ]
    quotes = {
        "SPY260511C00500000": _make_quote(2.00, 2.04),
        "SPY260512C00500000": _make_quote(3.10, 3.14),
    }
    executor = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient(contracts),
        option_data_client=_FakeOptionDataClient(quotes),
    )
    res = await executor.select_contract(
        OptionSideType.CALL,
        500.0,
        session_day,
        now_et=make_et_dt(2026, 5, 11, 14, 15),
    )
    assert res is not None
    assert res[0].dte == 0
    assert res[0].symbol == "SPY260511C00500000"


@pytest.mark.parametrize(
    ("delta", "age", "accepted"),
    [
        (-0.35, timedelta(seconds=10), True),
        (-0.65, timedelta(seconds=10), True),
        (-0.349, timedelta(seconds=10), False),
        (-0.651, timedelta(seconds=10), False),
        (-0.50, timedelta(seconds=10, microseconds=1), False),
    ],
)
async def test_select_contract_put_delta_and_quote_age_boundaries(
    bot_config, delta, age, accepted
) -> None:
    now = make_et_dt(2026, 5, 11, 11, 0)
    symbol = "SPY260511P00500000"
    contract = _make_contract(symbol, ctype=ContractType.PUT, strike=500.0, exp_date=now.date())

    class SnapshotClient:
        def get_option_snapshot(self, _request):
            return {
                symbol: SimpleNamespace(
                    latest_quote=SimpleNamespace(
                        bid_price=2.0,
                        ask_price=2.04,
                        bid_size=10,
                        ask_size=10,
                        timestamp=now - age,
                    ),
                    greeks=SimpleNamespace(delta=delta),
                )
            }

    executor = OptionsExecutor(
        bot_config,
        trading_client=_FakeTradingClient([contract]),
        option_data_client=SnapshotClient(),
    )

    selection = await executor.select_contract(OptionSideType.PUT, 500.0, now.date(), now_et=now)

    if accepted:
        assert selection is not None
        candidate, quote = selection
        assert candidate.symbol == symbol
        assert quote.delta == delta
    else:
        assert selection is None
