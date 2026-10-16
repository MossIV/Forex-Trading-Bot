"""OpenApiAdapter tests — no network, no credentials, no orders.

The scaling arithmetic gets the most attention, because cTrader uses three
DIFFERENT divisors (price digits, lotSize, moneyDigits) and mixing them up
produces plausible-looking but wrong numbers.
"""

from __future__ import annotations

import pytest

from broker.base_adapter import BrokerAdapter
from broker.openapi_adapter import (
    APIPayload,
    ExecutionType,
    OpenApiAdapter,
    OrderTypeCode,
    PositionStatusCode,
    TradeSide,
    wire_to_price,
    lots_to_volume,
    money_to_float,
    price_to_wire,
    volume_to_lots,
)
from broker.openapi_client import OpenApiError
from core.contracts import (
    AccountState,
    Candle,
    Direction,
    OrderIntent,
    OrderType as DomainOrderType,
    Position,
    SymbolInfo,
    Timeframe,
    utcnow,
)

EURUSD = {
    "symbolId": 1, "symbolName": "EURUSD", "digits": 5, "pipPosition": 4,
    "lotSize": 10_000_000, "stepVolume": 100_000,
    "minVolume": 100_000, "maxVolume": 1_500_000_000,
}
USDJPY = {
    "symbolId": 4, "symbolName": "USDJPY", "digits": 3, "pipPosition": 2,
    "lotSize": 10_000_000, "stepVolume": 100_000,
    "minVolume": 100_000, "maxVolume": 1_500_000_000,
}


class FakeClient:
    """Duck-typed stand-in for OpenApiClient."""

    def __init__(self, *, symbols=None, replies=None, trader=None, candles=None,
                 raise_on=None, positions=None):
        self.ctid_trader_account_id = 99990001
        self.authenticated = False
        self.sent: list[tuple[int, dict]] = []
        self._symbols = symbols if symbols is not None else [EURUSD, USDJPY]
        self._replies = replies or {}
        self._trader = trader or {"balance": 199606, "moneyDigits": 2, "depositAssetId": 11}
        self._candles = candles
        self._raise_on = set(raise_on or ())
        self._positions = positions or []

    def connect(self) -> None:
        pass

    def close(self) -> None:
        self.authenticated = False

    def authenticate(self, *, prefer_demo: bool = True) -> dict:
        self.authenticated = True
        return {"ctidTraderAccountId": 99990001, "isLive": False, "traderLogin": 7654321}

    def get_trader(self) -> dict:
        return self._trader

    def get_symbols(self, **kwargs) -> list[dict]:
        return [{"symbolId": s["symbolId"], "symbolName": s["symbolName"]} for s in self._symbols]

    def get_symbols_by_id(self, symbol_ids: list[int]) -> list[dict]:
        return [s for s in self._symbols if s["symbolId"] in symbol_ids]

    def get_trendbars(self, symbol_id: int, **kwargs) -> list[dict]:
        return []

    def get_candles(self, symbol: str, **kwargs) -> list[Candle]:
        self.last_candles_call = (symbol, kwargs)
        return self._candles if self._candles is not None else [
            Candle(symbol=symbol, timeframe=kwargs.get("timeframe", Timeframe.H4),
                   open=1.1, high=1.11, low=1.09, close=1.105, volume=1.0, timestamp=utcnow())
        ]

    def subscribe_spots(self, symbol_ids: list[int]) -> None:
        pass

    def _send(self, payload_type: int, payload: dict | None = None) -> None:
        if payload_type in self._raise_on:
            raise OpenApiError(f"scripted send failure for {payload_type}")
        self.sent.append((payload_type, payload or {}))

    def await_message(self, payload_type: int, timeout: float | None = None) -> dict:
        if payload_type in self._raise_on:
            raise OpenApiError(f"scripted await failure for {payload_type}")
        if payload_type == APIPayload.RECONCILE_RES:
            return {"payload": {"position": self._positions}}
        if payload_type == APIPayload.ASSET_LIST_RES:
            return {"payload": {"asset": [{"assetId": 11, "name": "NZD", "displayName": "New Zealand Dollar"}]}}
        if payload_type == APIPayload.UNREALIZED_PNL_RES:
            return {"payload": {"positionUnrealizedPnL": [
                {"positionId": 1, "netUnrealizedPnL": 4200}]}}
        return self._replies.get(payload_type, {"payload": {}})

    def last_payload_for(self, payload_type: int) -> dict:
        for sent_type, payload in reversed(self.sent):
            if sent_type == payload_type:
                return payload
        raise AssertionError(f"nothing sent for payloadType {payload_type}")


def connected_adapter(**kwargs) -> tuple[OpenApiAdapter, FakeClient]:
    client = FakeClient(**kwargs)
    adapter = OpenApiAdapter(client=client, preload_symbols=["EURUSD", "USDJPY"])
    assert adapter.connect() is True
    return adapter, client


# --------------------------------------------------------------------------- #
# Scaling — the arithmetic that must not be conflated
# --------------------------------------------------------------------------- #

class TestScaling:
    def test_lots_to_volume_rounds_down_to_the_step(self):
        # 0.019 lots at lotSize 1e7 and step 1e5 -> 190000 -> floors to 100000
        assert lots_to_volume(0.019, 10_000_000, 100_000) == 100_000
        assert lots_to_volume(0.019, 10_000_000, 100_000) == 100_000

    def test_lots_to_volume_never_rounds_up(self):
        # Rounding up would exceed the risk budget the risk manager approved.
        assert lots_to_volume(0.0199, 10_000_000, 100_000) == 100_000

    def test_one_lot_maps_to_lot_size(self):
        assert lots_to_volume(1.0, 10_000_000, 100_000) == 10_000_000

    def test_min_lot_maps_to_min_volume(self):
        assert lots_to_volume(0.01, 10_000_000, 100_000) == 100_000

    def test_volume_to_lots_round_trip(self):
        assert volume_to_lots(100_000, 10_000_000) == pytest.approx(0.01)

    def test_zero_and_negative_lots(self):
        assert lots_to_volume(0.0, 10_000_000, 100_000) == 0
        assert lots_to_volume(-1.0, 10_000_000, 100_000) == 0

    def test_zero_step_is_rejected(self):
        with pytest.raises(ValueError, match="step_volume"):
            lots_to_volume(1.0, 10_000_000, 0)

    def test_prices_pass_through_unscaled(self):
        """Prices are `double` on the wire, in BOTH directions — no 10**digits.

        This test previously asserted the opposite (1.10234 -> 110234 and back), which
        encoded the bug rather than catching it. Measured on the demo:
            stopLoss = 1.09    -> accepted, reads back as 1.09
            stopLoss = 109000  -> TRADING_BAD_STOPS ("should be < entry price.
                                  entry: 1.12262, SL: 109000.0")
        """
        assert price_to_wire(1.10234) == pytest.approx(1.10234)
        assert wire_to_price(1.10234) == pytest.approx(1.10234)

    def test_digits_do_not_affect_price_conversion(self):
        # The old helpers took `digits`; dropping it removes the opportunity to get it
        # wrong. A 3-digit pair's price is still just its price.
        assert wire_to_price(157.919) == pytest.approx(157.919)
        assert price_to_wire(157.919) == pytest.approx(157.919)

    def test_money_uses_money_digits(self):
        assert money_to_float(199606, 2) == pytest.approx(1996.06)
        assert money_to_float(199606, 3) == pytest.approx(199.606)


# --------------------------------------------------------------------------- #
# ABC conformance
# --------------------------------------------------------------------------- #

class TestAbcConformance:
    def test_adapter_inherits_the_abc(self):
        # The D-001 lesson: a standalone adapter silently breaks the factory.
        assert issubclass(OpenApiAdapter, BrokerAdapter)

    def test_adapter_instantiates_with_an_injected_client(self):
        adapter = OpenApiAdapter(client=FakeClient())
        assert isinstance(adapter, BrokerAdapter)
        assert adapter.name == "blackbull-openapi"


# --------------------------------------------------------------------------- #
# Connection / health
# --------------------------------------------------------------------------- #

class TestConnection:
    def test_connect_indexes_the_catalogue(self):
        adapter, _ = connected_adapter()
        assert set(adapter._symbol_index) == {"EURUSD", "USDJPY"}

    def test_connect_caches_details_only_for_preloaded_symbols(self):
        adapter, _ = connected_adapter()
        assert adapter._symbol_details[1]["digits"] == 5

    def test_details_are_loaded_lazily_for_an_unpreloaded_symbol(self):
        # Only EURUSD is preloaded; USDJPY must be fetched on first use.
        client = FakeClient()
        adapter = OpenApiAdapter(client=client, preload_symbols=["EURUSD"])
        assert adapter.connect() is True
        assert 4 not in adapter._symbol_details
        info = adapter.get_symbol_info("USDJPY")
        assert info.digits == 3
        assert 4 in adapter._symbol_details

    def test_details_are_cached_across_calls(self):
        adapter, client = connected_adapter()
        before = len([t for t, _ in client.sent])
        adapter.get_symbol_info("EURUSD")
        adapter.get_symbol_info("EURUSD")
        assert len([t for t, _ in client.sent]) == before, "the second lookup must hit the cache"

    def test_connect_returns_false_on_an_openapi_error(self):
        client = FakeClient()
        client.authenticate = lambda **k: (_ for _ in ()).throw(OpenApiError("nope"))
        adapter = OpenApiAdapter(client=client)
        assert adapter.connect() is False

    def test_health_reflects_authentication(self):
        adapter = OpenApiAdapter(client=FakeClient())
        assert adapter.health().is_usable is False
        adapter.connect()
        assert adapter.is_connected() is True
        assert adapter.health().is_usable is True

    def test_disconnect(self):
        adapter, _ = connected_adapter()
        adapter.disconnect()
        assert adapter.is_connected() is False


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #

class TestSymbolInfo:
    def test_derives_the_spec_from_the_live_record(self):
        adapter, _ = connected_adapter()
        info = adapter.get_symbol_info("EURUSD")
        assert isinstance(info, SymbolInfo)
        assert info.symbol == "EURUSD"
        assert info.digits == 5
        assert info.pip_size == pytest.approx(0.0001)      # 10 ** -pipPosition
        assert info.contract_size == pytest.approx(100_000.0)   # lotSize / 100
        assert info.min_lot == pytest.approx(0.01)          # minVolume / lotSize
        assert info.lot_step == pytest.approx(0.01)         # stepVolume / lotSize
        assert info.quote_currency == "USD"

    def test_jpy_pair_gets_a_different_pip_size(self):
        adapter, _ = connected_adapter()
        info = adapter.get_symbol_info("USDJPY")
        assert info.digits == 3
        assert info.pip_size == pytest.approx(0.01)         # pipPosition 2
        assert info.quote_currency == "JPY"

    def test_lookup_is_case_insensitive(self):
        adapter, _ = connected_adapter()
        assert adapter.get_symbol_info("eurusd").symbol == "EURUSD"

    def test_unknown_symbol_is_a_clear_error(self):
        adapter, _ = connected_adapter()
        with pytest.raises(OpenApiError, match="broker-specific"):
            adapter.get_symbol_info("XAUUSD")

    def test_min_lot_reproduces_the_v7_answer(self):
        # minVolume / lotSize must come out at 0.01 — the D-013 sizing basis.
        adapter, _ = connected_adapter()
        assert adapter.get_symbol_info("EURUSD").min_lot == pytest.approx(0.01)


class TestAccountState:
    def test_balance_equity_margin_composition(self):
        positions = [{"positionStatus": PositionStatusCode.OPEN, "usedMargin": 50000}]
        adapter, _ = connected_adapter(positions=positions)
        state = adapter.get_account_state()
        assert isinstance(state, AccountState)
        assert state.balance == pytest.approx(1996.06)
        assert state.equity == pytest.approx(1996.06 + 42.0)   # balance + unrealised
        assert state.margin == pytest.approx(500.00)           # 50000 / 10**2
        assert state.free_margin == pytest.approx(state.equity - state.margin)
        assert state.currency == "NZD"

    def test_no_positions_means_no_margin(self):
        adapter, _ = connected_adapter(positions=[])
        state = adapter.get_account_state()
        assert state.margin == 0.0
        assert state.margin_level is None


class TestOhlcv:
    def test_delegates_with_the_looked_up_symbol_id_and_digits(self):
        adapter, client = connected_adapter()
        candles = adapter.get_ohlcv("EURUSD", Timeframe.H4, count=50)
        assert len(candles) == 1
        _, kwargs = client.last_candles_call
        assert kwargs["symbol_id"] == 1
        assert kwargs["digits"] == 5
        assert kwargs["timeframe"] is Timeframe.H4

    def test_unknown_timeframe_is_rejected(self):
        adapter, _ = connected_adapter()
        with pytest.raises(OpenApiError, match="not mapped"):
            adapter.get_ohlcv("EURUSD", "H7")  # type: ignore[arg-type]


class TestOpenPositions:
    def test_maps_trade_data_and_scales_prices(self):
        raw = [{
            "positionId": 777, "positionStatus": PositionStatusCode.OPEN,
            "price": 1.10234, "stopLoss": 1.09, "takeProfit": 1.15, "usedMargin": 50000,
            "tradeData": {"symbolId": 1, "volume": 100_000, "tradeSide": TradeSide.BUY,
                          "openTimestamp": 1_700_000_000_000},
        }]
        adapter, _ = connected_adapter(positions=raw)
        positions = adapter.get_open_positions()
        assert len(positions) == 1
        p = positions[0]
        assert isinstance(p, Position)
        assert p.ticket == 777
        assert p.symbol == "EURUSD"
        assert p.direction is Direction.LONG
        assert p.size == pytest.approx(0.01)
        assert p.open_price == pytest.approx(1.10234)
        assert p.sl == pytest.approx(1.09)
        assert p.tp == pytest.approx(1.15)

    def test_closed_positions_are_excluded(self):
        raw = [
            {"positionId": 1, "positionStatus": PositionStatusCode.OPEN, "price": 110000,
             "tradeData": {"symbolId": 1, "volume": 100_000, "tradeSide": TradeSide.BUY}},
            {"positionId": 2, "positionStatus": PositionStatusCode.CLOSED, "price": 110000,
             "tradeData": {"symbolId": 1, "volume": 100_000, "tradeSide": TradeSide.BUY}},
        ]
        adapter, _ = connected_adapter(positions=raw)
        assert [p.ticket for p in adapter.get_open_positions()] == [1]

    def test_short_positions_map_to_short(self):
        raw = [{"positionId": 3, "positionStatus": PositionStatusCode.OPEN, "price": 110000,
                "tradeData": {"symbolId": 1, "volume": 100_000, "tradeSide": TradeSide.SELL}}]
        adapter, _ = connected_adapter(positions=raw)
        assert adapter.get_open_positions()[0].direction is Direction.SHORT

    def test_reconcile_flags_a_position_without_a_stop(self):
        raw = [{"positionId": 9, "positionStatus": PositionStatusCode.OPEN, "price": 110000,
                "tradeData": {"symbolId": 1, "volume": 100_000, "tradeSide": TradeSide.BUY}}]
        adapter, _ = connected_adapter(positions=raw)
        positions, issues = adapter.reconcile()
        assert len(positions) == 1
        assert any("no stop-loss" in issue for issue in issues)


# --------------------------------------------------------------------------- #
# Writes (cannot be exercised live — the current token is view-only, V23)
# --------------------------------------------------------------------------- #

def market_intent(size=0.01, sl=1.09, tp=1.15, cid="cid-1") -> OrderIntent:
    return OrderIntent(
        client_order_id=cid, symbol="EURUSD", direction=Direction.LONG, size=size,
        order_type=DomainOrderType.MARKET, strategy_id="s1", signal_id="sig1",
        created_at=utcnow(), sl=sl, tp=tp,
    )


class TestSubmitOrder:
    def test_market_order_payload(self):
        adapter, client = connected_adapter(replies={
            APIPayload.EXECUTION_EVENT: {"payload": {
                "executionType": ExecutionType.ORDER_FILLED,
                "position": {"positionId": 555, "price": 1.10250},
            }},
        })
        result = adapter.submit_order(market_intent())
        assert result.success is True
        assert result.ticket == 555
        assert result.fill_price == pytest.approx(1.10250)

        payload = client.last_payload_for(APIPayload.NEW_ORDER_REQ)
        assert payload["symbolId"] == 1
        assert payload["orderType"] == OrderTypeCode.MARKET
        assert payload["tradeSide"] == TradeSide.BUY
        assert payload["volume"] == 100_000              # 0.01 lots
        assert payload["stopLoss"] == pytest.approx(1.09)   # DECIMAL, unscaled
        assert payload["takeProfit"] == pytest.approx(1.15)   # DECIMAL, unscaled

    def test_client_order_id_is_passed_through_for_idempotency(self):
        # R-12.1: cTrader enforces it server-side, so a retry cannot double-fill.
        adapter, client = connected_adapter(replies={
            APIPayload.EXECUTION_EVENT: {"payload": {
                "executionType": ExecutionType.ORDER_FILLED,
                "position": {"positionId": 1, "price": 1.10250}}},
        })
        adapter.submit_order(market_intent(cid="unique-abc"))
        assert client.last_payload_for(APIPayload.NEW_ORDER_REQ)["clientOrderId"] == "unique-abc"

    def test_short_order_uses_sell(self):
        intent = OrderIntent(
            client_order_id="c", symbol="EURUSD", direction=Direction.SHORT, size=0.01,
            order_type=DomainOrderType.MARKET, strategy_id="s", signal_id="g",
            created_at=utcnow(), sl=1.12, tp=1.05,
        )
        adapter, client = connected_adapter(replies={
            APIPayload.EXECUTION_EVENT: {"payload": {
                "executionType": ExecutionType.ORDER_FILLED,
                "position": {"positionId": 1, "price": 1.10000}}},
        })
        adapter.submit_order(intent)
        assert client.last_payload_for(APIPayload.NEW_ORDER_REQ)["tradeSide"] == TradeSide.SELL

    def test_rejection_is_reported_not_raised(self):
        adapter, _ = connected_adapter(replies={
            APIPayload.EXECUTION_EVENT: {"payload": {
                "executionType": ExecutionType.ORDER_REJECTED, "errorCode": "NOT_ENOUGH_MONEY"}},
        })
        result = adapter.submit_order(market_intent())
        assert result.success is False
        assert "NOT_ENOUGH_MONEY" in (result.error_msg or "")

    def test_size_rounding_to_zero_fails_without_sending(self):
        adapter, client = connected_adapter()
        result = adapter.submit_order(market_intent(size=0.0001))
        assert result.success is False
        assert "rounds to zero" in (result.error_msg or "")
        assert not any(t == APIPayload.NEW_ORDER_REQ for t, _ in client.sent), \
            "an unexpressible size must not reach the broker"

    def test_transport_error_becomes_a_failed_result(self):
        adapter, _ = connected_adapter(raise_on={APIPayload.EXECUTION_EVENT})
        result = adapter.submit_order(market_intent())
        assert result.success is False
        assert result.error_msg


class TestModifyAndClose:
    def _open(self):
        return [{"positionId": 42, "positionStatus": PositionStatusCode.OPEN, "price": 110000,
                 "tradeData": {"symbolId": 1, "volume": 100_000, "tradeSide": TradeSide.BUY}}]

    def test_modify_sends_decimal_sl_and_tp(self):
        adapter, client = connected_adapter(positions=self._open(), replies={
            APIPayload.EXECUTION_EVENT: {"payload": {"executionType": ExecutionType.ORDER_REPLACED}},
        })
        assert adapter.modify_position(42, sl=1.085, tp=1.20) is True
        payload = client.last_payload_for(APIPayload.AMEND_POSITION_REQ)
        assert payload["positionId"] == 42
        assert payload["stopLoss"] == pytest.approx(1.085)
        assert payload["takeProfit"] == pytest.approx(1.20)

    def test_modify_unknown_ticket_returns_false(self):
        adapter, _ = connected_adapter(positions=self._open())
        assert adapter.modify_position(999, sl=1.0) is False

    def test_close_sends_the_position_volume(self):
        adapter, client = connected_adapter(positions=self._open(), replies={
            APIPayload.EXECUTION_EVENT: {"payload": {"executionType": ExecutionType.ORDER_FILLED}},
        })
        assert adapter.close_position(42) is True
        payload = client.last_payload_for(APIPayload.CLOSE_POSITION_REQ)
        assert payload["positionId"] == 42
        assert payload["volume"] == 100_000

    def test_close_unknown_ticket_returns_false(self):
        adapter, _ = connected_adapter(positions=self._open())
        assert adapter.close_position(999) is False
