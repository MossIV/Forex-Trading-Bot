"""Persistent SQLite state, high-water mark, idempotency, and slippage ledger for Alpaca Macro RP.

Stored under `state/alpaca_macro_rp.sqlite` (gitignored). Ensures that across 24/7 Linux VPS
restarts or cron/systemd re-triggers:
  1. The D-010 KillSwitch high-water mark (`peak_equity_usd`) never resets on reboot.
  2. A weekly/biweekly rebalance period (`YYYY-Www`) is never executed twice unless forced.
  3. Every live/paper fill logs realized slippage in bps against pre-trade quote mid so live
     execution quality is continuously audited against D-075's 2 bps/side backtest assumption.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from risk.killswitch import KillDecision, KillState, KillSwitch, KillSwitchConfig

DEFAULT_ALPACA_STATE_PATH = Path("state/alpaca_macro_rp.sqlite")
# D-010 thresholds (5% caution / 10% soft / 15% hard / 2% recovery margin) with weekly-cadence
# hard-halt cooldown (4 rebalance periods ~= 1 month instead of 20 intraday FX trades).
ALPACA_KILLSWITCH_CONFIG = KillSwitchConfig(cooldown_trades=4)

__all__ = [
    "DEFAULT_ALPACA_STATE_PATH",
    "ALPACA_KILLSWITCH_CONFIG",
    "AlpacaStateStore",
    "rebalance_period_key",
]


def rebalance_period_key(rebal_date: date, cadence: str) -> str:
    """Deterministic idempotency key for a rebalance period."""
    iso_year, iso_week, _ = rebal_date.isocalendar()
    if cadence == "biweekly":
        bucket = (iso_week - 1) // 2 + 1
        return f"{iso_year}-BW{bucket:02d}"
    return f"{iso_year}-W{iso_week:02d}"


class AlpacaStateStore:
    def __init__(self, path: Path | str = DEFAULT_ALPACA_STATE_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA busy_timeout=15000;")
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "AlpacaStateStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def _write_tx(self) -> Iterator[None]:
        """Acquire an exclusive SQLite write lock (BEGIN IMMEDIATE) before reading and writing."""
        if self._conn.in_transaction:
            yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_utc TEXT NOT NULL,
                ny_date TEXT NOT NULL,
                equity_usd REAL NOT NULL,
                cash_usd REAL NOT NULL,
                peak_equity_usd REAL NOT NULL,
                drawdown_pct REAL NOT NULL,
                kill_state TEXT NOT NULL,
                positions_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rebalance_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_utc TEXT NOT NULL,
                period_key TEXT NOT NULL,
                rebal_date TEXT NOT NULL,
                as_of_date TEXT NOT NULL,
                preset TEXT NOT NULL,
                dry_run INTEGER NOT NULL,
                equity_usd REAL NOT NULL,
                peak_equity_usd REAL NOT NULL,
                drawdown_pct REAL NOT NULL,
                kill_state TEXT NOT NULL,
                target_weights_json TEXT NOT NULL,
                status TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS order_fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                ts_utc TEXT NOT NULL,
                client_order_id TEXT NOT NULL,
                broker_order_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                requested_usd REAL,
                requested_qty REAL,
                status TEXT NOT NULL,
                filled_qty REAL NOT NULL,
                filled_avg_price REAL,
                quote_mid REAL,
                slippage_bps REAL,
                FOREIGN KEY(run_id) REFERENCES rebalance_runs(id)
            );

            CREATE TABLE IF NOT EXISTS kv_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_utc TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS applied_sleeve_fills (
                client_order_id TEXT PRIMARY KEY,
                side TEXT NOT NULL,
                notional_usd REAL NOT NULL,
                applied_utc TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sleeve_baseline_fills (
                client_order_id TEXT PRIMARY KEY
            );

            CREATE TABLE IF NOT EXISTS applied_sleeve_dividends (
                activity_id TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                pay_date TEXT NOT NULL,
                net_amount_usd REAL NOT NULL,
                applied_utc TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def get_kv(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM kv_state WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_kv(self, key: str, value: str, *, commit: bool = True) -> None:
        self._conn.execute(
            """
            INSERT INTO kv_state (key, value, updated_utc)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_utc = excluded.updated_utc
            """,
            (key, value, datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        if commit:
            self._conn.commit()

    def compute_tracked_equity(
        self,
        *,
        account_equity: float,
        managed_pos_val: float,
        capital_cap_usd: float | None,
        persist: bool = True,
    ) -> tuple[float, float | None]:
        """Compute true MTM equity & virtual cash for the managed sleeve.

        When ``capital_cap_usd`` is None, tracks full ``account_equity``.
        When ``capital_cap_usd`` is set (e.g. $1,860 inside a $100k paper account), tracks a
        persistent virtual sleeve cash ledger (``sleeve_cash_usd``) updated on every fill so:
          - Drawdowns below ``capital_cap_usd`` are measured accurately for D-010 KillSwitch
            (never masked by clamping back up to the initial cap), AND
          - Gains above ``capital_cap_usd`` compound naturally rather than staying flat.
        """
        if capital_cap_usd is None:
            return float(account_equity), None
        if capital_cap_usd <= 0:
            raise ValueError(f"capital_cap_usd must be positive, got {capital_cap_usd}")

        stored = self.get_kv("sleeve_cash_usd")
        if stored is not None:
            sleeve_cash = float(stored)
        else:
            sleeve_cash = max(0.0, float(capital_cap_usd) - float(managed_pos_val))
            if persist:
                with self._write_tx():
                    existing = self.get_kv("sleeve_cash_usd")
                    if existing is not None:
                        sleeve_cash = float(existing)
                    else:
                        # The position valuation already reflects terminal executions before the sleeve existed.
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO sleeve_baseline_fills (client_order_id)
                            SELECT client_order_id FROM order_fills
                            WHERE id IN (SELECT MAX(id) FROM order_fills GROUP BY client_order_id)
                              AND status IN ('filled', 'canceled', 'expired', 'rejected', 'suspended')
                              AND filled_qty > 0
                            """
                        )
                        self.set_kv("sleeve_cash_usd", f"{sleeve_cash:.6f}", commit=False)
                        # Always record opening cash (even when no historical fill rows exist) so
                        # repair_state preserves pre-existing positions opened before the DB tracked fills.
                        self.set_kv("sleeve_initial_cash_usd", f"{sleeve_cash:.6f}", commit=False)
                        self.set_kv("sleeve_initial_cap_usd", f"{float(capital_cap_usd):.6f}", commit=False)
                        if self.get_kv("sleeve_initialized_date") is None:
                            self.set_kv(
                                "sleeve_initialized_date", datetime.now(timezone.utc).date().isoformat(), commit=False,
                            )

        sleeve_equity = min(float(account_equity), sleeve_cash + float(managed_pos_val))
        return sleeve_equity, sleeve_cash

    def sleeve_start_date(self) -> date | None:
        """Return the UTC date on which the virtual sleeve cap was first initialized."""
        raw = self.get_kv("sleeve_initialized_date")
        if raw:
            return date.fromisoformat(raw[:10])
        row = self._conn.execute(
            "SELECT MIN(rebal_date) AS first_d FROM rebalance_runs WHERE dry_run = 0"
        ).fetchone()
        if row is not None and row["first_d"]:
            return date.fromisoformat(str(row["first_d"])[:10])
        row2 = self._conn.execute(
            "SELECT updated_utc FROM kv_state WHERE key = 'sleeve_cash_usd'"
        ).fetchone()
        if row2 is not None and row2["updated_utc"]:
            return date.fromisoformat(str(row2["updated_utc"])[:10])
        return None

    def apply_sleeve_dividend(
        self,
        *,
        activity_id: str,
        symbol: str,
        pay_date: date,
        net_amount_usd: float,
    ) -> float | None:
        """Idempotently credit a cash ETF dividend to the virtual sleeve cash ledger.

        Returns the updated ``sleeve_cash_usd`` when newly credited, or ``None`` if the
        dividend was already applied, non-positive, or sleeve-cap tracking is inactive.
        """
        if net_amount_usd <= 0 or not activity_id:
            return None
        with self._write_tx():
            stored = self.get_kv("sleeve_cash_usd")
            if stored is None:
                return None
            seen = self._conn.execute(
                "SELECT 1 FROM applied_sleeve_dividends WHERE activity_id = ?",
                (activity_id,),
            ).fetchone()
            if seen is not None:
                return None
            cash = float(stored) + float(net_amount_usd)
            self._conn.execute(
                """
                INSERT INTO applied_sleeve_dividends (activity_id, symbol, pay_date, net_amount_usd, applied_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    activity_id,
                    symbol.upper(),
                    pay_date.isoformat(),
                    float(net_amount_usd),
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            self.set_kv("sleeve_cash_usd", f"{cash:.6f}", commit=False)
        return cash

    def total_sleeve_dividends_usd(self) -> float:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(net_amount_usd), 0.0) AS tot FROM applied_sleeve_dividends"
        ).fetchone()
        return float(row["tot"]) if row is not None else 0.0

    def apply_sleeve_fill(
        self,
        *,
        side: str,
        filled_qty: float,
        filled_avg_price: float | None,
        client_order_id: str | None = None,
        commit: bool = True,
    ) -> float | None:
        """Idempotently debit/credit the virtual sleeve cash ledger on a filled order."""
        def _apply_locked() -> float | None:
            stored = self.get_kv("sleeve_cash_usd")
            if stored is None or filled_avg_price is None or filled_qty <= 0 or filled_avg_price <= 0:
                return float(stored) if stored is not None else None
            if client_order_id:
                seen = self._conn.execute(
                    """
                    SELECT 1 FROM applied_sleeve_fills WHERE client_order_id = ?
                    UNION ALL
                    SELECT 1 FROM sleeve_baseline_fills WHERE client_order_id = ?
                    """,
                    (client_order_id, client_order_id),
                ).fetchone()
                if seen is not None:
                    return float(stored)
            cash = float(stored)
            notional = float(filled_qty) * float(filled_avg_price)
            if side.lower() == "sell":
                cash += notional
            elif side.lower() == "buy":
                cash = max(0.0, cash - notional)
            if client_order_id:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO applied_sleeve_fills (client_order_id, side, notional_usd, applied_utc)
                    VALUES (?, ?, ?, ?)
                    """,
                    (client_order_id, side.lower(), notional, datetime.now(timezone.utc).isoformat(timespec="seconds")),
                )
            self.set_kv("sleeve_cash_usd", f"{cash:.6f}", commit=False)
            return cash

        if commit:
            with self._write_tx():
                return _apply_locked()
        return _apply_locked()

    def unreconciled_orders(
        self,
        *,
        include_sleeve: bool | None = None,
        symbols: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return latest order_fills rows still non-terminal or missing sleeve ledger posting.

        Pass ``include_sleeve=(capital_cap_usd is not None)`` so uncapped invocations never loop
        on sleeve-owned terminal rows, and ``symbols=cfg.all_symbols`` to scope to managed ETFs.
        """
        sleeve_active = (self.get_kv("sleeve_cash_usd") is not None) if include_sleeve is None else bool(include_sleeve)
        sym_filter = sorted({s.upper() for s in symbols}) if symbols is not None else None

        params: list[Any] = []
        where_clauses: list[str] = []
        if sleeve_active:
            where_clauses.append(
                """(
                    f.status NOT IN ('filled', 'canceled', 'expired', 'rejected', 'suspended')
                    OR (
                        f.filled_qty > 0
                        AND f.filled_avg_price IS NOT NULL
                        AND f.client_order_id NOT IN (SELECT client_order_id FROM applied_sleeve_fills)
                        AND f.client_order_id NOT IN (SELECT client_order_id FROM sleeve_baseline_fills)
                    )
                )"""
            )
        else:
            where_clauses.append("f.status NOT IN ('filled', 'canceled', 'expired', 'rejected', 'suspended')")

        if sym_filter is not None:
            if not sym_filter:
                return []
            placeholders = ",".join("?" for _ in sym_filter)
            where_clauses.append(f"f.symbol IN ({placeholders})")
            params.extend(sym_filter)

        sql = f"""
            SELECT f.*
            FROM order_fills f
            INNER JOIN (
                SELECT client_order_id, MAX(id) AS max_id
                FROM order_fills
                GROUP BY client_order_id
            ) latest ON f.id = latest.max_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY f.id ASC
        """
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def update_order_fill_terminal(
        self,
        *,
        row_id: int,
        side: str,
        status: str,
        filled_qty: float,
        filled_avg_price: float | None,
        quote_mid: float | None,
        commit: bool = True,
    ) -> float | None:
        """Update a previously non-terminal order_fills row once broker confirms terminal status."""
        slip_bps: float | None = None
        if filled_avg_price is not None and quote_mid is not None and quote_mid > 0:
            sign = 1.0 if side.lower() == "buy" else -1.0
            slip_bps = sign * ((filled_avg_price - quote_mid) / quote_mid) * 10_000.0
        self._conn.execute(
            """
            UPDATE order_fills
            SET status = ?, filled_qty = ?, filled_avg_price = ?, slippage_bps = ?
            WHERE id = ?
            """,
            (status.lower(), float(filled_qty), filled_avg_price, slip_bps, int(row_id)),
        )
        if commit:
            self._conn.commit()
        return slip_bps

    def commit_terminal_order_fill(
        self,
        *,
        row_id: int,
        client_order_id: str,
        side: str,
        status: str,
        filled_qty: float,
        filled_avg_price: float | None,
        quote_mid: float | None,
        post_to_sleeve: bool,
    ) -> tuple[float | None, float | None]:
        """Atomically persist terminal order status AND sleeve cash ledger update under BEGIN IMMEDIATE."""
        with self._write_tx():
            new_cash: float | None = None
            if post_to_sleeve and filled_qty > 0:
                new_cash = self.apply_sleeve_fill(
                    side=side,
                    filled_qty=filled_qty,
                    filled_avg_price=filled_avg_price,
                    client_order_id=client_order_id,
                    commit=False,
                )
            slip_bps = self.update_order_fill_terminal(
                row_id=row_id,
                side=side,
                status=status,
                filled_qty=filled_qty,
                filled_avg_price=filled_avg_price,
                quote_mid=quote_mid,
                commit=False,
            )
        return slip_bps, new_cash

    def repair_state(
        self,
        *,
        current_equity_usd: float,
        capital_cap_usd: float | None = None,
    ) -> dict[str, Any]:
        """Repair poisoned high-water mark & verify sleeve cash from unique filled orders."""
        old_peak = self.peak_equity_usd()
        recomputed_cash: float | None = None
        if capital_cap_usd is not None:
            initial_cash = float(
                self.get_kv("sleeve_initial_cash_usd") or self.get_kv("sleeve_initial_cap_usd") or capital_cap_usd
            )
            rows = self._conn.execute(
                """
                SELECT client_order_id, side, MAX(filled_qty) AS fq, MAX(filled_avg_price) AS fp
                FROM order_fills
                WHERE status IN ('filled', 'canceled', 'expired', 'rejected', 'suspended')
                  AND filled_qty > 0 AND filled_avg_price IS NOT NULL
                  AND client_order_id NOT IN (SELECT client_order_id FROM sleeve_baseline_fills)
                GROUP BY client_order_id, side
                """
            ).fetchall()
            cash = initial_cash
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for r in rows:
                notional = float(r["fq"]) * float(r["fp"])
                if str(r["side"]).lower() == "sell":
                    cash += notional
                elif str(r["side"]).lower() == "buy":
                    cash = max(0.0, cash - notional)
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO applied_sleeve_fills (client_order_id, side, notional_usd, applied_utc)
                    VALUES (?, ?, ?, ?)
                    """,
                    (str(r["client_order_id"]), str(r["side"]).lower(), notional, now_iso),
                )
            cash += self.total_sleeve_dividends_usd()
            recomputed_cash = cash
            self.set_kv("sleeve_cash_usd", f"{cash:.6f}")

        # Clamp any inflated historical peak_equity_usd snapshots down to current true equity
        self._conn.execute(
            "UPDATE equity_snapshots SET peak_equity_usd = ? WHERE peak_equity_usd > ?",
            (float(current_equity_usd), float(current_equity_usd)),
        )
        self._conn.execute(
            "UPDATE rebalance_runs SET peak_equity_usd = ? WHERE peak_equity_usd > ?",
            (float(current_equity_usd), float(current_equity_usd)),
        )
        self._conn.commit()
        new_peak = self.peak_equity_usd() or float(current_equity_usd)
        repaired_dd = (new_peak - float(current_equity_usd)) / new_peak if new_peak > 0 else 0.0
        if repaired_dd < ALPACA_KILLSWITCH_CONFIG.caution_drawdown:
            self.set_kv("ks_halted_at_drawdown", "")
            self.set_kv("ks_reduced_at_drawdown", "")
            self.set_kv("ks_periods_since_halt", "0")
            self.set_kv("ks_counted_periods", "[]")
        return {
            "old_peak": old_peak,
            "new_peak": new_peak,
            "sleeve_cash_usd": recomputed_cash,
        }

    def peak_equity_usd(self) -> float | None:
        row = self._conn.execute(
            "SELECT MAX(peak_equity_usd) AS pk FROM equity_snapshots"
        ).fetchone()
        val = row["pk"] if row is not None else None
        return float(val) if val is not None else None

    def build_kill_switch(
        self,
        current_equity_usd: float,
        config: KillSwitchConfig | None = None,
        *,
        advance_period: bool = False,
        persist: bool = False,
        period_key: str | None = None,
    ) -> tuple[KillSwitch, KillDecision, float]:
        """Reconstruct a D-010 KillSwitch with persisted peak, hysteresis, and cooldown.

        * Hard halt (``>= 15%``): latches ``ks_halted_at_drawdown``; re-arms only when drawdown
          recovers by ``recovery_margin`` (2%) AND ``cooldown_trades`` weekly rebalance periods
          (default 4) have elapsed.
        * Soft halt (``>= 10%`` ``REDUCED``): latches ``ks_reduced_at_drawdown``; stays
          ``REDUCED`` (100% ``BIL``/``SHY``) until drawdown recovers by ``recovery_margin``
          (e.g. ``10.1% -> < 8.1%``), eliminating oscillation on the 10% boundary.
        * Pass ``advance_period=True`` ONLY on scheduled rebalance evaluations (never on 15m
          heartbeats or ``--status`` reads), and ``persist=True`` on rebalance/EOD snapshots.
        * When ``period_key`` is supplied, cooldown advances at most once per ``period_key`` so
          multiple spread-guard retries within the same week cannot burn multiple cooldown weeks.
        """
        cfg = config or ALPACA_KILLSWITCH_CONFIG
        stored_peak = self.peak_equity_usd()
        hwm = max(current_equity_usd, stored_peak) if stored_peak is not None else current_equity_usd
        ks = KillSwitch(cfg, initial_equity=hwm)

        raw_halted = (self.get_kv("ks_halted_at_drawdown") or "").strip()
        raw_reduced = (self.get_kv("ks_reduced_at_drawdown") or "").strip()
        raw_periods = (self.get_kv("ks_periods_since_halt") or "0").strip()
        raw_counted = (self.get_kv("ks_counted_periods") or "").strip()
        counted_periods: set[str] = set()
        if raw_counted:
            counted_periods = {str(p) for p in json.loads(raw_counted)}
        else:
            legacy_last = (self.get_kv("ks_last_advanced_period") or "").strip()
            if legacy_last:
                counted_periods.add(legacy_last)

        halted_at = float(raw_halted) if raw_halted else None
        reduced_at = float(raw_reduced) if raw_reduced else None
        periods_since_halt = int(raw_periods) if raw_periods else 0

        should_advance = advance_period and (period_key is None or period_key not in counted_periods)
        new_counted = set(counted_periods)

        dd = ks.drawdown(current_equity_usd)
        new_halted: float | None
        new_reduced: float | None

        if halted_at is not None:
            ks.halted_at_drawdown = halted_at
            ks.trades_since_halt = periods_since_halt
            decision = ks.evaluate(current_equity_usd, advance_cooldown=should_advance)
            new_halted = ks.halted_at_drawdown
            new_periods = ks.trades_since_halt
            if new_halted is None:
                new_counted.clear()
            elif should_advance and period_key is not None:
                new_counted.add(period_key)
            # If hard halt just cleared, still respect soft-halt tier if dd >= reduced_drawdown
            new_reduced = dd if (new_halted is None and dd >= cfg.reduced_drawdown) else None
        else:
            decision = ks.evaluate(current_equity_usd)
            new_halted = ks.halted_at_drawdown
            new_periods = 0
            if new_halted is not None:
                new_reduced = None
                new_counted = {period_key} if period_key is not None else set()
            elif dd >= cfg.reduced_drawdown:
                # Latch the initial trigger drawdown (keep existing trigger if already latched)
                new_reduced = reduced_at if reduced_at is not None else dd
            elif reduced_at is not None:
                rearm_level = reduced_at - cfg.recovery_margin
                if dd < rearm_level:
                    new_reduced = None
                else:
                    new_reduced = reduced_at
                    decision = KillDecision(
                        KillState.REDUCED,
                        cfg.reduced_size_factor,
                        False,
                        False,
                        f"soft-halt hysteresis active: drawdown {dd:.2%} has not recovered below {rearm_level:.2%}",
                    )
            else:
                new_reduced = None

        if persist:
            with self._write_tx():
                self.set_kv("ks_halted_at_drawdown", f"{new_halted:.6f}" if new_halted is not None else "", commit=False)
                self.set_kv("ks_reduced_at_drawdown", f"{new_reduced:.6f}" if new_reduced is not None else "", commit=False)
                self.set_kv("ks_periods_since_halt", str(int(new_periods)), commit=False)
                self.set_kv("ks_counted_periods", json.dumps(sorted(new_counted)), commit=False)

        return ks, decision, dd

    def record_snapshot(
        self,
        *,
        ny_date: date,
        equity_usd: float,
        cash_usd: float,
        drawdown_pct: float,
        decision: KillDecision,
        positions: Mapping[str, Any],
    ) -> float:
        """Persist a daily/run MTM equity snapshot and return the updated high-water mark."""
        stored_peak = self.peak_equity_usd()
        peak = max(equity_usd, stored_peak) if stored_peak is not None else equity_usd
        self._conn.execute(
            """
            INSERT INTO equity_snapshots
                (ts_utc, ny_date, equity_usd, cash_usd, peak_equity_usd, drawdown_pct, kill_state, positions_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ny_date.isoformat(),
                float(equity_usd),
                float(cash_usd),
                float(peak),
                float(drawdown_pct),
                decision.state.value,
                json.dumps(dict(positions), sort_keys=True),
            ),
        )
        self._conn.commit()
        return peak

    def has_completed_period(self, period_key: str, preset: str) -> bool:
        row = self._conn.execute(
            """
            SELECT 1 FROM rebalance_runs
            WHERE period_key = ? AND preset = ? AND dry_run = 0
              AND status IN ('completed', 'completed_partial_spread')
            LIMIT 1
            """,
            (period_key, preset),
        ).fetchone()
        return row is not None

    def spread_retry_count(self, period_key: str, preset: str) -> int:
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS n FROM rebalance_runs
            WHERE period_key = ? AND preset = ? AND dry_run = 0 AND status = 'deferred_spread'
            """,
            (period_key, preset),
        ).fetchone()
        return int(row["n"]) if row is not None else 0

    def next_order_tag(self, period_key: str, preset: str) -> str:
        """Compute deterministic order_tag for the next rebalance pass in this period.

        Increments past prior ``deferred_spread`` and ``completed*`` runs so two-pass spread
        retries and ``--force`` re-runs get fresh ``client_order_id``s, while ``partial_failure``
        timeout retries intentionally keep the same tag so ``_submit_idempotent`` never double-orders.
        """
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS n FROM rebalance_runs
            WHERE period_key = ? AND preset = ? AND dry_run = 0
              AND status IN ('deferred_spread', 'completed', 'completed_partial_spread')
            """,
            (period_key, preset),
        ).fetchone()
        prior = int(row["n"]) if row is not None else 0
        return f"v{prior + 1}"

    def record_safety_block(self, period_key: str, preset: str) -> int:
        """Persist a safety-block failure (rc=3) for daemon retry-cap accounting."""
        key = f"safety_block_count:{period_key}:{preset}"
        count = int(self.get_kv(key) or "0") + 1
        self.set_kv(key, str(count))
        return count

    def failure_retry_count(self, period_key: str, preset: str) -> int:
        """Total persisted rc=5 (partial_failure) + rc=3 (safety_block) failures for this period."""
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS n FROM rebalance_runs
            WHERE period_key = ? AND preset = ? AND dry_run = 0 AND status = 'partial_failure'
            """,
            (period_key, preset),
        ).fetchone()
        partial_n = int(row["n"]) if row is not None else 0
        safety_n = int(self.get_kv(f"safety_block_count:{period_key}:{preset}") or "0")
        return partial_n + safety_n

    def period_error_alert_sent(self, period_key: str, preset: str) -> bool:
        return self.get_kv(f"error_pause_alerted:{period_key}:{preset}") == "1"

    def mark_period_error_alert_sent(self, period_key: str, preset: str) -> None:
        self.set_kv(f"error_pause_alerted:{period_key}:{preset}", "1")

    def start_rebalance_run(
        self,
        *,
        period_key: str,
        rebal_date: date,
        as_of_date: date,
        preset: str,
        dry_run: bool,
        equity_usd: float,
        peak_equity_usd: float,
        drawdown_pct: float,
        decision: KillDecision,
        target_weights: Mapping[str, float],
    ) -> int:
        cur = self._conn.execute(
            """
            INSERT INTO rebalance_runs
                (ts_utc, period_key, rebal_date, as_of_date, preset, dry_run,
                 equity_usd, peak_equity_usd, drawdown_pct, kill_state, target_weights_json, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                period_key,
                rebal_date.isoformat(),
                as_of_date.isoformat(),
                preset,
                1 if dry_run else 0,
                float(equity_usd),
                float(peak_equity_usd),
                float(drawdown_pct),
                decision.state.value,
                json.dumps(dict(target_weights), sort_keys=True),
                "dry_run" if dry_run else "in_progress",
            ),
        )
        self._conn.commit()
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    def finish_rebalance_run(self, run_id: int, status: str, notes: str = "") -> None:
        self._conn.execute(
            "UPDATE rebalance_runs SET status = ?, notes = ? WHERE id = ?",
            (status, notes, int(run_id)),
        )
        self._conn.commit()

    def record_order_submitted(
        self,
        *,
        run_id: int,
        client_order_id: str,
        broker_order_id: str,
        symbol: str,
        side: str,
        requested_usd: float | None,
        requested_qty: float | None,
        status: str,
        filled_qty: float,
        filled_avg_price: float | None,
        quote_mid: float | None,
    ) -> int:
        """Persist an acknowledged order immediately before polling so crashes remain reconcilable."""
        slip_bps: float | None = None
        if filled_avg_price is not None and quote_mid is not None and quote_mid > 0:
            sign = 1.0 if side.lower() == "buy" else -1.0
            slip_bps = sign * ((filled_avg_price - quote_mid) / quote_mid) * 10_000.0
        cur = self._conn.execute(
            """
            INSERT INTO order_fills
                (run_id, ts_utc, client_order_id, broker_order_id, symbol, side,
                 requested_usd, requested_qty, status, filled_qty, filled_avg_price, quote_mid, slippage_bps)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(run_id),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                client_order_id,
                broker_order_id,
                symbol.upper(),
                side.lower(),
                requested_usd,
                requested_qty,
                status.lower(),
                float(filled_qty),
                filled_avg_price,
                quote_mid,
                slip_bps,
            ),
        )
        self._conn.commit()
        assert cur.lastrowid is not None
        return int(cur.lastrowid)

    def record_order_fill(
        self,
        *,
        run_id: int,
        client_order_id: str,
        broker_order_id: str,
        symbol: str,
        side: str,
        requested_usd: float | None,
        requested_qty: float | None,
        status: str,
        filled_qty: float,
        filled_avg_price: float | None,
        quote_mid: float | None,
    ) -> float | None:
        """Record an order result and compute signed execution slippage in bps (+ = worse than mid)."""
        slip_bps: float | None = None
        if filled_avg_price is not None and quote_mid is not None and quote_mid > 0:
            sign = 1.0 if side.lower() == "buy" else -1.0
            slip_bps = sign * ((filled_avg_price - quote_mid) / quote_mid) * 10_000.0

        self._conn.execute(
            """
            INSERT INTO order_fills
                (run_id, ts_utc, client_order_id, broker_order_id, symbol, side,
                 requested_usd, requested_qty, status, filled_qty, filled_avg_price, quote_mid, slippage_bps)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(run_id),
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                client_order_id,
                broker_order_id,
                symbol.upper(),
                side.lower(),
                requested_usd,
                requested_qty,
                status.lower(),
                float(filled_qty),
                filled_avg_price,
                quote_mid,
                slip_bps,
            ),
        )
        self._conn.commit()
        return slip_bps

    def recent_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM rebalance_runs ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def slippage_summary(self) -> dict[str, Any]:
        rows = self._conn.execute(
            "SELECT slippage_bps FROM order_fills WHERE status = 'filled' AND slippage_bps IS NOT NULL"
        ).fetchall()
        vals = [float(r["slippage_bps"]) for r in rows]
        if not vals:
            return {"fills": 0, "mean_bps": None, "max_bps": None}
        return {
            "fills": len(vals),
            "mean_bps": sum(vals) / len(vals),
            "max_bps": max(vals),
        }
