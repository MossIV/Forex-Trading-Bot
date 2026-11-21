"""End-to-end mocked tests for AlpacaStateStore and scripts/alpaca_macro_runner.py."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from broker.alpaca_client import (
    AlpacaAccount,
    AlpacaAsset,
    AlpacaClock,
    AlpacaOrder,
    AlpacaPosition,
    AlpacaQuote,
)
from risk.alpaca_state import AlpacaStateStore, rebalance_period_key
from risk.killswitch import KillState
from scripts.alpaca_macro_runner import execute_rebalance_cycle, last_completed_trading_day
from strategies.macro_risk_parity import PRESETS
from tests.test_macro_risk_parity import _fixture_universe


class FakeAlpacaClient:
    """In-memory deterministic stand-in for AlpacaClient during end-to-end execution tests."""

    def __init__(
        self,
        *,
        bars,
        equity: float = 1860.0,
        cash: float = 1860.0,
        positions: dict[str, AlpacaPosition] | None = None,
        is_open: bool = True,
        open_orders: list[AlpacaOrder] | None = None,
        slip_bps: float = 1.5,
    ) -> None:
        self.is_paper = True
        self._bars = bars
        self._equity = equity
        self._cash = cash
        self._positions = dict(positions or {})
        self._is_open = is_open
        self._open_orders = list(open_orders or [])
        self._slip_bps = slip_bps
        self.submitted: list[dict] = []
        self._orders_by_cid: dict[str, AlpacaOrder] = {}

    def get_account(self) -> AlpacaAccount:
        return AlpacaAccount("ACTIVE", "USD", self._equity, self._cash, self._cash, False, False, 1.0)

    def get_clock(self) -> AlpacaClock:
        now = datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc)
        return AlpacaClock(now, self._is_open, now, now)

    def get_asset(self, symbol: str) -> AlpacaAsset:
        return AlpacaAsset(symbol.upper(), "active", True, True, True)

    def list_positions(self) -> dict[str, AlpacaPosition]:
        return dict(self._positions)

    def list_open_orders(self) -> list[AlpacaOrder]:
        return list(self._open_orders)

    def get_daily_bars(self, symbols, **kwargs):
        return {s: self._bars[s] for s in symbols}

    def get_latest_quotes(self, symbols, **kwargs):
        now = datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc)
        out = {}
        for s in symbols:
            px = self._bars[s][-1].close
            out[s] = AlpacaQuote(s, bid=px * 0.9999, ask=px * 1.0001, timestamp=now)
        return out

    def get_latest_trades(self, symbols, **kwargs):
        return {s: self._bars[s][-1].close for s in symbols}

    def get_order_by_client_id(self, client_order_id: str) -> AlpacaOrder | None:
        return self._orders_by_cid.get(client_order_id)

    def get_order(self, order_id: str) -> AlpacaOrder:
        for o in self._orders_by_cid.values():
            if o.order_id == order_id:
                return o
        raise KeyError(order_id)

    def submit_market_order(self, *, symbol, side, client_order_id, notional_usd=None, qty=None, time_in_force="day"):
        self.submitted.append({"symbol": symbol, "side": side, "cid": client_order_id, "notional": notional_usd, "qty": qty})
        mid = self._bars[symbol][-1].close
        mult = 1.0 + (self._slip_bps / 10_000.0) if side == "buy" else 1.0 - (self._slip_bps / 10_000.0)
        fill_px = mid * mult
        if side == "sell":
            sh = qty if qty is not None else (notional_usd / fill_px)
            proceeds = sh * fill_px
            self._cash += proceeds
            self._positions.pop(symbol, None)
        else:
            sh = qty if qty is not None else (notional_usd / fill_px)
            cost = sh * fill_px
            self._cash -= cost
            self._positions[symbol] = AlpacaPosition(symbol, sh, sh * mid, fill_px, mid, 0.0)

        order = AlpacaOrder(
            order_id=f"ord-{len(self.submitted)}",
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            status="filled",
            notional=notional_usd,
            qty=qty,
            filled_qty=sh,
            filled_avg_price=fill_px,
            submitted_at=datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc),
            filled_at=datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc),
        )
        self._orders_by_cid[client_order_id] = order
        return order


class TestStateAndRunner:
    def test_last_completed_trading_day_respects_1605_ny_cutoff(self):
        # Monday 2026-08-17 09:35 EDT (13:35 UTC) -> prior day (2026-08-16; bars <= Sunday = Friday!)
        mon_open = datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc)
        assert last_completed_trading_day(mon_open) == date(2026, 8, 16)
        # Monday 2026-08-17 16:10 EDT (20:10 UTC) -> Monday is complete
        mon_close = datetime(2026, 8, 17, 20, 10, tzinfo=timezone.utc)
        assert last_completed_trading_day(mon_close) == date(2026, 8, 17)

    def test_period_keys(self):
        assert rebalance_period_key(date(2026, 8, 17), "weekly") == "2026-W34"
        assert rebalance_period_key(date(2026, 8, 17), "biweekly") == "2026-BW17"

    def test_execute_sells_before_buys_logs_slippage_and_enforces_idempotency(self, tmp_path):
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        tlt_px = bars["TLT"][-1].close
        client = FakeAlpacaClient(
            bars=bars,
            equity=1860.0,
            cash=1560.0,
            positions={"TLT": AlpacaPosition("TLT", 300.0 / tlt_px, 300.0, tlt_px, tlt_px, 0.0)},
            is_open=True,
            slip_bps=1.5,
        )
        store = AlpacaStateStore(tmp_path / "state.sqlite")
        try:
            rc, plan = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon
            )
            assert rc == 0
            assert plan is not None
            # Verify ALL sells happened strictly BEFORE any buys
            sides = [o["side"] for o in client.submitted]
            assert sides[0] == "sell"
            assert "buy" in sides
            first_buy = sides.index("buy")
            assert all(s == "sell" for s in sides[:first_buy])
            assert all(s == "buy" for s in sides[first_buy:])

            # Verify slippage telemetry logged accurately (+1.5 bps)
            slip = store.slippage_summary()
            assert slip["fills"] == len(client.submitted)
            assert slip["mean_bps"] == pytest.approx(1.5, abs=0.05)

            # Re-running the same week without --force MUST skip cleanly (zero new orders!)
            prev_count = len(client.submitted)
            rc2, plan2 = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon
            )
            assert rc2 == 0
            assert plan2 is None
            assert len(client.submitted) == prev_count
        finally:
            store.close()

    def test_persistent_killswitch_rotates_to_bil_after_10pct_drawdown(self, tmp_path):
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        store = AlpacaStateStore(tmp_path / "state.sqlite")
        try:
            # First persist a high-water mark of $2,000
            _, kd0, dd0 = store.build_kill_switch(2000.0)
            store.record_snapshot(
                ny_date=as_of, equity_usd=2000.0, cash_usd=2000.0,
                drawdown_pct=dd0, decision=kd0, positions={},
            )
            # Now account drops 11% to $1,780 while holding SPY
            spy_px = bars["SPY"][-1].close
            client = FakeAlpacaClient(
                bars=bars,
                equity=1780.0,
                cash=1280.0,
                positions={"SPY": AlpacaPosition("SPY", 500.0 / spy_px, 500.0, spy_px, spy_px, -220.0)},
                is_open=True,
            )
            rc, plan = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon
            )
            assert rc == 0
            assert plan is not None
            assert plan.allocation.halted_to_cash is True
            assert plan.allocation.weights == {"BIL": pytest.approx(1.0)}
            # Must sell SPY and buy BIL only
            assert [o["symbol"] for o in client.submitted if o["side"] == "sell"] == ["SPY"]
            assert [o["symbol"] for o in client.submitted if o["side"] == "buy"] == ["BIL"]
            _, kd_after, _ = store.build_kill_switch(1780.0)
            assert kd_after.state is KillState.REDUCED
        finally:
            store.close()

    def test_refuses_execute_when_market_closed_or_open_orders_pending(self, tmp_path):
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        store = AlpacaStateStore(tmp_path / "state.sqlite")
        try:
            closed_client = FakeAlpacaClient(bars=bars, is_open=False)
            rc, _ = execute_rebalance_cycle(closed_client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon)
            assert rc == 4
            assert len(closed_client.submitted) == 0

            pending = AlpacaOrder("o1", "cid", "SPY", "buy", "new", 100.0, None, 0.0, None, now_mon, None)
            busy_client = FakeAlpacaClient(bars=bars, is_open=True, open_orders=[pending])
            rc2, _ = execute_rebalance_cycle(busy_client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon)
            assert rc2 == 3
            assert len(busy_client.submitted) == 0
        finally:
            store.close()
