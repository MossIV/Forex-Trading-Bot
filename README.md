# Systematic Trading Research & Execution Harness

A test-driven quantitative research and automated paper-trading system in Python 3.11+, originally built to evaluate retail FX strategies and empirically pivoted to a **5-Macro Risk-Parity Trend** ETF portfolio on Alpaca 1x Cash.

## Why This Project Exists

Most retail trading bots fail because backtests ignore real broker costs, minimum lot constraints, look-ahead bias, and multiple-testing inflation. This repository enforces strict offline verification before any strategy is allowed to run live:

- **Zero-lookahead replay** using strictly completed prior daily closes.
- **Real broker cost modeling** (measured spreads, commissions, and overnight swap financing).
- **Five simultaneous acceptance gates** (`validation/scoring.py`): recent 5-year majority-positive months, daily mark-to-market (MTM) drawdown inside the 10% soft halt, full-history crash survival, live two-pass Deflated Sharpe Ratio (`DSR >= 0.95`), and a drawdown-matched economic hurdle (`>= 5.07%/yr` at 10% DD).

### Empirical Pivot: FX CFDs to 1x Cash ETFs

Testing eight strategy families across BlackBull Markets cTrader CFDs showed that 0.01-lot minimums and retail overnight swap financing (`-6.45%/yr` on indices) consumed 57-78% of multi-week gross profit on a 3,400 NZD account. Moving the validated macro trend strategy to **Alpaca 1x Cash ETFs** (`SPY`, `TLT`, `GLD`, `DBC`, `UUP`, plus `BIL`/`SHY` T-bills) eliminated overnight swaps, enabled `$1` fractional sizing, and produced the project's first 5-gate pass across an 18.9-year (`2008-2026`) stress test (positive in 2008 GFC, 2020 COVID, and 2022 bear market).

> **Note:** Paper trading results are measured in USD on Alpaca (`paper-api.alpaca.markets`). An NZD-funded account carries unhedged `USD/NZD` FX translation variance.

---

## Architecture

The live paper-trading runtime uses **100% Python 3.11+ standard library** on Linux/macOS (zero compiled wheels, ready for ARM64 VPS and SELinux Enforcing), with optional research dependencies (`pandas`, `yfinance`) isolated under `[project.optional-dependencies]`.

```text
+--------------------------+      +-------------------------------+
|  scripts/                | ---> |  execution/                   |
|  alpaca_macro_runner.py  |      |  rebalancer.py, daemon.py,    |
|  (thin CLI entrypoint)   |      |  reporting.py                 |
+--------------------------+      +-------------------------------+
                                    |             |             |
                                    v             v             v
                    +------------------+  +--------------+  +------------------+
                    | strategies/      |  | risk/        |  | broker/          |
                    | macro_risk_      |  | killswitch.py|  | alpaca_client.py |
                    | parity.py        |  | alpaca_      |  | (paper-locked    |
                    | (pure, zero-I/O) |  | state.py     |  |  REST v2 client) |
                    +------------------+  +--------------+  +------------------+
                             |                    |                  |
                             +--------------------+------------------+
                                                  v
                                    +---------------------------+
                                    | core/                     |
                                    | contracts.py, env.py,     |
                                    | alerts.py, bar_grid.py    |
                                    +---------------------------+
```

### Key Safety Invariants

- **Hard paper-only lock (`broker/alpaca_client.py`):** Refuses `api.alpaca.markets` unless both `allow_live=True` and `ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND` are explicitly set.
- **Idempotent order submission:** Every order carries a deterministic `client_order_id` (`mrp-<preset>-<YYYYMMDD>-<sym>-<side>-vN`), and transport retries only occur for safe reads or POST requests with an idempotency key.
- **Sell-before-buy cash refresh:** Rebalances execute and settle sells first, refresh live cash, and proportionally scale buys to prevent overdrafts on a 1x cash account.
- **Persistent SQLite WAL ledger (`risk/alpaca_state.py`):** Tracks high-water marks, KillSwitch soft/hard halt hysteresis (10% soft / 15% hard), virtual sleeve cash and dividends, and realized fill slippage across restarts.
- **Secret hygiene (`core/env.py`, `core/alerts.py`):** Credentials and webhook tokens are never echoed or logged.

---

## Repository Layout

```text
core/                   Broker-neutral contracts, protocols, env loader, webhook alerts, bar grid
broker/                 Alpaca REST v2 Trading+Data client (paper-locked) and cTrader Open API adapter
strategies/             Pure 5-Macro Risk-Parity Trend engine + FX/CFD research strategy families
execution/              Alpaca rebalance engine, 24/7 daemon scheduler, and blotter/heartbeat formatting
risk/                   Graduated hysteretic KillSwitch, SQLite state store, sizing, and risk gate
backtest/               Single-symbol and time-interleaved portfolio replay engine with cost accounting
costs/                  Broker-measured spreads, commissions, swaps, and FX conversion
validation/             5-gate acceptance harness, live two-pass DSR, PBO, and Monte Carlo diagnostics
scripts/                Thin CLI runner (`alpaca_macro_runner.py`), data fetchers, and `scripts/research/`
deploy/                 Hardened Linux `systemd` service unit and VPS deployment guide
docs/                   Documentation index and internal research logs (`docs/internal/`)
tests/                  Unit and end-to-end mocked regression test suite
start_paper_daemon.sh   One-click 24/7 unattended paper daemon launcher for Linux/macOS/Git Bash
```

---

## Quick Start

### 1. Local Setup (Python 3.11+)

```powershell
python -m venv .venv
.venv\Scripts\pip.exe install -e ".[dev]"
copy .env.example .env
# Populate ALPACA_API_KEY and ALPACA_SECRET_KEY in .env. Never commit .env.
```

For offline research scripts that require `pandas` and `yfinance`:

```powershell
.venv\Scripts\pip.exe install -e ".[dev,research]"
```

### 2. Run Tests, Linter, and Typechecker

```powershell
.venv\Scripts\python.exe -m pytest
.venv\Scripts\ruff.exe check core broker risk strategies execution scripts/alpaca_macro_runner.py tests
.venv\Scripts\mypy.exe
```

### 3. Run the Alpaca Paper Trading Runner

```powershell
# Preview target weights and planned orders (read-only, zero orders):
.venv\Scripts\python.exe scripts\alpaca_macro_runner.py --dry-run --preset m3 --capital-cap-usd 1860

# Execute a weekly paper rebalance during US market hours:
.venv\Scripts\python.exe scripts\alpaca_macro_runner.py --execute --preset m3 --capital-cap-usd 1860

# Inspect portfolio, persisted KillSwitch drawdown, and realized fill slippage:
.venv\Scripts\python.exe scripts\alpaca_macro_runner.py --status

# Run 24/7 unattended (daily 16:05 NY MTM snapshot + weekly Monday 09:35 NY rebalance):
.venv\Scripts\python.exe scripts\alpaca_macro_runner.py --daemon --daemon-execute --preset m3 --capital-cap-usd 1860
```

For Linux VPS `systemd` deployment or the one-click launcher (`./start_paper_daemon.sh`), see [`deploy/README.md`](deploy/README.md).

---

## Documentation

- [`deploy/README.md`](deploy/README.md): Linux VPS and `systemd` deployment guide.
- [`docs/README.md`](docs/README.md): Index of internal research decision logs, specifications, and raw study outputs in `docs/internal/`.
