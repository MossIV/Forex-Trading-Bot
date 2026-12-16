# SPY 1-Minute VWAP / RVOL Options Trading Bot

Asynchronous Python trading bot built natively on the official `alpaca-py` SDK (`alpaca.data`, `alpaca.trading`). Streams 1-minute `SPY` bars, computes cumulative session-anchored VWAP (`09:30 America/New_York`), volume-weighted ±1σ / ±2σ bands, and rolling Relative Volume (`RVOL`), and trades liquid 0DTE/1DTE `SPY` options strictly via limit orders.

---

## Architecture

| Module | Responsibility |
|---|---|
| `models.py` | Frozen dataclasses, `ET_TZ` (`America/New_York`) normalization (`to_et`), `Signal`, `OptionQuote`, `ManagedPosition`, `ExecutionResult` |
| `config.py` | Pydantic v2 validated settings & `.env` loader (`APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, `PAPER`, `ALLOW_LIVE_TRADING`, `DATA_FEED`, risk/strategy/options params) |
| `indicators.py` | `SessionIndicatorEngine`: 09:30 ET reset, cumulative session VWAP, Weighted Welford ±1σ/±2σ bands, rolling RVOL, bar deduplication |
| `data_stream.py` | `MarketDataStream`: async `StockDataStream` consumer, rolling session bar window, exponential-backoff reconnect, fatal disconnect kill-switch |
| `strategy.py` | `BaseStrategy` interface + `VwapReclaimRejectionStrategy` (`BUY_CALL`, `BUY_PUT`, `EXIT`, `HOLD`) |
| `options_executor.py` | `OptionsExecutor`: daily contract cache (`get_option_contracts`), DTE/ATM/ITM_1/OI/spread filtering, live quotes (`OptionLatestQuoteRequest`), mid±offset limit orders with timeout/replace, limit-only flatten, HTTP 429 retry backoff |
| `risk_manager.py` | `RiskManager`: daily loss limit, USD position sizing, max concurrent positions, stop-out cooldown, API error kill switch, mandatory `15:30 ET` flatten |
| `main.py` | `TradingBot`: async stream + watchdog orchestrator, rotating file + console logging, `SIGINT`/`SIGTERM` graceful shutdown |

---

## Key Behavioral Guarantees

- **Strict `America/New_York` Timezone:** All timestamps are normalized to `America/New_York`; naive datetimes raise `ValueError`. Pre-market (`< 09:30 ET`) and after-hours (`>= 16:00 ET`) bars are ignored unless `INCLUDE_EXTENDED_HOURS=true`.
- **True Session VWAP & Bands:** Accumulates $\frac{\sum (\text{bar.vwap} \times \text{bar.volume})}{\sum \text{bar.volume}}$ (falling back to `(H+L+C)/3` when exchange `bar.vwap` is missing) and Weighted Welford ±1σ / ±2σ standard deviation bands from `09:30 ET`, resetting cleanly on each new trading day.
- **Immediate Bar Processing & Deduplication:** Processes the initial bar for each minute immediately and ignores duplicate/recalculated updates for the same minute timestamp.
- **Limit Orders Only:** Never uses market orders or `close_position()`. Entry, exit, and `15:30 ET` flatten orders all submit `LimitOrderRequest` anchored to quote mid-price ± configurable slippage offset, with timeout/replace escalation.
- **Mandatory 15:30 ET Flatten:** Both the bar handler and an independent async watchdog loop enforce `cancel_orders()` + limit-order position liquidation at `15:30 America/New_York`.
- **Live Trading Double-Lock:** `PAPER=true` by default. Setting `PAPER=false` is rejected at startup unless `ALLOW_LIVE_TRADING=true` is also explicitly configured.

---

## Setup

### 1. Install Dependencies (Python 3.11+)

Run these commands from the **repository root** (`Forex-Trading-Bot/`):

```powershell
# Using uv into the existing .venv:
uv pip install --python .venv\Scripts\python.exe -r trading_1m\requirements.txt

# Or with standard pip inside a fresh venv:
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r trading_1m\requirements.txt
```

Or if you are already inside `trading_1m/`:

```powershell
uv pip install --python ..\.venv\Scripts\python.exe -r requirements.txt
```

### 2. Configure Environment

```powershell
copy trading_1m\.env.example trading_1m\.env
```

Set your Alpaca paper API credentials in `trading_1m/.env`:
- `APCA_API_KEY_ID`
- `APCA_API_SECRET_KEY`
- Keep `PAPER=true` and `DATA_FEED=IEX` (or `SIP` if your Alpaca plan includes real-time SIP).
- `EXCLUSIVE_TARGET_CONTROL=true` (recommended) assumes dedicated control of `SYMBOL` options on the Alpaca account (adopting/flattening all matching option positions and orders). Setting `EXCLUSIVE_TARGET_CONTROL=false` on shared accounts scopes cancellations by `CLIENT_ORDER_ID_PREFIX`, skips entries into contracts already held externally, caps reconciliation/flatten closes to attributable bot-owned quantities, and refuses automated closes when bot-owned quantity cannot be attributed. Because Alpaca maintains a single net position per option symbol, a dedicated account (or non-overlapping contract series) is still recommended.
- Persisted risk state (`RISK_STATE_FILE`) is stored in cross-process lock-protected (`<RISK_STATE_FILE>.lock`), per-context records keyed by an account/mode/symbol context fingerprint (`paper`/`live`, `SYMBOL`, and a non-secret SHA-256 prefix of `APCA_API_KEY_ID`), so toggling `PAPER` or switching credentials preserves sibling records without reusing another account's PnL or flatten state (distinct `RISK_STATE_FILE` paths are still recommended for independent concurrent deployments).

### 3. Run the Bot

```powershell
# Dry-run mode (streams live bars, computes VWAP/RVOL & signals, logs simulated trades without submitting orders):
.venv\Scripts\python.exe -m trading_1m.main --dry-run

# Paper trading execution:
.venv\Scripts\python.exe -m trading_1m.main
```

Or directly from inside `trading_1m/`:

```powershell
cd trading_1m
..\.venv\Scripts\python.exe main.py --dry-run
```

---

## Paper Daemon & Systemd Deployment (Separate Paper Account)

`trading_1m` includes a dedicated daemon launcher ([`start_paper_daemon.sh`](start_paper_daemon.sh)) and `systemd` unit ([`deploy/trading-1m.service`](deploy/trading-1m.service)) that read `trading_1m/.env` by default so its paper account, state, and logs stay completely isolated from the root bot.

```bash
# 1. Configure dedicated paper credentials in trading_1m/.env
cp trading_1m/.env.example trading_1m/.env

# 2. Preflight check (verifies Python >= 3.11, alpaca-py, PAPER=true, and Alpaca paper account/clock)
./trading_1m/start_paper_daemon.sh --check

# 3. Optional dry-run (streams live bars, logs signals, submits zero orders)
./trading_1m/start_paper_daemon.sh --dry-run

# 4. Start / monitor / stop 24/7 background paper daemon
./trading_1m/start_paper_daemon.sh --start
./trading_1m/start_paper_daemon.sh --status
./trading_1m/start_paper_daemon.sh --logs
./trading_1m/start_paper_daemon.sh --stop
```

To run under `systemd` on Linux:

```bash
sudo cp trading_1m/deploy/trading-1m.service /etc/systemd/system/trading-1m.service
sudo systemctl daemon-reload
sudo systemctl enable --now trading-1m
sudo systemctl status trading-1m
```

---

## Running the Test Suite

From the repository root:

```powershell
.venv\Scripts\python.exe -m pytest trading_1m\tests -v
```

Or from inside `trading_1m/`:

```powershell
cd trading_1m
..\.venv\Scripts\python.exe -m pytest -v
```
