"""End-to-end mocked tests for AlpacaStateStore and scripts/alpaca_macro_runner.py."""
from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from broker.alpaca_client import (
    AlpacaAccount,
    AlpacaAsset,
    AlpacaClock,
    AlpacaDividend,
    AlpacaOrder,
    AlpacaPosition,
    AlpacaQuote,
)
from core.alerts import _build_payload, send_alert
from core.env import load_env
from risk.alpaca_state import AlpacaStateStore, rebalance_period_key
from risk.killswitch import KillState
from scripts.alpaca_macro_runner import (
    MAX_ERROR_RETRIES,
    MAX_SPREAD_RETRIES,
    execute_rebalance_cycle,
    format_heartbeat,
    last_completed_trading_day,
    reconcile_sleeve_dividends,
    run_daemon,
    setup_logging,
)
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
        dividends: list[AlpacaDividend] | None = None,
        slip_bps: float = 1.5,
    ) -> None:
        self.is_paper = True
        self._bars = bars
        self._equity = equity
        self._cash = cash
        self._positions = dict(positions or {})
        self._is_open = is_open
        self._open_orders = list(open_orders or [])
        self._dividends = list(dividends or [])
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

    def list_dividend_activities(self, *, after_date=None, page_size=100) -> list[AlpacaDividend]:
        return [d for d in self._dividends if after_date is None or d.pay_date >= after_date]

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

    def test_heartbeat_formatting_compact_and_verbose(self):
        now = datetime(2026, 8, 17, 14, 0, tzinfo=timezone.utc)
        clock = AlpacaClock(now, is_open=True, next_open=now, next_close=now)
        positions = {
            "BIL": AlpacaPosition("BIL", 13.0, 1200.0, 91.5, 92.3, 10.4),
            "UUP": AlpacaPosition("UUP", 22.0, 660.0, 29.8, 30.0, 4.4),
        }
        compact = format_heartbeat(
            mode="PAPER_EXEC",
            cfg=PRESETS["m3"],
            clock=clock,
            equity_usd=1860.0,
            peak_usd=1880.0,
            drawdown_pct=0.0106,
            kill_state="NORMAL",
            period_key="2026-W34",
            period_done=True,
            positions=positions,
            uptime_seconds=5400.0,
            verbose=False,
        )
        assert "HEARTBEAT | mode=PAPER_EXEC preset=m3 market=OPEN" in compact
        assert "pos=2 | uptime=1h30m" in compact
        assert "holdings=[" not in compact

        verbose = format_heartbeat(
            mode="PAPER_EXEC",
            cfg=PRESETS["m3"],
            clock=clock,
            equity_usd=1860.0,
            peak_usd=1880.0,
            drawdown_pct=0.0106,
            kill_state="NORMAL",
            period_key="2026-W34",
            period_done=True,
            positions=positions,
            uptime_seconds=5400.0,
            verbose=True,
        )
        assert "holdings=[" in verbose
        assert "BIL:$1,200.00(64.5%)" in verbose
        assert "UUP:$660.00(35.5%)" in verbose

    def test_setup_logging_writes_rotating_file(self, tmp_path):
        log_path = tmp_path / "logs" / "daemon.log"
        log = setup_logging(log_path, verbose=True)
        try:
            log.info("HEARTBEAT smoke line")
            for h in log.handlers:
                h.flush()
            text = log_path.read_text(encoding="utf-8")
            assert "HEARTBEAT smoke line" in text
        finally:
            for h in list(log.handlers):
                h.close()
                log.removeHandler(h)

    def test_core_load_env_overrides_and_handles_missing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TEST_CORE_ENV_KEY", "old_val")
        env_file = tmp_path / ".env"
        env_file.write_text("# comment\nTEST_CORE_ENV_KEY='new_val'\n", encoding="utf-8")
        assert load_env(env_file, quiet=True) is True
        import os

        assert os.environ["TEST_CORE_ENV_KEY"] == "new_val"
        assert load_env(tmp_path / "does_not_exist.env", quiet=True) is False

    def test_runner_stack_has_zero_third_party_dependencies_and_uses_wal(self, tmp_path):
        """Guarantees Oracle Linux 10.2 aarch64 system Python 3.12 runs with zero pip installs."""
        import ast
        from pathlib import Path
        import sys

        root = Path(__file__).resolve().parents[1]
        local_roots = {"core", "broker", "costs", "strategies", "risk", "execution", "scripts", "backtest", "data", "validation"}
        visited: set[Path] = set()
        third_party: list[tuple[str, str]] = []

        def walk(fp: Path) -> None:
            if fp in visited or not fp.exists():
                return
            visited.add(fp)
            tree = ast.parse(fp.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = (
                    [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
                )
                for name in names:
                    top = name.split(".")[0]
                    if top in local_roots:
                        parts = name.split(".")
                        for depth in range(1, len(parts)):
                            pkg_init = root.joinpath(*parts[:depth]) / "__init__.py"
                            if pkg_init.exists():
                                walk(pkg_init)
                        mod_path = root.joinpath(*parts)
                        target = mod_path.with_suffix(".py")
                        if not target.exists():
                            target = mod_path / "__init__.py"
                        walk(target)
                    elif top not in sys.stdlib_module_names:
                        third_party.append((str(fp.relative_to(root)), name))

        walk(root / "scripts" / "alpaca_macro_runner.py")
        assert third_party == [], f"Unexpected non-stdlib imports in production runner: {third_party}"

        store = AlpacaStateStore(tmp_path / "wal_check.sqlite")
        try:
            mode = store._conn.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            store.close()

    def test_virtual_sleeve_ledger_detects_drawdown_inside_100k_paper_account(self, tmp_path):
        """Regression test: --capital-cap-usd must NOT mask sleeve drawdowns inside a $100k paper account."""
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=100_000.0, is_open=True, slip_bps=0.0)
        store = AlpacaStateStore(tmp_path / "sleeve.sqlite")
        try:
            # Week 1: invest $1,860 sleeve inside $100k paper account
            rc, plan = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=False, capital_cap_usd=1860.0, now_utc=now_mon
            )
            assert rc == 0
            assert plan is not None
            managed_val = sum(p.market_value for p in client._positions.values())
            eq1, cash1 = store.compute_tracked_equity(
                account_equity=client._equity, managed_pos_val=managed_val, capital_cap_usd=1860.0, persist=False
            )
            assert eq1 == pytest.approx(1860.0, abs=1.0)
            assert cash1 is not None and cash1 < 20.0  # ~0.5% cash buffer left

            # Simulate -12% market drop on held positions while $100k account barely moves ($99,780)
            for sym, pos in list(client._positions.items()):
                client._positions[sym] = AlpacaPosition(
                    sym, pos.qty, pos.market_value * 0.88, pos.avg_entry_price, pos.current_price * 0.88, -pos.market_value * 0.12
                )
            dropped_val = sum(p.market_value for p in client._positions.values())
            eq_drop, _ = store.compute_tracked_equity(
                account_equity=99_780.0, managed_pos_val=dropped_val, capital_cap_usd=1860.0, persist=False
            )
            assert eq_drop < 1860.0 * 0.90  # > 10% drawdown detected!
            _, kd, dd = store.build_kill_switch(eq_drop)
            assert dd >= 0.10
            assert kd.state is KillState.REDUCED

            # Next week: KillSwitch MUST rotate 100% into BIL despite $99.7k account equity
            next_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
            rc2, plan2 = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=False, force=True, capital_cap_usd=1860.0, now_utc=next_mon
            )
            assert rc2 == 0
            assert plan2 is not None
            assert plan2.allocation.halted_to_cash is True
            assert plan2.allocation.weights == {"BIL": pytest.approx(1.0)}
        finally:
            store.close()

    def test_spread_guard_defers_and_retries_bounded_times(self, tmp_path):
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)

        class WideSpreadClient(FakeAlpacaClient):
            def __init__(self, *args, wide: bool = True, **kwargs):
                super().__init__(*args, **kwargs)
                self.wide = wide

            def get_latest_quotes(self, symbols, **kwargs):
                now = datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc)
                half = 0.0020 if self.wide else 0.0001  # 40 bps wide vs 2 bps normal
                return {
                    s: AlpacaQuote(s, bid=self._bars[s][-1].close * (1 - half), ask=self._bars[s][-1].close * (1 + half), timestamp=now)
                    for s in symbols
                }

        client = WideSpreadClient(bars=bars, equity=1860.0, cash=1860.0, is_open=True, wide=True)
        store = AlpacaStateStore(tmp_path / "spread.sqlite")
        try:
            # First 3 attempts with wide spreads defer with rc=6 and leave period incomplete
            for attempt in range(MAX_SPREAD_RETRIES):
                rc, _ = execute_rebalance_cycle(client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon)
                assert rc == 6
                assert not store.has_completed_period(rebalance_period_key(as_of, "weekly"), "m3")
                assert store.spread_retry_count(rebalance_period_key(as_of, "weekly"), "m3") == attempt + 1

            # Once spreads tighten, retry fills cleanly and marks period completed
            client.wide = False
            rc_ok, _ = execute_rebalance_cycle(client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon)
            assert rc_ok == 0
            assert store.has_completed_period(rebalance_period_key(as_of, "weekly"), "m3")
            assert len(client.submitted) > 0
        finally:
            store.close()

    def test_alerts_payload_and_noop_when_unconfigured(self, monkeypatch):
        monkeypatch.delenv("ALERT_WEBHOOK_URL", raising=False)
        assert send_alert("Title", "Body") is False

        d_bytes, d_hdr = _build_payload("https://discord.com/api/webhooks/123/secret", "T", "B", "info")
        assert b'"content": "**T**\\nB"' in d_bytes
        assert d_hdr["Content-Type"] == "application/json"

        s_bytes, _ = _build_payload("https://hooks.slack.com/services/A/B/C", "T", "B", "info")
        assert b'"text": "*T*\\nB"' in s_bytes

        n_bytes, n_hdr = _build_payload("https://ntfy.sh/my-private-topic", "AlertTitle", "BodyText", "error")
        assert n_bytes == b"BodyText"
        assert n_hdr["Title"] == "AlertTitle"
        assert n_hdr["Priority"] == "4"

    def test_slow_fill_timeout_does_not_double_count_peak_on_retry(self, tmp_path):
        """Regression test for 2026-11-23 live paper run:
        If Run #1 submits BUY orders that time out while status='new' and fill asynchronously
        before Run #2 starts, Run #2 MUST reconcile pending fills BEFORE computing equity so
        sleeve_cash + managed_positions are NEVER double-counted into a bogus 2x peak.
        """
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)

        class SlowFillClient(FakeAlpacaClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._pending_fills: dict[str, tuple[AlpacaOrder, AlpacaPosition, float]] = {}

            def submit_market_order(self, *, symbol, side, client_order_id, notional_usd=None, qty=None, time_in_force="day"):
                self.submitted.append({"symbol": symbol, "side": side, "cid": client_order_id, "notional": notional_usd, "qty": qty})
                mid = self._bars[symbol][-1].close
                sh = notional_usd / mid
                pending_ord = AlpacaOrder(
                    order_id=f"ord-{len(self.submitted)}",
                    client_order_id=client_order_id,
                    symbol=symbol,
                    side=side,
                    status="new",
                    notional=notional_usd,
                    qty=qty,
                    filled_qty=0.0,
                    filled_avg_price=None,
                    submitted_at=now_mon,
                    filled_at=None,
                )
                filled_ord = AlpacaOrder(
                    order_id=pending_ord.order_id,
                    client_order_id=client_order_id,
                    symbol=symbol,
                    side=side,
                    status="filled",
                    notional=notional_usd,
                    qty=qty,
                    filled_qty=sh,
                    filled_avg_price=mid,
                    submitted_at=now_mon,
                    filled_at=now_mon,
                )
                pos = AlpacaPosition(symbol, sh, sh * mid, mid, mid, 0.0)
                self._orders_by_cid[client_order_id] = pending_ord
                self._pending_fills[client_order_id] = (filled_ord, pos, notional_usd)
                return pending_ord

            def complete_async_fills(self):
                for cid, (filled_ord, pos, cost) in self._pending_fills.items():
                    self._orders_by_cid[cid] = filled_ord
                    self._positions[pos.symbol] = pos
                    self._cash -= cost
                self._pending_fills.clear()

        client = SlowFillClient(bars=bars, equity=100_000.0, cash=100_000.0, is_open=True)
        store = AlpacaStateStore(tmp_path / "slow.sqlite")
        try:
            # Run #1: submits orders, polling times out immediately (timeout=0) with status='new'
            rc1, _ = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=False, capital_cap_usd=1860.0, fill_timeout_s=0.0, now_utc=now_mon
            )
            assert rc1 == 5  # partial_failure (non-terminal on timeout)
            assert len(store.unreconciled_orders()) > 0

            # Broker fills orders asynchronously between ticks
            client.complete_async_fills()

            # Run #2: MUST reconcile pending orders BEFORE computing equity -> ZERO double-counting!
            rc2, _ = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=False, capital_cap_usd=1860.0, fill_timeout_s=0.0, now_utc=now_mon
            )
            assert rc2 == 0
            assert store.unreconciled_orders() == []
            # Peak MUST stay ~$1,860 (NEVER ~$3,710!)
            peak = store.peak_equity_usd()
            assert peak is not None and peak == pytest.approx(1860.0, abs=5.0)
            managed_val = sum(p.market_value for p in client._positions.values())
            eq_after, cash_after = store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=managed_val, capital_cap_usd=1860.0, persist=False
            )
            assert eq_after == pytest.approx(1860.0, abs=5.0)
            assert cash_after is not None and cash_after < 20.0
            _, kd, dd = store.build_kill_switch(eq_after)
            assert dd < 0.01
            assert kd.state is KillState.NORMAL

            # Idempotency check: re-applying an already-applied cid must NOT double-debit cash
            first_cid = client.submitted[0]["cid"]
            cash_before = cash_after
            cash_re = store.apply_sleeve_fill(side="buy", filled_qty=10.0, filled_avg_price=90.0, client_order_id=first_cid)
            assert cash_re == pytest.approx(cash_before, abs=1e-6)
        finally:
            store.close()

    def test_repair_state_clamps_poisoned_peak_and_recomputes_cash(self, tmp_path):
        store = AlpacaStateStore(tmp_path / "repair.sqlite")
        try:
            store.compute_tracked_equity(account_equity=100_000.0, managed_pos_val=0.0, capital_cap_usd=1860.0, persist=True)
            _, kd0, _ = store.build_kill_switch(3710.54)
            store.record_snapshot(
                ny_date=date(2026, 11, 23), equity_usd=3710.54, cash_usd=1860.0,
                drawdown_pct=0.0, decision=kd0, positions={"BIL": 1202.82, "UUP": 649.05},
            )
            run_id = store.start_rebalance_run(
                period_key="2026-W48", rebal_date=date(2026, 11, 23), as_of_date=date(2026, 11, 20),
                preset="m3", dry_run=False, equity_usd=3710.54, peak_equity_usd=3710.54,
                drawdown_pct=0.0, decision=kd0, target_weights={"BIL": 0.65, "UUP": 0.35},
            )
            store.record_order_fill(
                run_id=run_id, client_order_id="cid-bil", broker_order_id="b1", symbol="BIL", side="buy",
                requested_usd=1202.96, requested_qty=None, status="filled", filled_qty=13.13121,
                filled_avg_price=91.61, quote_mid=91.605,
            )
            store.record_order_fill(
                run_id=run_id, client_order_id="cid-uup", broker_order_id="b2", symbol="UUP", side="buy",
                requested_usd=647.75, requested_qty=None, status="filled", filled_qty=21.79475,
                filled_avg_price=29.72, quote_mid=29.715,
            )
            assert store.peak_equity_usd() == pytest.approx(3710.54)

            res = store.repair_state(current_equity_usd=1861.18, capital_cap_usd=1860.0)
            assert res["old_peak"] == pytest.approx(3710.54)
            assert res["new_peak"] == pytest.approx(1861.18)
            assert res["sleeve_cash_usd"] == pytest.approx(9.31, abs=0.02)
            assert store.peak_equity_usd() == pytest.approx(1861.18)
            _, kd_fixed, dd_fixed = store.build_kill_switch(1861.18)
            assert dd_fixed == pytest.approx(0.0)
            assert kd_fixed.state is KillState.NORMAL
        finally:
            store.close()

    def test_virtual_sleeve_dividend_credits_once_and_prevents_ex_div_phantom_dd(self, tmp_path):
        """Bug 1 regression: BIL cash dividends must credit sleeve_cash_usd idempotently."""
        bars, as_of = _fixture_universe()
        bil_px = bars["BIL"][-1].close
        div_amt = 4.20
        pos_before = {"BIL": AlpacaPosition("BIL", 1200.0 / bil_px, 1200.0, bil_px, bil_px, 0.0)}
        client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=98_800.0, positions=pos_before, is_open=True)
        store = AlpacaStateStore(tmp_path / "div.sqlite")
        try:
            # Initialize $1,860 sleeve: $1,200 BIL + $660 virtual cash
            eq0, cash0 = store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=1200.0, capital_cap_usd=1860.0, persist=True
            )
            assert eq0 == pytest.approx(1860.0)
            assert cash0 == pytest.approx(660.0)
            start_d = store.sleeve_start_date()
            assert start_d is not None

            # Ex-dividend day: BIL drops -$4.20, Alpaca posts DIV +$4.20 (+ unrelated AAPL dividend ignored)
            client._dividends = [
                AlpacaDividend("div-bil-01", "BIL", start_d, div_amt),
                AlpacaDividend("div-aapl-01", "AAPL", start_d, 15.00),
            ]
            credited1 = reconcile_sleeve_dividends(client, store, PRESETS["m3"], 1860.0)
            assert credited1 == pytest.approx(div_amt)
            # Duplicate reconciliation is strictly idempotent (zero double-credit)
            credited2 = reconcile_sleeve_dividends(client, store, PRESETS["m3"], 1860.0)
            assert credited2 == 0.0

            eq1, cash1 = store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=1200.0 - div_amt, capital_cap_usd=1860.0, persist=False
            )
            assert cash1 == pytest.approx(660.0 + div_amt)
            assert eq1 == pytest.approx(1860.0)  # zero phantom ex-div drawdown!

            # repair_state preserves sleeve_initial_cash_usd ($660) + credited dividends ($4.20) = $664.20
            rep = store.repair_state(current_equity_usd=1860.0, capital_cap_usd=1860.0)
            assert rep["sleeve_cash_usd"] == pytest.approx(660.0 + div_amt)
        finally:
            store.close()

    def test_killswitch_soft_and_hard_halt_hysteresis_persists_across_restarts(self, tmp_path):
        """Bug 2 regression: REDUCED (10%) and HALTED (15%) hysteresis/cooldown must survive restarts."""
        db = tmp_path / "ks_persist.sqlite"
        # 1. Seed $2,000 peak and trigger 10.1% soft halt (REDUCED)
        with AlpacaStateStore(db) as s1:
            _, kd0, dd0 = s1.build_kill_switch(2000.0, persist=True)
            s1.record_snapshot(
                ny_date=date(2026, 11, 20), equity_usd=2000.0, cash_usd=2000.0,
                drawdown_pct=dd0, decision=kd0, positions={},
            )
            _, kd_red, dd_red = s1.build_kill_switch(1798.0, advance_period=True, persist=True)  # 10.1% DD
            assert dd_red == pytest.approx(0.101, abs=1e-4)
            assert kd_red.state is KillState.REDUCED

        # 2. Fresh store instance (simulated restart): tick up to 9.9% DD -> MUST stay REDUCED!
        with AlpacaStateStore(db) as s2:
            _, kd_still, _ = s2.build_kill_switch(1802.0, advance_period=False, persist=False)  # 9.9% DD
            assert kd_still.state is KillState.REDUCED
            # Recover below 10.1% - 2.0% = 8.1% (e.g. 7.9% DD = $1,842) -> re-arms to CAUTION
            _, kd_rec, _ = s2.build_kill_switch(1842.0, advance_period=True, persist=True)
            assert kd_rec.state is KillState.CAUTION

            # 3. Now hit 15.5% hard halt ($1,690)
            _, kd_halt, _ = s2.build_kill_switch(1690.0, advance_period=True, persist=True)
            assert kd_halt.state is KillState.HALTED

        # 4. Fresh store instance: heartbeats (advance_period=False) must NOT burn cooldown
        with AlpacaStateStore(db) as s3:
            for _ in range(10):
                _, kd_hb, _ = s3.build_kill_switch(1760.0, advance_period=False, persist=False)  # 12% DD (< 13.5%)
                assert kd_hb.state is KillState.HALTED
            # First 3 weekly rebalance periods stay HALTED; 4th period un-halts cleanly
            for _ in range(3):
                _, kd_wait, _ = s3.build_kill_switch(1760.0, advance_period=True, persist=True)
                assert kd_wait.state is KillState.HALTED
            _, kd_unhalt, _ = s3.build_kill_switch(1760.0, advance_period=True, persist=True)
            assert kd_unhalt.state is KillState.REDUCED  # 12% DD -> still in soft-halt tier, no longer HALTED!

    def test_two_pass_spread_retry_uses_v2_tag_for_followup_orders(self, tmp_path):
        """Bug 3 regression: pass 2 after deferred_spread must use v2 client_order_id so follow-up legs submit."""
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)

        class SelectiveSpreadClient(FakeAlpacaClient):
            def __init__(self, *args, wide_syms: set[str], **kwargs):
                super().__init__(*args, **kwargs)
                self.wide_syms = set(wide_syms)

            def get_latest_quotes(self, symbols, **kwargs):
                now = datetime(2026, 8, 17, 13, 35, tzinfo=timezone.utc)
                out = {}
                for s in symbols:
                    half = 0.0020 if s in self.wide_syms else 0.0001
                    px = self._bars[s][-1].close
                    out[s] = AlpacaQuote(s, bid=px * (1 - half), ask=px * (1 + half), timestamp=now)
                return out

        # Fixture targets: SPY ~32.7%, GLD 35.0%, BIL ~32.3%.
        # Pass 1: SPY spread is 40 bps (deferred!), while BIL & GLD fill on -v1.
        client = SelectiveSpreadClient(bars=bars, equity=1860.0, cash=1860.0, is_open=True, wide_syms={"SPY"})
        store = AlpacaStateStore(tmp_path / "v2.sqlite")
        try:
            rc1, _ = execute_rebalance_cycle(client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon)
            assert rc1 == 6
            pass1_cids = [o["cid"] for o in client.submitted]
            assert all(c.endswith("-v1") for c in pass1_cids)
            assert not any("SPY" in c for c in pass1_cids)

            # Pass 2: SPY spread normalizes -> next_order_tag MUST be v2 and SPY actually submits!
            client.wide_syms.clear()
            before = len(client.submitted)
            rc2, _ = execute_rebalance_cycle(client, store, PRESETS["m3"], dry_run=False, now_utc=now_mon)
            assert rc2 == 0
            pass2_cids = [o["cid"] for o in client.submitted[before:]]
            assert any(c.endswith("-SPY-buy-v2") for c in pass2_cids)
            assert all(c.endswith("-v2") for c in pass2_cids)
        finally:
            store.close()

    def test_daemon_backs_off_and_pauses_after_max_error_retries(self, tmp_path, monkeypatch):
        """Bug 4 regression: daemon must respect backoff cooldown and stop after MAX_ERROR_RETRIES on rc=3/5."""
        bars, as_of = _fixture_universe()
        # Monday 10:00 EST (inside 09:35..15:45 NY rebalance window)
        mon_open_utc = datetime(2026, 8, 17, 14, 0, tzinfo=timezone.utc)
        pending = AlpacaOrder("o1", "cid", "SPY", "buy", "new", 100.0, None, 0.0, None, mon_open_utc, None)
        client = FakeAlpacaClient(bars=bars, is_open=True, open_orders=[pending])
        store = AlpacaStateStore(tmp_path / "daemon_err.sqlite")
        monkeypatch.setattr("execution.daemon.send_alert", lambda *a, **kw: True)
        try:
            # 1. With large error_cooldown_s, 4 ticks must only attempt ONCE (no 60s tight-loop!)
            run_daemon(
                client, store, PRESETS["m3"],
                execute=True, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=0.0, poll_seconds=0.0,
                error_cooldown_s=9999.0, max_ticks=4, now_fn=lambda: mon_open_utc,
            )
            pkey = rebalance_period_key(mon_open_utc.date(), "weekly")
            assert store.failure_retry_count(pkey, "m3") == 1

            # 2. With 0s cooldown across 6 ticks, must cap strictly at MAX_ERROR_RETRIES (3) and pause!
            run_daemon(
                client, store, PRESETS["m3"],
                execute=True, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=0.0, poll_seconds=0.0,
                error_cooldown_s=0.0, max_ticks=6, now_fn=lambda: mon_open_utc,
            )
            assert store.failure_retry_count(pkey, "m3") == MAX_ERROR_RETRIES
            assert store.period_error_alert_sent(pkey, "m3") is True
        finally:
            store.close()

    def test_dry_run_does_not_pollute_live_peak_equity(self, tmp_path):
        """Uncapped --dry-run on a $100k account must NEVER inflate the stored $1,860 sleeve peak."""
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=100_000.0, is_open=True)
        store = AlpacaStateStore(tmp_path / "dry_peak.sqlite")
        try:
            _, kd0, dd0 = store.build_kill_switch(1860.0, persist=True)
            store.record_snapshot(
                ny_date=as_of, equity_usd=1860.0, cash_usd=1860.0,
                drawdown_pct=dd0, decision=kd0, positions={},
            )
            assert store.peak_equity_usd() == pytest.approx(1860.0)

            rc, _ = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=True, capital_cap_usd=None, now_utc=now_mon
            )
            assert rc == 0
            assert store.peak_equity_usd() == pytest.approx(1860.0)
        finally:
            store.close()

    def test_killswitch_cooldown_advances_at_most_once_per_period_key(self, tmp_path):
        """Multiple retries in the same ISO week must advance hard-halt cooldown only once."""
        store = AlpacaStateStore(tmp_path / "ks_period.sqlite")
        try:
            _, kd0, dd0 = store.build_kill_switch(2000.0, persist=True)
            store.record_snapshot(
                ny_date=date(2026, 11, 20), equity_usd=2000.0, cash_usd=2000.0,
                drawdown_pct=dd0, decision=kd0, positions={},
            )
            # Trigger 15.5% hard halt in 2026-W48
            _, kd_h, _ = store.build_kill_switch(1690.0, advance_period=True, persist=True, period_key="2026-W48")
            assert kd_h.state is KillState.HALTED

            # Four retries inside 2026-W49 at 12% DD (< 13.5% recovery) must only advance ONCE
            for _ in range(4):
                _, kd_r, _ = store.build_kill_switch(1760.0, advance_period=True, persist=True, period_key="2026-W49")
                assert kd_r.state is KillState.HALTED
            assert store.get_kv("ks_periods_since_halt") == "1"

            # Advancing across W50, W51 stays HALTED; W52 (4th distinct week) un-halts!
            for wk in ("2026-W50", "2026-W51"):
                _, kd_w, _ = store.build_kill_switch(1760.0, advance_period=True, persist=True, period_key=wk)
                assert kd_w.state is KillState.HALTED
            _, kd_done, _ = store.build_kill_switch(1760.0, advance_period=True, persist=True, period_key="2026-W52")
            assert kd_done.state is KillState.REDUCED
        finally:
            store.close()

    def test_terminal_partial_fill_updates_sleeve_cash_and_survives_repair(self, tmp_path):
        """A canceled order with filled_qty > 0 must still debit sleeve_cash_usd and survive repair_state."""
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        store = AlpacaStateStore(tmp_path / "partial_term.sqlite")
        try:
            store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=0.0, capital_cap_usd=1860.0, persist=True
            )
            _, kd0, dd0 = store.build_kill_switch(1860.0, persist=True)
            run_id = store.start_rebalance_run(
                period_key="2026-W49", rebal_date=as_of, as_of_date=as_of,
                preset="m3", dry_run=False, equity_usd=1860.0, peak_equity_usd=1860.0,
                drawdown_pct=dd0, decision=kd0, target_weights={"BIL": 1.0},
            )
            store.record_order_submitted(
                run_id=run_id, client_order_id="cid-part-1", broker_order_id="b-1",
                symbol="BIL", side="buy", requested_usd=1000.0, requested_qty=None,
                status="new", filled_qty=0.0, filled_avg_price=None, quote_mid=90.0,
            )
            client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=99_550.0, is_open=True)
            client._orders_by_cid["cid-part-1"] = AlpacaOrder(
                "b-1", "cid-part-1", "BIL", "buy", "canceled", 1000.0, None, 5.0, 90.0, now_mon, now_mon
            )
            from execution.rebalancer import reconcile_pending_orders

            assert reconcile_pending_orders(client, store, 1860.0) == 1
            assert float(store.get_kv("sleeve_cash_usd") or "0") == pytest.approx(1860.0 - 450.0)
            rep = store.repair_state(current_equity_usd=1860.0, capital_cap_usd=1860.0)
            assert rep["sleeve_cash_usd"] == pytest.approx(1860.0 - 450.0)
        finally:
            store.close()

    def test_send_alert_rejects_http_scheme(self):
        assert send_alert("Title", "Body", webhook_url="http://example.com/hook") is False

    def test_daemon_rebalance_exception_uses_backoff_and_restores_signals(self, tmp_path, monkeypatch):
        """Rebalance exceptions must hit backoff + MAX_ERROR_RETRIES, and signal handlers must restore on exit."""
        import signal

        bars, _ = _fixture_universe()
        mon_open_utc = datetime(2026, 8, 17, 14, 0, tzinfo=timezone.utc)
        client = FakeAlpacaClient(bars=bars, is_open=True)
        store = AlpacaStateStore(tmp_path / "daemon_exc.sqlite")
        monkeypatch.setattr("execution.daemon.send_alert", lambda *a, **kw: True)
        calls = 0

        def boom(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("transient data outage")

        monkeypatch.setattr("execution.daemon.execute_rebalance_cycle", boom)
        prev_sigint = signal.getsignal(signal.SIGINT)
        try:
            run_daemon(
                client, store, PRESETS["m3"],
                execute=True, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=0.0, poll_seconds=0.0,
                error_cooldown_s=0.0, max_ticks=6, now_fn=lambda: mon_open_utc,
            )
            assert calls == MAX_ERROR_RETRIES
            assert signal.getsignal(signal.SIGINT) is prev_sigint
        finally:
            store.close()

    def test_daemon_eod_snapshot_skips_dry_run_and_persists_in_execute_mode(self, tmp_path):
        """Dry-run daemon (execute=False) must NOT write EOD snapshots into live risk history."""
        bars, as_of = _fixture_universe()
        # Monday 16:10 EDT (20:10 UTC) — inside the >= 16:05 NY EOD snapshot window
        eod_utc = datetime(2026, 8, 17, 20, 10, tzinfo=timezone.utc)
        client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=100_000.0, is_open=False)
        store = AlpacaStateStore(tmp_path / "daemon_eod.sqlite")
        try:
            _, kd0, dd0 = store.build_kill_switch(1860.0, persist=True)
            store.record_snapshot(
                ny_date=as_of, equity_usd=1860.0, cash_usd=1860.0,
                drawdown_pct=dd0, decision=kd0, positions={},
            )
            # 1. Dry-run daemon (execute=False, uncapped) must NOT write $100k into peak_equity_usd
            run_daemon(
                client, store, PRESETS["m3"],
                execute=False, capital_cap_usd=None, feed="iex",
                heartbeat_minutes=0.0, poll_seconds=0.0,
                max_ticks=1, now_fn=lambda: eod_utc,
            )
            assert store.peak_equity_usd() == pytest.approx(1860.0)

            # 2. Execution daemon (execute=True, capped at $1,860) DOES persist EOD snapshot cleanly
            run_daemon(
                client, store, PRESETS["m3"],
                execute=True, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=0.0, poll_seconds=0.0,
                max_ticks=1, now_fn=lambda: eod_utc,
            )
            row = store._conn.execute("SELECT COUNT(*) AS n FROM equity_snapshots").fetchone()
            assert int(row["n"]) == 2
            assert store.peak_equity_usd() == pytest.approx(1860.0)
        finally:
            store.close()

    def test_unposted_terminal_fill_remains_discoverable_and_reconciles_atomically(self, tmp_path):
        """Even if a terminal order_fills row exists without an applied_sleeve_fills entry,
        unreconciled_orders() must still surface it and reconcile_pending_orders() must post it once."""
        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        store = AlpacaStateStore(tmp_path / "atomic_fill.sqlite")
        try:
            store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=0.0, capital_cap_usd=1860.0, persist=True
            )
            _, kd0, dd0 = store.build_kill_switch(1860.0, persist=True)
            run_id = store.start_rebalance_run(
                period_key="2026-W49", rebal_date=as_of, as_of_date=as_of,
                preset="m3", dry_run=False, equity_usd=1860.0, peak_equity_usd=1860.0,
                drawdown_pct=dd0, decision=kd0, target_weights={"BIL": 1.0},
            )
            # Simulate a filled order_fills row whose sleeve ledger posting was interrupted
            store.record_order_submitted(
                run_id=run_id, client_order_id="cid-unposted-1", broker_order_id="b-99",
                symbol="BIL", side="buy", requested_usd=900.0, requested_qty=None,
                status="filled", filled_qty=10.0, filled_avg_price=90.0, quote_mid=90.0,
            )
            pending = store.unreconciled_orders()
            assert len(pending) == 1
            assert pending[0]["client_order_id"] == "cid-unposted-1"

            client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=99_100.0, is_open=True)
            client._orders_by_cid["cid-unposted-1"] = AlpacaOrder(
                "b-99", "cid-unposted-1", "BIL", "buy", "filled", 900.0, None, 10.0, 90.0, now_mon, now_mon
            )
            from execution.rebalancer import reconcile_pending_orders

            assert reconcile_pending_orders(client, store, 1860.0) == 1
            assert float(store.get_kv("sleeve_cash_usd") or "0") == pytest.approx(960.0)
            assert store.unreconciled_orders() == []
        finally:
            store.close()

    def test_sleeve_baseline_excludes_uncapped_fills_from_reconciliation_and_repair(self, tmp_path):
        path = tmp_path / "sleeve_baseline.sqlite"
        as_of = date(2026, 11, 20)
        with AlpacaStateStore(path) as store:
            _, kd, dd = store.build_kill_switch(100_000.0, persist=False)
            run_id = store.start_rebalance_run(
                period_key="2026-W48", rebal_date=as_of, as_of_date=as_of,
                preset="m3", dry_run=False, equity_usd=100_000.0, peak_equity_usd=100_000.0,
                drawdown_pct=dd, decision=kd, target_weights={"BIL": 1.0},
            )
            store.record_order_fill(
                run_id=run_id, client_order_id="uncapped-buy", broker_order_id="b1",
                symbol="BIL", side="buy", requested_usd=900.0, requested_qty=None,
                status="filled", filled_qty=10.0, filled_avg_price=90.0, quote_mid=90.0,
            )
            # The existing holding has appreciated to $1,000 when the cap is first enabled.
            assert store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=1000.0, capital_cap_usd=1860.0,
            ) == pytest.approx((1860.0, 860.0))

        with AlpacaStateStore(path) as store:
            assert store.unreconciled_orders() == []
            assert store.apply_sleeve_fill(
                side="buy", filled_qty=10.0, filled_avg_price=90.0, client_order_id="uncapped-buy",
            ) == pytest.approx(860.0)
            assert store._conn.execute("SELECT COUNT(*) FROM applied_sleeve_fills").fetchone()[0] == 0
            store.record_order_fill(
                run_id=run_id, client_order_id="later-sell", broker_order_id="b2",
                symbol="BIL", side="sell", requested_usd=None, requested_qty=2.0,
                status="filled", filled_qty=2.0, filled_avg_price=100.0, quote_mid=100.0,
            )
            assert [row["client_order_id"] for row in store.unreconciled_orders()] == ["later-sell"]
            repaired = store.repair_state(current_equity_usd=1860.0, capital_cap_usd=1860.0)
            assert repaired["sleeve_cash_usd"] == pytest.approx(1060.0)
            assert store.unreconciled_orders() == []

    def test_daemon_heartbeat_resumes_risk_after_partial_fill_reconciles(self, tmp_path, monkeypatch, caplog):
        now = datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc)
        client = FakeAlpacaClient(bars={}, equity=100_000.0, is_open=False)
        alerts = []
        tick = 0
        monkeypatch.setattr("execution.daemon.time", SimpleNamespace(monotonic=lambda: tick * 60.0))
        monkeypatch.setattr("execution.daemon.send_alert", lambda title, *a, **kw: alerts.append((tick, title)))
        caplog.set_level("INFO")

        with AlpacaStateStore(tmp_path / "heartbeat.sqlite") as store:
            store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=900.0, capital_cap_usd=1860.0,
            )
            _, kd, dd = store.build_kill_switch(1860.0, persist=False)
            store.record_snapshot(
                ny_date=now.date(), equity_usd=1860.0, cash_usd=960.0,
                drawdown_pct=dd, decision=kd, positions={"BIL": 900.0},
            )
            run_id = store.start_rebalance_run(
                period_key="2026-W34", rebal_date=now.date(), as_of_date=now.date(),
                preset="m3", dry_run=False, equity_usd=1860.0, peak_equity_usd=1860.0,
                drawdown_pct=dd, decision=kd, target_weights={"BIL": 1.0},
            )
            build_kill_switch = store.build_kill_switch
            valuations = []

            def record_valuation(equity, **kwargs):
                valuations.append((tick, equity))
                return build_kill_switch(equity, **kwargs)

            monkeypatch.setattr(store, "build_kill_switch", record_valuation)

            def next_tick():
                nonlocal tick
                tick += 1
                if tick == 1:
                    client._positions["BIL"] = AlpacaPosition("BIL", 10.0, 900.0, 90.0, 90.0, 0.0)
                elif tick == 2:
                    store.record_order_submitted(
                        run_id=run_id, client_order_id="pending-sell", broker_order_id="b1",
                        symbol="BIL", side="sell", requested_usd=None, requested_qty=10.0,
                        status="new", filled_qty=0.0, filled_avg_price=None, quote_mid=90.0,
                    )
                    client._positions["BIL"] = AlpacaPosition("BIL", 5.0, 450.0, 90.0, 90.0, 0.0)
                    client._orders_by_cid["pending-sell"] = AlpacaOrder(
                        "b1", "pending-sell", "BIL", "sell", "partially_filled", None, 10.0, 5.0, 90.0, now, None,
                    )
                else:
                    client._positions.clear()
                    client._orders_by_cid["pending-sell"] = AlpacaOrder(
                        "b1", "pending-sell", "BIL", "sell", "filled", None, 10.0, 10.0, 60.0, now, now,
                    )
                return now

            assert run_daemon(
                client, store, PRESETS["m3"], execute=True, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=1.0, poll_seconds=0.0, max_ticks=3, now_fn=next_tick,
            ) == 0
            assert valuations == [(1, 1860.0), (3, 1560.0)]
            assert alerts == [(3, "[PAPER_EXEC] KillSwitch -> HALTED")]
            assert "reconciliation pending: 1 unresolved managed order(s)" in caplog.text
            assert store.unreconciled_orders() == []

    def test_run_snapshot_defers_while_managed_orders_unresolved(self, tmp_path):
        """run_snapshot() must defer valuation/persistence while unresolved managed orders exist."""
        from execution.rebalancer import run_snapshot

        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        pending = AlpacaOrder("o1", "cid-open", "BIL", "buy", "new", 500.0, None, 0.0, None, now_mon, None)
        client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=100_000.0, is_open=False, open_orders=[pending])
        store = AlpacaStateStore(tmp_path / "snap_defer.sqlite")
        try:
            rc_defer = run_snapshot(client, store, PRESETS["m3"], 1860.0)
            assert rc_defer == 3
            row0 = store._conn.execute("SELECT COUNT(*) AS n FROM equity_snapshots").fetchone()
            assert int(row0["n"]) == 0

            # Once open order clears, snapshot succeeds and persists cleanly
            client._open_orders.clear()
            rc_ok = run_snapshot(client, store, PRESETS["m3"], 1860.0)
            assert rc_ok == 0
            row1 = store._conn.execute("SELECT COUNT(*) AS n FROM equity_snapshots").fetchone()
            assert int(row1["n"]) == 1
        finally:
            store.close()

    def test_dry_run_daemon_failures_do_not_consume_execution_retries(self, tmp_path, monkeypatch):
        """Dry-run rebalance exceptions / rc=3 must NEVER burn persisted execution retry budget."""
        bars, _ = _fixture_universe()
        mon_open_utc = datetime(2026, 8, 17, 14, 0, tzinfo=timezone.utc)
        client = FakeAlpacaClient(bars=bars, is_open=True)
        store = AlpacaStateStore(tmp_path / "dry_retries.sqlite")

        def boom(*args, **kwargs):
            raise RuntimeError("dry-run data outage")

        monkeypatch.setattr("execution.daemon.execute_rebalance_cycle", boom)
        try:
            run_daemon(
                client, store, PRESETS["m3"],
                execute=False, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=0.0, poll_seconds=0.0,
                error_cooldown_s=0.0, max_ticks=5, now_fn=lambda: mon_open_utc,
            )
            pkey = rebalance_period_key(mon_open_utc.date(), "weekly")
            assert store.failure_retry_count(pkey, "m3") == 0
        finally:
            store.close()

    def test_heartbeat_defers_on_open_orders_and_sleeve_cash_change(self, tmp_path, monkeypatch):
        """Heartbeat must defer valuation when managed open orders exist OR sleeve_cash changes mid-read."""
        bars, _ = _fixture_universe()
        closed_utc = datetime(2026, 8, 17, 12, 0, tzinfo=timezone.utc)
        pending = AlpacaOrder("o1", "cid-hb", "BIL", "buy", "new", 100.0, None, 0.0, None, closed_utc, None)
        client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=100_000.0, is_open=False, open_orders=[pending])
        store = AlpacaStateStore(tmp_path / "hb_gate.sqlite")
        hb_calls = 0

        def count_hb(*args, **kwargs):
            nonlocal hb_calls
            hb_calls += 1
            return "HEARTBEAT"

        monkeypatch.setattr("execution.daemon.format_heartbeat", count_hb)
        try:
            # 1. Open managed broker order -> heartbeat valuation MUST be deferred
            run_daemon(
                client, store, PRESETS["m3"],
                execute=False, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=15.0, poll_seconds=0.0,
                max_ticks=1, now_fn=lambda: closed_utc,
            )
            assert hb_calls == 0

            # 2. Clear open orders, but mutate sleeve_cash_usd while list_positions() executes -> skip valuation
            client._open_orders.clear()
            store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=0.0, capital_cap_usd=1860.0, persist=True
            )
            orig_list_pos = client.list_positions

            def racing_list_positions():
                store.set_kv("sleeve_cash_usd", "900.000000")
                return orig_list_pos()

            client.list_positions = racing_list_positions  # type: ignore[method-assign]
            run_daemon(
                client, store, PRESETS["m3"],
                execute=False, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=15.0, poll_seconds=0.0,
                max_ticks=1, now_fn=lambda: closed_utc,
            )
            assert hb_calls == 0

            # 3. Clean read -> heartbeat valuation runs normally
            client.list_positions = orig_list_pos  # type: ignore[method-assign]
            run_daemon(
                client, store, PRESETS["m3"],
                execute=False, capital_cap_usd=1860.0, feed="iex",
                heartbeat_minutes=15.0, poll_seconds=0.0,
                max_ticks=1, now_fn=lambda: closed_utc,
            )
            assert hb_calls == 1
        finally:
            store.close()

    def test_uncapped_live_rebalance_rejected_against_capped_state_file(self, tmp_path):
        """Uncapped live execution / snapshot must fail fast (rc=3) on a capped virtual-sleeve state DB."""
        from execution.rebalancer import run_snapshot

        bars, as_of = _fixture_universe()
        now_mon = datetime(as_of.year, as_of.month, as_of.day, 20, 10, tzinfo=timezone.utc)
        client = FakeAlpacaClient(bars=bars, equity=100_000.0, cash=100_000.0, is_open=True)
        store = AlpacaStateStore(tmp_path / "capped_guard.sqlite")
        try:
            store.compute_tracked_equity(
                account_equity=100_000.0, managed_pos_val=0.0, capital_cap_usd=1860.0, persist=True
            )
            rc_exec, _ = execute_rebalance_cycle(
                client, store, PRESETS["m3"], dry_run=False, capital_cap_usd=None, now_utc=now_mon
            )
            assert rc_exec == 3
            assert len(client.submitted) == 0
            assert run_snapshot(client, store, PRESETS["m3"], capital_cap_usd=None) == 3
        finally:
            store.close()

    def test_killswitch_cooldown_tracks_distinct_period_keys_without_double_counting(self, tmp_path):
        """Alternating period keys (e.g. W49 -> BW25 -> W49) must not double-count W49 during one hard halt."""
        store = AlpacaStateStore(tmp_path / "ks_distinct.sqlite")
        try:
            _, kd0, dd0 = store.build_kill_switch(2000.0, persist=True)
            store.record_snapshot(
                ny_date=date(2026, 11, 20), equity_usd=2000.0, cash_usd=2000.0,
                drawdown_pct=dd0, decision=kd0, positions={},
            )
            store.build_kill_switch(1690.0, advance_period=True, persist=True, period_key="2026-W48")
            store.build_kill_switch(1760.0, advance_period=True, persist=True, period_key="2026-W49")
            store.build_kill_switch(1760.0, advance_period=True, persist=True, period_key="2026-BW25")
            # Re-visiting 2026-W49 must NOT increment again (still 2, not 3!)
            store.build_kill_switch(1760.0, advance_period=True, persist=True, period_key="2026-W49")
            assert store.get_kv("ks_periods_since_halt") == "2"
        finally:
            store.close()
