# Quantitative Trading Research & Execution Harness

A disciplined, test-driven systematic trading research and execution repository built for a **3,400 NZD** retail account (Python 3.11+, **1,062 unit tests**, **78 recorded decisions** in [`docs/DECISIONS.md`](docs/DECISIONS.md)).

Every strategy claim is verified offline against real broker cost records, strict zero-lookahead replay, time-interleaved risk gating, true daily mark-to-market (MTM) drawdown tracking, live two-pass Deflated Sharpe Ratio (`DSR >= 0.95`), and crash-regime stress tests.

---

## Current Status & Headline Findings (D-001…D-075)

Across **75 decisions**, eight strategy families, four timeframes (`M5`, `M15`, `H4`, `D1`), and two venues (**BlackBull Markets cTrader CFDs** vs **Alpaca 1× Cash ETFs/Equities**):

| Research Track | Decisions | Venue & Timeframe | Verdict | Key Empirical Finding |
|---|---|---|---|---|
| **FX Trend, Carry & Cross-Sectional Momentum** | D-058…D-069 | BlackBull FX (`H4`/`D1`) | **0 pass** | 0.01-lot floor blocks D1 stops at 3,400 NZD; H4 strategies breach the 10% halt or fail live-deflated DSR. |
| **Cross-Asset Macro CFDs + DD-Matched Hurdle** | D-070 | BlackBull (`SPX500`, `WTI`, `XAUUSD`, `NAS100`, 9 FX) | **0/8 pass** | `SPX500`/`WTI` fit 3,400 NZD on H4 (`XAUUSD` needs 25.5k, `NAS100` 14.6k), but retail overnight financing (`−6.45%/yr` indices, `−6.31 pips/night` Gold) consumes 57–78% of multi-week trend gross profit. |
| **5-Minute "Stocks in Play" ORB (US Equity CFDs)** | D-071…D-073 | BlackBull US Equities (`M5`, 83 & 178 stocks; 5.9y Alpaca `2021–2026` OOS) | **0/8 pass (Closed)** | Genuine gross edge in **6/6 years** (`+0.075R` to `+0.10R`), but retail CFD spread + `$0.02/sh` RT commission + opening-bell slippage (`0.09–0.14R`) consumes 100% of it over 2021–2026. |
| **2–5 Day Equity Mean-Reversion (`RSI(2)`)** | D-074 | Head-to-head: Alpaca Cash vs BlackBull CFDs (`D1`, 83 equities, `2021–2026`) | **0/4 pass (Closed)** | Weak net CAGR on both venues (`<= 1.57%/yr`, `DSR <= 0.19`); BlackBull added `403` 1-share refusals and `−157.6 NZD` overnight swap. |
| **5-Macro Risk-Parity Trend (`SPY/TLT/GLD/DBC/UUP` + `SHY`/`BIL`)** | **D-074…D-075** | **Alpaca 1× Cash (`D1`/Weekly, `$0` comm, `$0` swap, fractional shares, 24/7 Linux REST API)** | **PASS (First 5-Gate Pass)** | **18.9-year (`2008–2026`) crash-test:** `M1` (`Weekly, SHY, 7%v`) delivered **`+5.76%/yr` over 18.9y (`7.55%` daily MTM DD, `SR +0.96`, `16/19` positive years, `0` halts)**, **`+8.57%/yr` recent 5y (`4.78%` MTM DD, `SR +1.37`, `DSR 0.963` even under D-074 cross-family variance)**, **positive in 2008 GFC (`+6.8%`), 2020 COVID (`+0.8%`), and 2022 bear market (`+6.5%`)**, and passed even under **5× spread stress (`20 bps RT`)**. `M3` (`Weekly, BIL, 2% deadband`) hit **`+8.79%/yr` recent 5y (`SR +1.45`, `DSR 0.985`, `+9.4%` in 2022)**. |

### Why Alpaca 1× Cash ETFs Unlocked What BlackBull CFDs Could Not

1. **Zero overnight swap** and **`$0` commission** remove the two retail CFD drags that killed every multi-week (`−6.45%/yr` swap) and intraday (`0.09–0.31R` spread+comm) strategy.
2. **Fractional shares (`$1` minimum)** let a `3,400 NZD` account allocate exact risk-parity weights across five orthogonal macro asset classes (`SPY`, `TLT`, `GLD`, `DBC`, `UUP`) plus T-bills (`SHY`/`BIL`) with zero minimum-lot refusals.
3. **24/7 native Linux REST API** — runs unattended on a lightweight Linux VPS without IBKR Gateway's weekly manual 2FA/GUI requirement.

> **Disclosures before any live capital:** D-075 returns are measured in USD on Alpaca (an NZD-funded account carries unhedged `USD/NZD` FX translation variance). Verify Alpaca international account eligibility, NZ FIF/tax rules, and run live **Alpaca Paper Trading** before risking real funds.

---

## Repository Layout

```text
start_paper_daemon.sh   One-click 24/7 unattended Alpaca paper daemon launcher (--fg, --status, --logs, --stop, --dry-run)
core/                   Data contracts (Candle, Signal, OrderIntent, Timeframe incl. M5), bar grid, NY sessions, env loader (`env.py`)
broker/                 Alpaca REST v2 Trading+Data client (paper-locked by default) & cTrader Open API JSON-over-TLS client
costs/                  Broker-measured spreads, commissions, PIPS & PERCENTAGE (360-day) swaps, FX conversion
data/                   SQLite OHLCV bar cache (`data/cache/`, gitignored) and broker symbol-record cache
strategies/             D-075 5-Macro Risk-Parity Trend (`macro_risk_parity.py`) + FX/CFD trend, Donchian, Carry, MA, XSMOM
backtest/               Replay engine (single-symbol & time-interleaved portfolio), pessimistic fills, cost accounting
risk/                   Sizing, D-010 KillSwitch (10%/15%), correlated heat, RiskGate, persistent `alpaca_state.py` ledger
validation/             5-gate acceptance harness (`scoring.py`), live two-pass DSR, PBO, Monte Carlo, `diagnostics.py`
scripts/                Active operational runner (`alpaca_macro_runner.py`), data fetchers, & shared helpers
  ├── research/         Standalone historical study & validation scripts (D-058..D-075)
  └── legacy_probes/    Archived cTrader FIX / Open API bring-up probes
deploy/                 24/7 Linux `systemd` service unit (`alpaca-macro-rp.service`) and VPS deployment guide
docs/                   `DECISIONS.md` (authoritative D-001..D-076 log) and raw study outputs in `docs/analysis/`
tests/                  1,062 unit tests covering contracts, Alpaca/cTrader clients, risk parity math, risk gates, and runner
```

---

## Acceptance Gates (`validation/scoring.py`)

No strategy is promoted unless it passes **every** gate simultaneously:

1. **Majority-positive periods** on the deciding recent 5-year window (`> 50%` positive months).
2. **Drawdown inside the D-010 10% soft halt** (verified on both `scoring.py` and true daily MTM equity).
3. **D-062 Worst-case crash survival** across the entire history at the size actually tested (no "scale to 0.2×" excuses).
4. **Live two-pass Deflated Sharpe Ratio (`DSR >= 0.95`)** with real `n_trials` and non-zero `variance_of_sharpe` (D-067).
5. **D-070 DD-matched Economics Hurdle (`>= 5.07%/yr` at 10% DD)** — calibrated to a 3.50% NZ risk-free rate plus a DD-matched share of the passive equity risk premium.

---

## Quick Start

### 1. Environment Setup (Python 3.11+)

```powershell
python -m venv .venv
.venv\Scripts\pip.exe install -e ".[dev]"
copy .env.example .env
# Populate OPENAPI_* (BlackBull cTrader) and/or ALPACA_API_KEY / ALPACA_SECRET_KEY in .env.
# NEVER commit .env or print credentials to logs.
```

### 2. Run the Full Test Suite

```powershell
.venv\Scripts\python.exe -m pytest
```

> Never pipe `pytest` through `tail` — piping hides non-zero exit codes.

### 3. One-Click 24/7 Alpaca Paper Daemon (`D-075` / `D-076`)

Runs with **zero third-party pip packages** (100% Python 3.11+ stdlib) — works out-of-the-box on **Oracle Linux 10.2 `aarch64`** (system Python 3.12, SELinux Enforcing), Ubuntu/Debian, macOS, and Windows Git Bash:

```bash
# Preflight check (OS/arch, Python >= 3.11, sqlite3, SSL, NY tzdata, .env, Alpaca Paper API):
./start_paper_daemon.sh --check

# One-click start in 24/7 unattended paper mode (M3, $1,860 cap, 15m verbose heartbeat, rotating 25 MB log cap):
./start_paper_daemon.sh

# Monitor live heartbeats / check portfolio & KillSwitch / stop cleanly:
./start_paper_daemon.sh --logs
./start_paper_daemon.sh --status
./start_paper_daemon.sh --dry-run
./start_paper_daemon.sh --stop
```

> **Zero-overhead heartbeat:** the daemon wakes once every 60s and emits one verbose heartbeat every 15 minutes (`~4 lines/hr`, 2 lightweight GETs / 15m vs Alpaca's 200 req/min limit, `< 1 ms` CPU, hard-capped at `25 MB` rotating log disk via `logs/alpaca_macro_rp.log`). Override defaults with `PRESET=m1`, `CAPITAL_CAP_USD=none`, `HEARTBEAT_MINUTES=0`, or `VERBOSE=0`.

Direct Python CLI (Windows PowerShell or Linux):

```powershell
# Preview Monday target weights and planned orders (read-only, ZERO orders):
.venv\Scripts\python.exe scripts\alpaca_macro_runner.py --dry-run --preset m3 --capital-cap-usd 1860

# Execute a weekly paper rebalance during US market hours (paper-api.alpaca.markets):
.venv\Scripts\python.exe scripts\alpaca_macro_runner.py --execute --preset m3 --capital-cap-usd 1860

# Check live paper portfolio, persisted D-010 KillSwitch drawdown, and realized fill slippage:
.venv\Scripts\python.exe scripts\alpaca_macro_runner.py --status

# Run 24/7 unattended (daily 16:05 NY MTM snapshot + weekly Monday 09:35 NY rebalance + 15m verbose heartbeat):
.venv\Scripts\python.exe scripts\alpaca_macro_runner.py --daemon --daemon-execute --preset m3 --capital-cap-usd 1860 --heartbeat-minutes 15 --verbose
```

For unattended Linux VPS deployment (`systemd`), see [`deploy/README.md`](deploy/README.md) and [`deploy/alpaca-macro-rp.service`](deploy/alpaca-macro-rp.service).

### 4. Reproduce Key Studies Offline

```powershell
# D-075: 18.9-year (2008-2026) crash-test of 5-Macro Risk-Parity Trend (first 5-gate PASS)
.venv\Scripts\python.exe scripts\research\macro_rp_18y_crash_study.py

# D-074: Head-to-head Alpaca Cash vs BlackBull CFDs swing/ETF study (requires Alpaca D1 cache)
.venv\Scripts\python.exe scripts\fetch_alpaca_d1_total_return.py
.venv\Scripts\python.exe scripts\swing_head_to_head_study.py

# D-070: Cross-asset BlackBull CFD study (SPX500, WTI, XAUUSD, NAS100 + FX)
.venv\Scripts\python.exe scripts\research\cross_asset_study.py

# D-071 / D-073: 5-minute Stocks-in-Play ORB study (BlackBull or 5.9y Alpaca M5 cache)
.venv\Scripts\python.exe scripts\research\us_equities_orb_study.py --universe core --risk-fraction 0.0035
```

---

## Documentation

- [`docs/DECISIONS.md`](docs/DECISIONS.md) — Complete chronological decision log (**D-001…D-076**).
- [`handoff.md`](handoff.md) — Concise engineering brief, locked invariants, and known traps.
- [`docs/analysis/`](docs/analysis/) — Unedited raw stdout logs backing every recorded decision.
