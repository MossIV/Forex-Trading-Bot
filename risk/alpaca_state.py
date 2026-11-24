"""Persistent SQLite state, high-water mark, idempotency, and slippage ledger for Alpaca Macro RP.

Stored under `state/alpaca_macro_rp.sqlite` (gitignored). Ensures that across 24/7 Linux VPS
restarts or cron/systemd re-triggers:
  1. The D-010 KillSwitch high-water mark (`peak_equity_usd`) never resets on reboot.
  2. A weekly/biweekly rebalance period (`YYYY-Www`) is never executed twice unless forced.
  3. Every live/paper fill logs realized slippage in bps against pre-trade quote mid so live
     execution quality is continuously audited against D-075's 2 bps/side backtest assumption.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from risk.killswitch import KillDecision, KillSwitch, KillSwitchConfig

DEFAULT_ALPACA_STATE_PATH = Path("state/alpaca_macro_rp.sqlite")

__all__ = [
    "DEFAULT_ALPACA_STATE_PATH",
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
            """
        )
        self._conn.commit()

    def get_kv(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM kv_state WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_kv(self, key: str, value: str) -> None:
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
                self.set_kv("sleeve_cash_usd", f"{sleeve_cash:.6f}")
                self.set_kv("sleeve_initial_cap_usd", f"{float(capital_cap_usd):.6f}")

        sleeve_equity = min(float(account_equity), sleeve_cash + float(managed_pos_val))
        return sleeve_equity, sleeve_cash

    def apply_sleeve_fill(
        self,
        *,
        side: str,
        filled_qty: float,
        filled_avg_price: float | None,
        client_order_id: str | None = None,
    ) -> float | None:
        """Idempotently debit/credit the virtual sleeve cash ledger on a filled order."""
        stored = self.get_kv("sleeve_cash_usd")
        if stored is None or filled_avg_price is None or filled_qty <= 0 or filled_avg_price <= 0:
            return float(stored) if stored is not None else None
        if client_order_id:
            seen = self._conn.execute(
                "SELECT 1 FROM applied_sleeve_fills WHERE client_order_id = ?",
                (client_order_id,),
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
        self.set_kv("sleeve_cash_usd", f"{cash:.6f}")
        return cash

    def unreconciled_orders(self) -> list[dict[str, Any]]:
        """Return latest order_fills rows whose client_order_id is still non-terminal."""
        rows = self._conn.execute(
            """
            SELECT f.*
            FROM order_fills f
            INNER JOIN (
                SELECT client_order_id, MAX(id) AS max_id
                FROM order_fills
                GROUP BY client_order_id
            ) latest ON f.id = latest.max_id
            WHERE f.status NOT IN ('filled', 'canceled', 'expired', 'rejected', 'suspended')
            ORDER BY f.id ASC
            """
        ).fetchall()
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
        self._conn.commit()
        return slip_bps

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
            init_cap = float(self.get_kv("sleeve_initial_cap_usd") or capital_cap_usd)
            rows = self._conn.execute(
                """
                SELECT client_order_id, side, MAX(filled_qty) AS fq, MAX(filled_avg_price) AS fp
                FROM order_fills
                WHERE status = 'filled' AND filled_qty > 0 AND filled_avg_price IS NOT NULL
                GROUP BY client_order_id, side
                """
            ).fetchall()
            cash = init_cap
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
    ) -> tuple[KillSwitch, KillDecision, float]:
        """Reconstruct a D-010 KillSwitch anchored at the persisted all-time high-water mark."""
        stored_peak = self.peak_equity_usd()
        hwm = max(current_equity_usd, stored_peak) if stored_peak is not None else current_equity_usd
        ks = KillSwitch(config or KillSwitchConfig(), initial_equity=hwm)
        decision = ks.evaluate(current_equity_usd)
        dd = ks.drawdown(current_equity_usd)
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
        return int(cur.lastrowid)

    def finish_rebalance_run(self, run_id: int, status: str, notes: str = "") -> None:
        self._conn.execute(
            "UPDATE rebalance_runs SET status = ?, notes = ? WHERE id = ?",
            (status, notes, int(run_id)),
        )
        self._conn.commit()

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
