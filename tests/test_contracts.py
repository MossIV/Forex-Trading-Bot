"""Contract validation tests — the invariants other modules rely on."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.contracts import (
    AccountState,
    BrokerHealth,
    BrokerStatus,
    Candle,
    Direction,
    OrderIntent,
    OrderResult,
    OrderStatus,
    OrderType,
    Position,
    Signal,
    SymbolInfo,
    Tick,
    Timeframe,
    utcnow,
)


def dt(y: int, m: int, d: int, h: int = 0) -> datetime:
    return datetime(y, m, d, h, tzinfo=timezone.utc)


def make_candle(**overrides) -> Candle:
    base = dict(
        symbol="eurusd",
        timeframe=Timeframe.H1,
        open=1.1000,
        high=1.1050,
        low=1.0980,
        close=1.1040,
        volume=1000.0,
        timestamp=dt(2026, 3, 2, 10),
    )
    base.update(overrides)
    return Candle(**base)


# --------------------------------------------------------------------------- #
# Timezone discipline (R-13.4)
# --------------------------------------------------------------------------- #

class TestTimezoneAwareness:
    def test_naive_timestamp_is_rejected(self):
        with pytest.raises(ValueError, match="timezone-aware"):
            make_candle(timestamp=datetime(2026, 3, 2, 10))

    def test_non_datetime_is_rejected(self):
        with pytest.raises(TypeError):
            make_candle(timestamp="2026-03-02T10:00:00Z")

    def test_non_utc_is_normalised_to_utc(self):
        tokyo = datetime(2026, 3, 2, 19, tzinfo=timezone(__import__("datetime").timedelta(hours=9)))
        candle = make_candle(timestamp=tokyo)
        assert candle.timestamp == dt(2026, 3, 2, 10)
        assert candle.timestamp.tzinfo == timezone.utc

    def test_utcnow_is_aware(self):
        assert utcnow().tzinfo is not None


# --------------------------------------------------------------------------- #
# Candle
# --------------------------------------------------------------------------- #

class TestCandle:
    def test_symbol_is_normalised(self):
        assert make_candle(symbol="eurusd").symbol == "EURUSD"

    def test_high_below_low_rejected(self):
        with pytest.raises(ValueError, match="high .* < low"):
            make_candle(high=1.09, low=1.10)

    def test_open_outside_range_rejected(self):
        with pytest.raises(ValueError, match="outside"):
            make_candle(open=1.2000)

    def test_close_outside_range_rejected(self):
        with pytest.raises(ValueError, match="outside"):
            make_candle(close=1.0000)

    def test_negative_volume_rejected(self):
        with pytest.raises(ValueError, match="volume"):
            make_candle(volume=-1.0)

    def test_derived_properties(self):
        candle = make_candle()
        assert candle.is_bullish is True
        assert candle.range == pytest.approx(0.0070)


# --------------------------------------------------------------------------- #
# Tick
# --------------------------------------------------------------------------- #

class TestTick:
    def test_crossed_quote_rejected(self):
        with pytest.raises(ValueError, match="ask .* < bid"):
            Tick(symbol="EURUSD", bid=1.1001, ask=1.1000, timestamp=dt(2026, 3, 2, 10))

    def test_mid_and_spread_derived(self):
        tick = Tick(symbol="EURUSD", bid=1.1000, ask=1.1002, timestamp=dt(2026, 3, 2, 10))
        assert tick.mid == pytest.approx(1.1001)
        assert tick.spread == pytest.approx(0.0002)


# --------------------------------------------------------------------------- #
# Signal (R-8.2)
# --------------------------------------------------------------------------- #

class TestSignal:
    def test_directional_signal_requires_sl_and_tp(self):
        with pytest.raises(ValueError, match="must carry suggested_sl and suggested_tp"):
            Signal(
                symbol="EURUSD",
                direction=Direction.LONG,
                strength=0.8,
                timeframe=Timeframe.H4,
                strategy_id="ma_crossover",
                timestamp=dt(2026, 3, 2, 10),
            )

    def test_directional_signal_with_sl_tp_is_valid(self):
        signal = Signal(
            symbol="EURUSD",
            direction=Direction.SHORT,
            strength=0.6,
            timeframe=Timeframe.D1,
            strategy_id="ma_crossover",
            timestamp=dt(2026, 3, 2, 10),
            suggested_sl=1.1100,
            suggested_tp=1.0900,
        )
        assert signal.direction is Direction.SHORT
        assert signal.suggested_sl == 1.1100

    def test_flat_signal_may_omit_sl_tp(self):
        # A FLAT signal is an exit instruction, not a new risk commitment.
        signal = Signal(
            symbol="EURUSD",
            direction=Direction.FLAT,
            strength=1.0,
            timeframe=Timeframe.H1,
            strategy_id="ma_crossover",
            timestamp=dt(2026, 3, 2, 10),
        )
        assert signal.suggested_sl is None

    @pytest.mark.parametrize("strength", [-0.01, 1.01, 2.0])
    def test_strength_out_of_range_rejected(self, strength):
        with pytest.raises(ValueError, match="strength"):
            Signal(
                symbol="EURUSD",
                direction=Direction.FLAT,
                strength=strength,
                timeframe=Timeframe.H1,
                strategy_id="s",
                timestamp=dt(2026, 3, 2, 10),
            )

    def test_zero_and_negative_prices_rejected(self):
        with pytest.raises(ValueError, match="positive prices"):
            Signal(
                symbol="EURUSD",
                direction=Direction.LONG,
                strength=0.5,
                timeframe=Timeframe.H1,
                strategy_id="s",
                timestamp=dt(2026, 3, 2, 10),
                suggested_sl=0.0,
                suggested_tp=1.2,
            )


# --------------------------------------------------------------------------- #
# OrderIntent / OrderResult (R-12.1)
# --------------------------------------------------------------------------- #

class TestOrderIntent:
    def test_client_order_id_required(self):
        with pytest.raises(ValueError, match="client_order_id"):
            OrderIntent(
                client_order_id="",
                symbol="EURUSD",
                direction=Direction.LONG,
                size=0.01,
                order_type=OrderType.MARKET,
                strategy_id="s",
                signal_id="sig-1",
                created_at=dt(2026, 3, 2, 10),
            )

    def test_flat_direction_rejected(self):
        with pytest.raises(ValueError, match="cannot be FLAT"):
            OrderIntent(
                client_order_id="cid-1",
                symbol="EURUSD",
                direction=Direction.FLAT,
                size=0.01,
                order_type=OrderType.MARKET,
                strategy_id="s",
                signal_id="sig-1",
                created_at=dt(2026, 3, 2, 10),
            )

    def test_non_positive_size_rejected(self):
        with pytest.raises(ValueError, match="size must be > 0"):
            OrderIntent(
                client_order_id="cid-1",
                symbol="EURUSD",
                direction=Direction.LONG,
                size=0.0,
                order_type=OrderType.MARKET,
                strategy_id="s",
                signal_id="sig-1",
                created_at=dt(2026, 3, 2, 10),
            )


class TestOrderResult:
    def test_success_requires_ticket_and_fill(self):
        # `status` must be explicit: ORDER_ACCEPTED (validated, awaiting fill) is a real
        # state that is neither success nor failure, so the contract cannot infer intent.
        with pytest.raises(ValueError, match="must carry ticket and fill_price"):
            OrderResult(client_order_id="cid-1", success=True, status=OrderStatus.FILLED)

    def test_failure_requires_error_message(self):
        with pytest.raises(ValueError, match="must carry error_msg"):
            OrderResult(client_order_id="cid-1", success=False, status=OrderStatus.REJECTED)

    def test_valid_success(self):
        result = OrderResult(client_order_id="cid-1", success=True,
                             status=OrderStatus.FILLED, ticket=42, fill_price=1.1001)
        assert result.success and result.ticket == 42

    def test_success_cannot_be_claimed_for_a_non_fill(self):
        # Guards the exact bug that made the adapter raise: "accepted" is not "filled".
        with pytest.raises(ValueError, match="contradicts status"):
            OrderResult(client_order_id="cid-1", success=True, status=OrderStatus.ACCEPTED,
                        ticket=42)

    def test_status_defaults_to_unknown_which_is_not_a_failure_claim(self):
        with pytest.raises(ValueError, match="must carry error_msg"):
            OrderResult(client_order_id="cid-1", success=False)


# --------------------------------------------------------------------------- #
# Position / AccountState
# --------------------------------------------------------------------------- #

class TestPosition:
    def test_has_stop_loss_flag(self):
        with_sl = Position(
            ticket=1, symbol="EURUSD", direction=Direction.LONG, size=0.01,
            open_price=1.10, open_time=dt(2026, 3, 2, 10), sl=1.095,
        )
        without_sl = Position(
            ticket=2, symbol="EURUSD", direction=Direction.LONG, size=0.01,
            open_price=1.10, open_time=dt(2026, 3, 2, 10),
        )
        assert with_sl.has_stop_loss is True
        assert without_sl.has_stop_loss is False

    def test_flat_position_rejected(self):
        with pytest.raises(ValueError, match="cannot be FLAT"):
            Position(
                ticket=1, symbol="EURUSD", direction=Direction.FLAT, size=0.01,
                open_price=1.10, open_time=dt(2026, 3, 2, 10),
            )


class TestAccountState:
    def test_margin_level_none_when_no_margin_used(self):
        state = AccountState(balance=3400.0, equity=3400.0, margin=0.0, free_margin=3400.0)
        assert state.margin_level is None
        assert state.margin_usage_pct == 0.0

    def test_margin_level_and_usage(self):
        state = AccountState(balance=3400.0, equity=3400.0, margin=850.0, free_margin=2550.0)
        assert state.margin_level == pytest.approx(400.0)
        assert state.margin_usage_pct == pytest.approx(25.0)


# --------------------------------------------------------------------------- #
# SymbolInfo — the arithmetic behind R-10.12 / R-10.15
# --------------------------------------------------------------------------- #

@pytest.fixture
def eurusd_info() -> SymbolInfo:
    return SymbolInfo(
        symbol="eurusd", digits=5, pip_size=0.0001, lot_step=0.01,
        min_lot=0.01, max_lot=100.0, contract_size=100_000.0, quote_currency="usd",
    )


class TestSymbolInfo:
    def test_lots_round_down_never_up(self, eurusd_info):
        # 0.019 must become 0.01, never 0.02 — rounding up would oversize risk.
        assert eurusd_info.round_lots_down(0.019) == pytest.approx(0.01)
        assert eurusd_info.round_lots_down(0.029) == pytest.approx(0.02)
        assert eurusd_info.round_lots_down(0.009) == 0.0

    def test_tradeable_size_bounds(self, eurusd_info):
        assert eurusd_info.is_tradeable_size(0.01) is True
        assert eurusd_info.is_tradeable_size(0.005) is False
        assert eurusd_info.is_tradeable_size(101.0) is False

    def test_pip_value_for_usd_quoted_pair(self, eurusd_info):
        # pip_size * contract_size = 0.0001 * 100_000 = 10 USD per lot
        assert eurusd_info.pip_value_per_lot("USD") == pytest.approx(10.0)

    def test_invalid_lot_configuration_rejected(self):
        with pytest.raises(ValueError, match="max_lot"):
            SymbolInfo(
                symbol="EURUSD", digits=5, pip_size=0.0001, lot_step=0.01,
                min_lot=1.0, max_lot=0.5, contract_size=100_000.0, quote_currency="USD",
            )


class TestBrokerHealth:
    def test_is_usable_only_when_healthy(self):
        assert BrokerHealth(BrokerStatus.HEALTHY).is_usable is True
        assert BrokerHealth(BrokerStatus.DEGRADED).is_usable is False
        assert BrokerHealth(BrokerStatus.DISCONNECTED).is_usable is False


class TestTimeframe:
    def test_m5_timeframe_seconds_and_openapi_period(self):
        from broker.openapi_client import TIMEFRAME_PERIOD

        assert Timeframe.M5.value == "M5"
        assert Timeframe.M5.seconds == 300
        assert TIMEFRAME_PERIOD[Timeframe.M5] == "M5"
