# `trading_1m` 10x Improvement Roadmap

Milestone-driven engineering plan for upgrading `trading_1m` from a robust execution harness into a quantitatively validated, sub-minute risk-managed, Greeks-aware SPY 0DTE/1DTE options trading system.

---

## Current Baseline & North-Star Goal Posts

| Dimension | Current Baseline | Target State (Post-Roadmap) |
|---|---|---|
| **Test Suite** | 77 unit tests (`test_config_and_main.py`: 18, `test_data_stream.py`: 10, `test_indicators.py`: 8, `test_options_executor.py`: 26, `test_risk_manager.py`: 11, `test_strategy.py`: 4) | 120+ unit tests covering backtest parity, sub-minute exits, TOD-RVOL, Greeks/sizing, and telemetry |
| **Exit Latency** | 1-minute bar close only (up to 60s blind spot) | `<= 2.5s` sub-minute option mark polling + trailing/breakeven stops |
| **`--dry-run` Fidelity** | Hardcoded `est_price = 1.50`, no live MTM | Live `select_contract()` + `OptionLatestQuoteRequest` MTM (offline fallback only) |
| **RVOL & Regime** | Rolling 20m same-day RVOL; `0.0σ` stop buffer; no chop filter | Time-of-day (20d median) RVOL + 5m EMA trend + VWAP cross-count chop gate + ATR stop buffer |
| **Contract & Sizing** | Strike-only (`ATM`/`ITM_1`), static `0DTE`, flat notional cap | Target-delta (`0.35–0.65`), stale-quote guard, `13:30 ET` 0DTE→1DTE rollover, `risk_to_stop` sizing |
| **Observability** | Plain-text rotating log (`logs/trading_1m.log`) | SQLite WAL trade/signal journal (`state/trades.db`), async webhook alerts, `state/health.json` |
| **Code Structure** | Monoliths: [options_executor.py](options_executor.py) (2,760 lines), [risk_manager.py](risk_manager.py) (1,701 lines), [main.py](main.py) (1,543 lines) | Focused `<= 700`-line modules behind backwards-compatible facades |

### Global Non-Negotiable Invariants
Every milestone **must** preserve these invariants:
1. All 77+ existing tests pass (`pytest trading_1m\tests -v`).
2. Strict `America/New_York` timezone normalization (`to_et`) across all timestamps.
3. Limit-only execution (never market orders or `close_position()`).
4. `15:30 ET` flatten strict preemption via `_flatten_abort_event` and `_bar_lock` ordering.
5. Write-ahead order intents and cross-process state file locking in [risk_manager.py](risk_manager.py).
6. `PAPER=true` / `ALLOW_LIVE_TRADING=true` double-lock in [config.py](config.py).

### Dependency Graph

```mermaid
flowchart LR
    P1["Phase 1: Backtester & Realistic Dry-Run"] --> P2["Phase 2: Sub-Minute Risk & Trailing Stops"]
    P2 --> P3["Phase 3: TOD-RVOL & Chop Filters"]
    P3 --> P4["Phase 4: Greeks, DTE Rollover & Risk Sizing"]
    P4 --> P6["Phase 6: Modularize Monoliths"]
    P1 --> P5["Phase 5: SQLite Journal, Alerts & Health"]
    P5 --> P6
```

*(Note: Phase 5 can be developed in parallel with Phases 3–4 once Phase 1 is complete.)*

---

## Phase 1 — Deterministic Replay Backtester & Realistic `--dry-run`
**Goal:** Measure every strategy, sizing, and execution change against historical data before touching live/paper parameters.

### Milestones
* **M1.1 — Historical Bar Fetcher & Local Cache:**
  * Fetch 1m `SPY` bars via `StockHistoricalDataClient` and cache locally under `state/backtest_cache/` (Parquet/JSONL) keyed by symbol + date so multi-run sweeps make zero redundant API calls.
* **M1.2 — Deterministic Replay Engine (`backtest.py`):**
  * CLI entrypoint: `python -m trading_1m.backtest --start YYYY-MM-DD --end YYYY-MM-DD [--csv path] [--use-option-bars]`.
  * Feeds bars directly into production `SessionIndicatorEngine`, `BaseStrategy`, and an in-memory `RiskManager(state_file=None)`.
  * Two option pricing backends:
    1. Historical option bars/quotes via `OptionHistoricalDataClient` when available.
    2. Fast Black-Scholes delta/gamma/theta + configurable half-spread (`slippage_offset` + `spread_pct`) proxy for multi-month sweeps.
* **M1.3 — Metrics & Tear-Sheet Output:**
  * Compute Net PnL, Sharpe, Sortino, Profit Factor, Max Drawdown, Win Rate, Avg Win/Loss, MFE/MAE per trade, exit-reason breakdown (`stop_loss`, `take_profit`, `band_target`, `time_stop`, `flatten`), and PnL by hour-of-day ET.
  * Emit both terminal summary and machine-readable JSON report.
* **M1.4 — Realistic `--dry-run` in [main.py](main.py#L903-L926) & [`_fetch_position_marks`](main.py#L754-L772):**
  * Replace hardcoded `est_price = 1.50` when credentials exist: call `executor.select_contract(...)` read-only, simulate fill at `compute_limit_price` / `quote.ask_price`, and mark open dry-run positions to live `OptionLatestQuoteRequest` bid/mid on each bar/tick (falling back to `$1.50` only when offline or unconfigured).

### Exit Gates (Goal Posts)
* **100% signal parity** between `backtest.py` and `TradingBot.handle_bar` on synthetic sessions.
* **Zero look-ahead bias** verified by unit test.
* **60-day proxy backtest** completes in `< 10s`.
* `--dry-run` logs live option symbol + bid/ask mid when credentials are present.
* `>= 8` new tests in `tests/test_backtest.py`.

### Verification
```powershell
.venv\Scripts\python.exe -m pytest trading_1m\tests\test_backtest.py -v
.venv\Scripts\python.exe -m trading_1m.backtest --start 2026-01-05 --end 2026-01-30
```

---

## Phase 2 — Sub-Minute Risk Monitoring, Trailing Stops & Breakeven Ratchet
**Goal:** Eliminate the 60-second blind spot on 0DTE options where a stop-loss can blow past `-15%` between 1m bars.

### Milestones
* **M2.1 — High-Water Mark Tracking in [models.py](models.py#L162-L227):**
  * Add `high_water_mark_price: float | None = None` and `trailing_stop_active: bool = False` to `ManagedPosition`.
  * Add `update_mark(price: float) -> None` to update `current_price` and ratchet `high_water_mark_price` (`max(hwm, price)` for long options).
* **M2.2 — Trailing & Polling Config in [config.py](config.py#L135-L147):**
  * Add to `StrategyConfig` (overridable via `.env`):
    * `breakeven_trigger_pct: float = 0.12`
    * `trailing_stop_activation_pct: float = 0.18`
    * `trailing_stop_distance_pct: float = 0.08`
  * Add `BotConfig.position_monitor_interval_seconds: float = 2.0` (active only when `open_positions` is non-empty).
* **M2.3 — Pure Position Risk Evaluator in [strategy.py](strategy.py#L78-L170):**
  * Extract `BaseStrategy.evaluate_position_risk(position: ManagedPosition, now_et: datetime) -> Signal | None` (implemented on `VwapReclaimRejectionStrategy`) checking option SL, TP, breakeven stop, trailing stop from `high_water_mark_price`, and `max_hold_minutes` — shared by `_evaluate_exit` and the sub-minute monitor.
* **M2.4 — Sub-Minute Polling Loop in [main.py](main.py#L1186-L1231):**
  * In `_position_monitor_loop` / `watchdog_tick` fast path:
    1. Fetch marks via `_fetch_position_marks` **outside `_bar_lock`** (preserving flatten priority).
    2. Acquire `_bar_lock`, re-check `should_flatten` / `_flatten_abort_event`.
    3. Call `pos.update_mark(mid_px)`, enforce `risk_manager.check_daily_loss_breached()`, and evaluate `strategy.evaluate_position_risk(pos, now_et)`.
    4. Trigger `_handle_exit(..., is_stop_out=...)` immediately on breach.

### Exit Gates (Goal Posts)
* Worst-case stop-loss reaction latency drops from `60s` to `<= 2.5s`.
* Zero interference with `15:30 ET` flatten (verified by flatten-abort preemption test).
* Quote polling stays `<= 30 req/min` (well below Alpaca's 200 req/min limit) via single batched `OptionLatestQuoteRequest`.
* `>= 8` new tests across [tests/test_strategy.py](tests/test_strategy.py) and [tests/test_config_and_main.py](tests/test_config_and_main.py).

---

## Phase 3 — Strategy Alpha & Regime Filters (Time-of-Day RVOL + Chop Protection)
**Goal:** Fix U-shaped intraday RVOL bias and stop getting chopped up on range-bound VWAP days.

### Milestones
* **M3.1 — Time-of-Day Volume Profile:**
  * Build `dict[time, float]` (20-day median volume per `HH:MM` ET bucket) once at session start, with graceful fallback to rolling RVOL when history is unavailable.
* **M3.2 — Extended Snapshot & Engine in [models.py](models.py#L71-L87) and [indicators.py](indicators.py#L17-L176):**
  * Extend `IndicatorSnapshot` with `tod_rvol`, `atr_1m` (14-bar Wilder ATR), `vwap_slope` (10-bar), `ema_5m_trend` (`+1` / `-1` / `0` from 5m EMA 9/21), and `vwap_cross_count_30m`.
* **M3.3 — Regime Gates & Config in [config.py](config.py#L118-L147) and [strategy.py](strategy.py#L172-L250):**
  * Add `rvol_mode: Literal["tod", "rolling"] = "tod"`, `max_vwap_crosses_30m: int = 4`, `require_htf_trend_alignment: bool = True`, `vwap_stop_atr_buffer: float = 0.5`, and `macro_blackout_windows_et` / calendar JSON for FOMC/CPI/NFP.
  * Replace `stop_loss_band_sigma = 0.0` hair-trigger invalidation with `vwap - max(stop_loss_band_sigma * vwap_std, vwap_stop_atr_buffer * atr_1m)`.
  * Log an explicit warning at startup if `PAPER=false` and `DATA_FEED=IEX`.
* **M3.4 — Walk-Forward A/B Validation:**
  * Run 60–90 trading days split into in-sample / out-of-sample windows in `backtest.py` comparing baseline vs. TOD-RVOL + chop + HTF filter.

### Exit Gates (Goal Posts)
* Out-of-sample Profit Factor improves by `>= +20%` **OR** Max Drawdown drops by `>= 25%` vs. baseline without collapsing trade count below 15 trades/month.
* Zero whipsaw entries during synthetic chop sessions (`>= 5` VWAP crosses in 30m).
* `DATA_FEED=SIP` warning logged when `PAPER=false` and `DATA_FEED=IEX`.
* `>= 10` new tests across [tests/test_indicators.py](tests/test_indicators.py) and [tests/test_strategy.py](tests/test_strategy.py).

---

## Phase 4 — Greeks-Aware Contract Selection, Auto-DTE Rollover & Risk-Based Sizing
**Goal:** Trade consistent option exposures across the entire trading day instead of raw ATM strikes with wildly varying delta/theta.

### Milestones
* **M4.1 — Greeks Fields in [models.py](models.py#L103-L160):**
  * Add optional `delta`, `gamma`, `theta`, and `implied_volatility` to `OptionQuote`.
* **M4.2 — Delta, Staleness & Sizing Config in [config.py](config.py#L149-L188):**
  * `OptionsExecutionConfig`: `target_delta: float | None = 0.50`, `min_delta: float = 0.35`, `max_delta: float = 0.65`, `max_quote_age_seconds: float = 10.0`, `roll_to_1dte_after_et: time | None = time(13, 30)`.
  * `RiskConfig`: `sizing_mode: Literal["notional", "risk_to_stop"] = "risk_to_stop"`, `risk_per_trade_usd: float = 100.0`.
* **M4.3 — Snapshot Selection & DTE Rollover in [options_executor.py](options_executor.py#L741-L892):**
  * Query `OptionSnapshotRequest` in `select_contract` (falling back to `OptionLatestQuoteRequest` if Greeks are absent in paper/sandbox).
  * Reject stale quotes (`(now_et - quote.timestamp).total_seconds() > max_quote_age_seconds`) in `_quote_passes_liquidity`.
  * Auto-switch `0DTE → 1DTE` after `roll_to_1dte_after_et`.
  * Rank passing candidates by `abs(abs(delta) - target_delta)`, then spread/OI.
* **M4.4 — Risk-to-Stop Sizing in [`compute_contract_qty`](risk_manager.py#L1124-L1129):**
  * Update `RiskManager.compute_contract_qty(option_limit_price, stop_loss_pct=...)` (keeping backwards-compatible default signature) to compute `floor(risk_per_trade_usd / (option_limit_price * stop_loss_pct * 100))`, clamped by `max_position_size_usd` and remaining daily loss headroom.

### Exit Gates (Goal Posts)
* Dollar risk per stopped-out trade stays within `±15%` of `risk_per_trade_usd` across `$0.50`, `$2.00`, and `$5.00` contracts.
* `100%` of stale quotes (`> max_quote_age_seconds`) rejected.
* `0DTE → 1DTE` rollover triggers deterministically at `13:30 ET`.
* `>= 10` new tests across [tests/test_options_executor.py](tests/test_options_executor.py) and [tests/test_risk_manager.py](tests/test_risk_manager.py).

---

## Phase 5 — Trade Journal (SQLite), Slippage Telemetry & Alerting
**Goal:** Full visibility into live/paper edge, execution slippage, and critical operational failures without grepping log files.

### Milestones
* **M5.1 — SQLite Trade & Signal Journal (`journal.py`):**
  * SQLite WAL database (`state/trades.db`) with explicit `signals` and `trades` schemas (`expected_mid`, `fill_price`, `slippage_usd`, `slippage_bps`, `mfe_pct`, `mae_pct`, `exit_reason`, `delta`, `iv`, `dte`, `rvol`, `vwap_dist_sigma`).
  * Safe writes: journal failures log an error and never raise into `handle_bar` or block flatten.
* **M5.2 — Async Webhook Alerting (`alerts.py`):**
  * Dispatcher (`ALERT_WEBHOOK_URL`, `ALERT_MIN_LEVEL`) with rate-limit throttling and bounded fire-and-forget queue.
  * Fires on: entry/exit fills, kill-switch activation, persistence degradation, unresolved order timeout, and `15:35 ET` daily summary.
* **M5.3 — Watchdog Health Heartbeat & Wiring in [main.py](main.py):**
  * Atomic write to `state/health.json` every watchdog tick (`pid`, `ts_et`, `last_bar_et`, `open_positions_count`, `daily_pnl_usd`, `kill_switch_active`, `history_degraded`, `persistence_degraded`).
  * Wire `TradeJournal` and `AlertManager` into `_handle_entry`, `_handle_exit`, and kill-switch paths.

### Exit Gates (Goal Posts)
* Journal write failures never raise into `handle_bar` or block flatten.
* Alert delivery timeout `<= 3s` and never blocks order lifecycle.
* `state/health.json` updates every `watchdog_interval_seconds`.
* `>= 8` new tests in `tests/test_journal_and_alerts.py`.

---

## Phase 6 — Modularize Monolith Files (Zero Behavior Change)
**Goal:** Keep maintenance fast and diffs small once Phases 1–5 are live.

### Milestones
* **M6.1 — Split [options_executor.py](options_executor.py) (2,760 lines):**
  * `execution/transport.py` (`_TimeoutSession`, `_call_with_retry`, in-flight mutation tracker)
  * `execution/selector.py` (daily contract cache, Greeks/liquidity filtering)
  * `execution/orders.py` (`compute_limit_price`, limit-order replace/cancel lifecycle, flatten)
  * Keep [options_executor.py](options_executor.py) as a thin re-export facade.
* **M6.2 — Split [risk_manager.py](risk_manager.py) (1,701 lines):**
  * `risk/state_store.py` (cross-process lock, atomic JSON persistence)
  * `risk/manager.py` (limits, sizing, cooldown, flatten enforcement)
  * Keep [risk_manager.py](risk_manager.py) as a thin re-export facade.
* **M6.3 — Extract Reconciliation from [main.py](main.py) (1,543 lines):**
  * Move broker reconciliation logic into `reconciler.py`.

### Exit Gates (Goal Posts)
* No single module exceeds `~700` lines.
* `100%` of existing public imports (`from trading_1m.options_executor import OptionsExecutor, compute_limit_price`, etc.) remain intact.
* Full `.venv\Scripts\python.exe -m pytest trading_1m\tests -v` passes with **zero** test modifications required.

---

## Master Milestone Scorecard

| Phase | Milestones | Target New Tests | Primary Exit Gate | Status |
|---|---|---|---|---|
| **Phase 1** | `M1.1`–`M1.4` | `>= 8` | 100% signal parity with `TradingBot.handle_bar`; 60d sweep `< 10s` | `[x] Done` (10 new tests; 87 total) |
| **Phase 2** | `M2.1`–`M2.4` | `>= 8` | Stop-loss latency `<= 2.5s`; zero `15:30 ET` flatten interference | `[x] Done` (8 new tests; 95 total) |
| **Phase 3** | `M3.1`–`M3.4` | `>= 10` | OOS Profit Factor `>= +20%` OR Max DD `<= -25%` vs. baseline | `[x] Done` (12 new tests; 107 total) |
| **Phase 4** | `M4.1`–`M4.4` | `>= 10` | Dollar risk `±15%` of `risk_per_trade_usd`; 100% stale-quote rejection | `[x] Done` (12 new tests; 119 total) |
| **Phase 5** | `M5.1`–`M5.3` | `>= 8` | Zero execution blocking on journal/alert failure; live `health.json` | `[x] Done` (8 new tests; 127 total) |
| **Phase 6** | `M6.1`–`M6.3` | `0` (parity) | All modules `<= ~700` lines; 100% existing tests pass unchanged | `[x] Done` (0 test edits; 127 total; max file 719 lines) |
