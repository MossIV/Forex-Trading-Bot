# SPECIFICATIONS — Forex Trading Bot

**Status:** v0.2 — **Phase 0 complete.** Decisions D-001…D-014 incorporated.
**Repo:** `D:\github\Forex-Trading-Bot` (fresh build, see `DECISIONS.md` D-001)
**Date:** 2026-10-04
**Owner:** Solo retail operator (New Zealand)
**Evidence base:** `docs/research/01` … `06` (22,300 words, ~240 citations)

> **Construction parameters (locked):** **BlackBull Markets** (FMA FSP403326) via cTrader Open
> API · paper at **NZD 1,700**, live at **NZD 3,400** · **6 pairs** (EURUSD, GBPUSD, USDJPY,
> AUDUSD, USDCAD, EURJPY) on **H4 + D1** · 0.5% risk per trade · strict validation gates ·
> Oracle Always Free, $0/month · bare-metal `systemd`.

> This document is the source of truth for **what the bot must do and why**, not how the
> code is organised. It is deliberately a *requirements* spec: every requirement traces to
> either the research library or a stated user decision. Where the research disagrees with
> our own prior beliefs (notably the old `Trading_Bot` spec's defaults), the research wins
> and the change is called out.

---

## 0. How to read this document

| Marker | Meaning |
|---|---|
| **R-x.y** | A requirement. Testable, numbered, referenced by the dev-state tracker. |
| **G-x** | An acceptance gate. A phase is not "done" until its gate passes. |
| **OD-x** | An Open Decision. Needs the user, not the agent. Listed with a recommendation. |
| **[D]** | Derived from research. |
| **[U]** | User preference / standing decision. |
| **[E]** | Estimate. Labelled because the honest answer is a range, not a number. |

---

## 1. Purpose and scope

### 1.1 What we are building

An automated forex trading system that runs unattended on a Linux VPS, trades a small set
of liquid major pairs on H4/D1 timeframes, and is designed around one goal: **positive
expectancy net of real trading costs, sustained over a multi-year horizon, without
blowing up.**

### 1.2 What "profit-making" honestly means here

The research is unambiguous and uncomfortable, so it goes at the top rather than buried
in an appendix:

- **The retail base rate is brutal.** Average loss rates of 71% across 49 EU/FCA brokers,
  74–89% in regulator studies, and the largest long-horizon academic study (Hayley &
  Marsh, 95,617 traders) found only **9.8–16.1%** of retail FX traders had positive
  cumulative outcomes. [D, research 01]
- **Realistic net-of-cost expectations are modest.** Net Sharpe ≈ **0.3–0.5** and
  low-to-mid single digit to ~10% annualised. The SG CTA Index (professional trend
  followers, who do this with institutional infrastructure) has run Sharpe ≈ 0.56 since
  2000 with sub-5% recent rolling returns. [D, research 01]
- **This is not a bug in our approach.** A retail bot that nets Sharpe 0.4 with a
  controlled drawdown is, statistically, in the top decile of retail outcomes. Anything
  promising materially more is either a backtest artefact or a marketing claim.

**Therefore the spec optimises for not-losing-first and proving-edge-second.** The
primary failure mode we are engineering against is not "the strategy underperforms"; it is
"we deploy a curve-fit strategy and lose for two years without knowing why."

### 1.3 Explicit non-goals (v1)

- **Not** high-frequency or sub-M15. Research 01/02: sub-M15 expectancy is negative once
  spread and commission are honest, and M15's round-trip cost consumes ~16% of an average
  M15 ATR and ~11% of 1R. M15 is the cost *floor*, not a target.
- **Not** martingale, grid, or any uncapped-loss scheme. Triangular/quadratic loss growth
  approaches near-certain ruin. [D, research 01]
- **Not** multi-broker live trading in v1 — one broker, one account, but behind an
  interface that makes a second broker a config change, not a rewrite.
- **Not** managing other people's money. That crosses from "person trading their own
  account" (no licence required) into Derivatives Issuer / FAP territory. [D, research 05]
- **Not** ML/deep-learning strategies in v1. The interface must *support* them; shipping
  one before the validation harness exists is how overfitting enters the codebase.

---

## 2. The profitability thesis

We are not going to out-research institutional quant funds. We are going to harvest
**known, documented, cost-robust premia** with disciplined risk control and honest
validation. The thesis has five legs, in priority order.

### 2.1 Leg 1 — Time-series momentum / trend following is the primary edge

This is the best-evidenced and most cost-robust FX edge available to a retail bot.

| Evidence | Finding |
|---|---|
| Moskowitz, Ooi & Pedersen (2012) | Diversified TSMOM Sharpe > 1 |
| Hurst, Ooi & Pedersen (2017) | Extends to 1880; ~0.4 gross per-market Sharpe; profitable in **every decade** and in **8 of 10** major crises |
| CEPR DP19037 | Transaction costs are "first-order"; post-cost returns rise with **longer** look-backs (~6 months) |

**Why it survives at retail scale:** trend signals are slow, so turnover is low, so cost
is a small fraction of the move. This is the opposite of scalping.

**R-1.1** The v1 strategy set MUST include at least one time-series-momentum / trend
strategy as the primary edge. [D]

**R-1.2** Signal look-back MUST be tested at 1/3/6/12-month equivalents and selected by
walk-forward, not assumed from monthly-signal literature. [D]

### 2.2 Leg 2 — Diversification across weakly-correlated sleeves beats optimising one

| Evidence | Finding |
|---|---|
| Asness, Moskowitz & Pedersen (2013) | Value and momentum are **negatively correlated (~−0.53)**; the 50/50 combo lifts Sharpe from 0.73/0.67 to **1.42** across asset classes |
| Menkhoff et al. (2012) | Cross-sectional currency momentum: ~10% p.a. gross, drops to **~4% at full quoted spreads** |

**R-2.1** The system MUST support running multiple strategies concurrently, with per-strategy
P&L attribution. [D]

**R-2.2** The traded universe MUST be chosen so positions do not all load on a single USD
factor. Correlation of candidate symbols MUST be measured empirically on the broker's own
feed before the universe is frozen. [D] — this is a Phase 1 deliverable, not an assumption.

### 2.3 Leg 3 — Volatility targeting as a drawdown-control overlay

| Evidence | Finding |
|---|---|
| Moreira & Muir (2017) | Volatility-managed portfolios improve Sharpe, including currency carry |
| Harvey et al. | Benefit is **weaker for FX specifically** |

**Honest reading:** the Sharpe benefit is contested, but the *drawdown* benefit is not.
We adopt it for risk control, not return enhancement.

**R-3.1** Position sizing MUST target a volatility (ATR-based) risk unit rather than a fixed
lot or fixed pip stop. [D]

**R-3.2** Any aggressive regime on/off filter MUST be justified by walk-forward evidence;
regime timing filters are weakly evidenced and overfit-prone. Simple vol-scaling only. [D]

### 2.4 Leg 4 — Costs modelled honestly, because costs are where retail edge dies

Research 02 quantifies the cost stack precisely, and it changes design decisions.

| Metric | H4/D1 | M15 |
|---|---|---|
| Round-trip cost on a major (~0.9 pip) | ~1.2% of daily ATR | ~16% of M15 ATR |
| As fraction of 1R (1.5×ATR stop) | ~0.8% of 1R | ~11% of 1R |
| Break-even win rate, 1:1 R:R | 52.5% (vs 50% theoretical) | 55.5% |
| Break-even win rate, 2:1 R:R | 35.0% (vs 33.3%) | — |

**R-4.1** The backtester MUST model, per pair and per session: realistic spread, explicit
commission (charged **per side, twice**), and swap as a **per-night cashflow including the
triple-swap Wednesday**. [D]

**R-4.2** Swap MUST be modelled as cash, not ignored. A cited carry-negative EURUSD long
held 5 nights including a triple-swap Wednesday cost ~7.5 pips — roughly **8× that
trade's spread+commission**. Backtests omitting carry systematically overstate multi-day
trend returns. [D]

**R-4.3** Strategy selection MUST include a turnover budget. Research 01: fast strategies
are too costly even for small portfolios. [D]

**R-4.4** The live system MUST implement a spread filter: reject orders when spread exceeds
~2× the trailing 60-minute median, and MUST NOT send market orders during 21:50–22:10 GMT
(rollover) or the first 30 minutes of the weekly open. [D]

### 2.5 Leg 5 — Rigorous validation, because our own prior evidence shows we overfit

The old project's backtest notes show the classic signature: **~22% return at Sharpe 0.70
versus ~1.58 Sharpe at near-zero return**, with parameter search trading one for the other.
Research 04 explains why this is expected and how to defend against it:

> Bailey & Lopez de Prado show that as few as **7 independent configurations** over a
> 2-year history can manufacture an in-sample Sharpe of 1.0 when true out-of-sample Sharpe
> is **zero** — and under serial-correlation memory effects, overfitting yields **negative**
> OOS returns, not merely zero.

**R-5.1** Validation is first-class infrastructure, not a script. See §6.4 and §7. [D]

---

## 3. Honest performance expectations

Targets are stated as ranges and are **net of modelled costs**. These are the numbers the
acceptance gates are calibrated against.

| Metric | Conservative | Target | "Great if achieved" |
|---|---|---|---|
| Net Sharpe (OOS) | 0.3 | **0.4–0.5** | > 0.7 |
| Annualised return (net) | 3% | **5–8%** | 10% |
| Max drawdown | < 20% | **< 15%** | < 10% |
| Win rate (trend-following) | 35% | 40–50% | — |
| Expectancy | > 0 | > 0.1R | > 0.2R |
| Live/backtest Sharpe decay | −50% | −30% | −15% |

**R-6.1** Annualised return MUST never be reported without the accompanying drawdown and
trade count. A return figure alone is treated as a misleading metric. [D]

**R-6.2** The system MUST report R-multiples and expectancy, not just currency P&L. Note
the payoff-structure asymmetry: **trend following wins infrequently but has a high payoff
skew and long flat periods**; mean reversion wins frequently but carries a fat left tail.
A user who cannot tolerate a 22% drawdown on a strategy that had 40% of them will disable
the bot at the worst possible moment. Set expectations before capital is at risk. [D]

---

## 4. Architecture (derived from requirements)

The old spec's architecture was sound and is adopted, with the module *contracts* stated
as requirements rather than descriptions. Data flows one direction:
**Strategy → Risk → Execution → State.** No layer reaches backward.

```
Orchestrator / Scheduler
  ├── Data Layer (feed + historical cache + integrity checks)
  ├── Strategy Engine (registry, N strategies, isolated failure)
  ├── Risk Manager (the ONLY path from Signal to Order; can veto/resize)
  ├── Execution Engine (order submission, retries, idempotency, reconciliation)
  ├── State Store (SQLite; source of truth incl. rejected signals and reasons)
  └── Monitoring (structured logs, metrics, alerting, health verdict)
```

**R-7.1** Strategies MUST NOT talk to the broker directly. Only the Execution Engine may. [D]

**R-7.2** Every broker adapter MUST inherit from a single `BrokerAdapter` ABC. A standalone
adapter class silently breaks the orchestrator factory. (Carried-forward lesson, D-001.) [U]

**R-7.3** One strategy's exception MUST NOT crash the engine or other strategies. [D]

**R-7.4** The engine MUST be genuinely broker-agnostic: no broker-specific types leak
upward, a broker-neutral `health()` contract, per-broker secret names, and a broker column
in the state DB. [D, research 06]

**R-7.5** The broker interface is **FIX 4.4** (D-019). Secrets (the FIX password) MUST live in
the environment only; a config object MUST NOT render the password in its `repr`, and an
encoded `Logon` message (which carries the password in tag 554) MUST NEVER be logged. [D]

---

## 5. Requirements by domain

### 5.1 Strategy layer

**R-8.1** All strategies implement one ABC with an event-driven `on_bar(candle, history)`
and an optional vectorised `generate_signals(df)` for fast screening/optimisation. [D]

**R-8.2** Strategies MUST emit `suggested_sl` and `suggested_tp`. The risk manager rejects
signals without them. (Carried-forward lesson: the original MA crossover produced **zero
trades** for this reason.) [U]

**R-8.3** Strategy loading MUST be by module path with automatic subclass discovery — never
by parsing a class name out of a dotted path. [U]

**R-8.4** v1 ships exactly two reference strategies to validate the interface (one trend,
one mean-reversion) plus a stub proving the interface accepts non-technical strategies. [D]

### 5.2 Data layer

**R-9.1** The historical store MUST be a local cache (SQLite/Parquet) updated incrementally,
serving both live and backtest from one source. [D]

**R-9.2** Data integrity checks MUST detect gaps, duplicate bars, and stale quotes. [D]

**R-9.3** Free-data limits MUST be respected in design, not discovered mid-backtest: Yahoo
Finance gives ~60 days of 15m, ~2 years of H1, 5+ years of D1, and **no true bid/ask and no
swap data**. [U/D]

**R-9.4** Because free data lacks bid/ask, the backtester MUST impose a modelled spread
rather than assume mid-price fills. Where bid/ask realism matters, free tick data
(Dukascopy) MAY be used to calibrate the spread model. [D]

**R-9.5** All bar boundaries MUST be anchored to the **broker's** grid — 17:00
`America/New_York`, the 5pm FX rollover — resolved through `zoneinfo`, never a hardcoded
UTC offset. Resampling MUST only occur **from a finer granularity onto that grid**.
Resampling onto an implicit UTC-midnight grid is prohibited: it agreed with the broker on
**0 of 999** H4 bars, and the resulting backtest would have measured a different market
while looking entirely plausible. Parity is verified by `scripts/check_bar_alignment.py`,
which MUST exit non-zero if the broker's own bars fall off our grid. [D]

**R-9.6** Every integer on the wire MUST be divided by the divisor documented for **its own
message type**, and that divisor MUST be verified against an independent source rather than
assumed. They differ: cTrader scales **trendbar** prices by a fixed `100000` for every
symbol, but **order** prices by `10 ** digits`. Conflating them produced a silent **100x**
error on every JPY pair — correct on all five 5-digit pairs by coincidence, and invisible to
every internal check. Scale errors are only detectable against an external reference. [D]

**R-9.7** A bar's UTC date MUST NOT be assumed to identify its trading day. On this grid an
H4 bar spans 21:00–01:00 UTC, so daily aggregation and gap checks MUST use
`core.bar_grid.trading_day` and the grid, not a midnight boundary or a fixed tolerance. [D]

### 5.3 Risk manager

This is the most important module. Research 03 found the old defaults partly naive.

**R-10.1** Every order MUST carry a stop-loss; orders without one are rejected. [D]

**R-10.2** Minimum stop distance: **≥ 5× current spread AND ≥ 1.5× ATR**. [D]

**R-10.3** Risk per trade: **0.5% of equity** (permissible range 0.25–1.0%). [D]

**R-10.4** Portfolio heat: **3% naive cap, 2% cluster-adjusted cap.** ⚠️ This *tightens* the
old spec's 5%, which research 03 finds too loose — 5% implies a ~10-position correlated
cluster approaching a third of the drawdown halt in one bad move. [D — changed from prior]

**R-10.5** Heat MUST be computed on the **correlated book** using
σ_portfolio = sqrt(ΣRᵢ² + 2ΣρᵢⱼRᵢRⱼ), not as an arithmetic sum. Three independent 1% risks
→ 1.73% effective; three short-USD positions at ρ=0.8 → **2.79%** effective. [D]

**R-10.6** Correlation guard is promoted from "optional v2" to **v1**: correlation lookback
90 bars, cluster threshold ρ ≥ 0.7, one position per symbol. [D — changed from prior]

**R-10.7** Daily loss limit: **2.5%**, rolling at the exchange-timezone boundary
(America/New_York), persisted so it survives restarts. [D]

**R-10.8** Drawdown circuit breaker MUST be **graduated**: **10% soft (halve size) → 15% hard**
(halt new entries; existing positions still managed). Trip state persisted.

> Tightened from the original 15%/20% by **D-010** to match the user's stated 15% tolerance.
> Note this makes the halt *reachable*: at the forced 3–9× oversizing of D-002, the expected
> max drawdown would have exceeded a 15% hard halt in normal operation. Correct sizing (D-013)
> is what makes this threshold survivable. [D]

**R-10.9** Sizing MUST scale **down** after drawdown (recovery-mode multiplier ~0.5× while
below prior peak equity), not merely halt. [D]

**R-10.10** Margin usage MUST be monitored continuously and capped at **≤ 25% of equity**.
The bot halts new entries well before the broker's stop-out level; it never relies on
stop-out to protect the account. [D]

**R-10.11** Every risk decision MUST be logged with inputs and the formula output,
**including rejections and the reason**. [D]

**R-10.12** Sizing MUST be a pure, unit-tested function
`(equity, risk_pct, sl_pips, pip_value) → lots`, rounding **down** to the lot step. [D]

⚠️ **R-10.13** Percentage config MUST NOT be divided twice. (Carried-forward bug: config
`0.5` meaning 0.5% was divided by 100 a second time.) [U]

**R-10.14** The risk manager MUST compute and log **notional exposure and effective leverage**
per position and for the whole book, and reject any order that would push book-wide effective
leverage above the configured ceiling. (Added by D-014; expected notional leverage is ~3–5:1
because stops are wide.) [D]

⚠️ **R-10.15** If the required stop distance **cannot be expressed** at the broker's minimum
lot size within the permitted risk band, the risk manager MUST **reject the signal**, never
round up into an oversized position. It MUST log the reason and the minimum equity that would
have made the trade valid.

> This is the rule that D-002/D-013 turn on: at NZD 1,700 a D1 signal against a 105-pip stop
> needs 1.06% risk at the 0.01-lot minimum — 2× budget — so it must be refused, not traded.
> Phase 6 paper trading therefore validates **H4 strategies only**. [D]
>
> ⚠️ **The 0.01-lot figure is verified for Pepperstone and is NOT yet verified for BlackBull
> (V7).** If BlackBull's minimum lot is larger, D-013's capital plan must be recomputed before
> Phase 7. R-10.15 is the rule that will surface this automatically rather than oversizing.

### 5.4 Validation and anti-overfitting

**R-11.1** **No fold is out-of-sample without purging and embargoing.** [D]

**R-11.2** Any optimisation process MUST declare its total trial count **N**. A process that
cannot report N cannot assess its own overfitting risk. [D]

**R-11.3** The system MUST maintain a persistent project-level **trial ledger**
(`trials.jsonl`) recording every configuration tried, feeding N into the deflated Sharpe
calculation. [D]

**R-11.4** Walk-forward: default train ≥ 3 years, test 6–12 months, step = test length,
embargo 1–2% of sample, **≥ 6 non-overlapping OOS folds**. Report the WF efficiency ratio
(OOS Sharpe / IS Sharpe): **≥ 0.7 robust, < 0.4 fragile**. [D]

**R-11.5** The validation harness MUST implement **Combinatorial Purged Cross-Validation**
(N=8, k=2 → 28 paths) and report **PBO** (probability of backtest overfitting):
**< 0.25 acceptable, > 0.50 reject.** [D]

**R-11.6** The harness MUST report the **Deflated Sharpe Ratio**, deflating the observed
Sharpe by the expected max Sharpe from N trials (inputs: observed SR, N, V[SR], sample
length, skewness, kurtosis, benchmark SR). A PSR of 0.99 can legitimately fall to DSR 0.82
once trials are declared. [D]

**R-11.7** The harness SHOULD implement **Hansen's SPA test** (preferred over White's
Reality Check as strictly more powerful) over the searched universe. [D]

**R-11.8** The **Minimum Backtest Length** constraint MUST be enforced:
MinBTL(years) ≤ 2·ln(N)/E[max SR]². With only 5 years of data, **no more than ~45
independent configurations** can be tried before near-guaranteed in-sample Sharpe 1.0 /
OOS zero. This caps the search budget. [D]

**R-11.9** Robustness tests MUST include: parameter **plateau** analysis (select the
centroid of a broad contiguous plateau, not an isolated spike), **trade-order bootstrap**
(Monte Carlo), **block-bootstrap** price perturbation, and a **cost-sensitivity sweep**
(performance must survive **2× modelled costs**). [D]

**R-11.10** `validate_gates.py` MUST fail the build when any gate in §7 is breached, and
strategies failing gates MUST be automatically excluded from live config. [D]

### 5.5 Execution engine

**R-12.1** Every order intent MUST carry a client-side unique ID (IB `cOID` valid 24h; MT5
via magic number/comment) so a retry after a network blip cannot double-submit. [D]

**R-12.2** After every submission the engine MUST re-query broker state and reconcile —
never trust the local assumption that an order succeeded. [D]

**R-12.3** On every startup the bot MUST query broker state, match by ID, **adopt orphaned
positions**, and **refuse to trade until local DB and broker agree**. [D]

**R-12.4** Retries MUST handle requote, slippage tolerance, partial fill, and order timeout
with cancel. [D]

**R-12.5** The engine MUST assume automated trading may be **disabled** on the live account
by default (MT5 returns error 4752) and handle that return code explicitly. [D]

**R-12.6** Client-side API throttling is REQUIRED: IBKR Web API 10 req/s; TWS API
~50 msg/s; historical data max 50 simultaneous requests with no identical request within
15s. [D]

### 5.6 State store

**R-13.1** SQLite in v1, structured so migration to PostgreSQL is trivial. [D]

**R-13.2** The local DB (not the broker's history) is the source of truth for reporting and
drawdown maths, because it must survive broker/VPS reinstalls and captures the *why*
behind decisions, including rejected signals. [D]

**R-13.3** Persisted: trades, signals (incl. rejected + reason), equity snapshots, strategy
attribution, risk decisions, kill-switch state, trial ledger. [D]

**R-13.4** Timestamps MUST be timezone-aware UTC
(`datetime.now(timezone.utc).isoformat()`). Naive `utcnow()` causes UI date drift. [U]

### 5.7 Operations and monitoring

**R-14.1** The bot MUST run under process supervision with auto-restart: `systemd`
(`Restart=always`, `WatchdogSec` + `sd_notify` for hung-process detection, `StartLimit*` to
cap crash loops) on Linux, or Docker `restart: unless-stopped`. A bare `python bot.py` is
unacceptable. [D]

**R-14.2** An **external dead-man's-switch heartbeat** is a hard requirement, not a nicety.
Oracle may reclaim any Always-Free instance whose 95th-percentile CPU, network and memory
all stay under 20% over a 7-day window. [D]

**R-14.3** Clock sync MUST be active (`chrony`, `makestep 1 3`), alerting above ~100ms
offset, because bar-close logic is wall-clock dependent. Broker server time vs local time
is an early-warning metric. [D]

**R-14.4** Market calendar MUST be exchange-timezone-based (America/New_York), never
UTC-hardcoded. FX runs Sun ~17:00 to Fri ~17:00 NY with a 6-minute daily break and an extra
NZD break; DST shifts the UTC boundary twice a year. [D]

**R-14.5** Health MUST be a single verdict distinguishing **HEALTHY | MARKET_CLOSED |
DEGRADED | DEAD**, so "bot is fine but market is closed" is never confused with "bot is
dead". [D]

**R-14.6** Alerting MUST page on: kill-switch trips, heartbeat loss, market-hours
disconnects, crashes, clock divergence. Everything else is logged or digested. [D]

**R-14.7** Logs MUST be structured (JSON lines) with rotation and retention; the audit
trail MUST be shipped off-box so a VPS loss does not erase it. [D]

**R-14.8** Secrets MUST come from environment/secrets manager; never committed. `config.yaml`
is gitignored with a committed `config.example.yaml`. [U]

**R-14.9** DR runbook MUST exist: positions are protected by mandatory stop-losses while the
host is down; the operator reconciles at the broker, stands up a scripted replacement host,
restores the off-box DB backup, and starts in **paper mode to reconcile before resuming**. [D]

### 5.8 Compliance and tax (NZ)

**R-15.1** The spec MUST NOT hard-code a leverage assumption above **30:1**. The FMA has
consulted on a 30:1 majors / 20:1 minors cap (proposed standard condition 14); it is **not
in force** as of research date, but NZ currently has no statutory cap and this is expected
to change. [D] *(Confirmed by D-014: leverage stays conservative — margin usage ≤ 25% of
equity, expected notional leverage ~3–5:1.)*

**R-15.2** The account MUST remain **single-owner, own-money**. Handling others' money or
selling signals crosses into DI/FAP licensing. [D]

**R-15.3** The system MUST record per-trade NZD conversion at RBNZ mid-rate and export a
**31-March valuation**, because forex is caught by the financial arrangements rules
(subpart EW, ITA 2007) independently of intent. [D]

**R-15.4** FX/CFDs are financial arrangements, **not FIF assets** — a forex-only bot keeps
FIF out of scope. [D]

**R-15.5** Tax records MUST be retained **7 years**. [D]

**R-15.6** The bot MUST NOT be designed around offshore high-leverage brokers. If
> 30:1 leverage is needed for profitability, that is a strategy red flag. [D]

> **Not tax or legal advice.** Confirm the trader-vs-investor classification and cash-basis
> status with an NZ accountant before live trading. [see OD-8]

---

## 6. Delivery phases

Each phase produces something independently testable. The old spec's phase order is kept —
it was good — but every phase now has a **gate**.

| Phase | Deliverable | Gate |
|---|---|---|
| **0. Spec lock** | This document reviewed; all decisions resolved | **G-0** ✅ **PASSED** — OD-1…OD-8 resolved as D-002…D-014 |
| **1. Foundations** | Broker adapter ABC + one adapter (**FIX 4.4**, D-019); data layer with incremental cache; core data contracts | **G-1** live + historical data pulled reliably from the chosen broker; universe correlation matrix measured |
| **2. Strategy + signals** | Strategy ABC, registry, 2 reference strategies; signal logging only | **G-2** strategies run over history and emit SL/TP-carrying signals; zero signals-without-SL/TP |
| **3. Cost model + backtester** | Backtester replaying the same Strategy classes; spread/commission/swap model | **G-3** backtest P&L reconciles against a hand-computed trade; swap modelled incl. triple-Wednesday |
| **4. Validation harness** | Purged walk-forward, CPCV, PBO, DSR, SPA, Monte Carlo, trial ledger | **G-4** harness runs end-to-end and *fails* a deliberately overfit control strategy |
| **5. Risk manager** | Sizing, heat on correlated book, graduated kill-switch | **G-5** every veto condition fires in a unit test; risk-of-ruin tables reproduce |
| **6. Demo trading** on the broker's **demo account** through the real API (option B, D-030) | **G-6** ≥ 100 executed demo trades AND ≥ 3 months; health verdict correct across a weekend; **idealised-fill caveat recorded with every result** |
| **7. Live, minimal size**, phased 10% → 25% → 50% → 100%. | **G-7** ramp completed with predetermined checks; **no re-optimisation** after seeing results. **Out of scope while demo-only (D-029).** |

**R-16.1** No phase may be entered before its predecessor's gate passes. [D]

**R-16.2** Re-optimisation after seeing live results is forbidden without returning to
Phase 4 and re-validating the full pipeline. [D]

---

## 7. Acceptance gates for any strategy

A strategy is eligible for live config **only if all of these pass**. Proposed defaults,
calibrated against §3's honest expectations.

| # | Gate | Threshold | Rationale |
|---|---|---|---|
| G-A | Independent OOS trades | ≥ 100 | Sample-size floor for any statistical claim |
| G-B | OOS history | ≥ 5 years, ≥ 3 regimes | Regime coverage |
| G-C | OOS structure | ≥ 6 WF folds **or** CPCV N ≥ 8 | Not a single lucky split |
| G-D | OOS Sharpe | > 0.5 *and* WF efficiency ≥ 0.7 | Consistency, not just level |
| G-E | Sharpe 95% CI lower bound | > 0 | Distinguishes from zero |
| G-F | Deflated Sharpe Ratio | ≥ 0.95 | Survives multiple-testing correction |
| G-G | PBO | < 0.25 | Not a backtest-overfit artefact |
| G-H | Hansen SPA | p < 0.05 | Survives the whole-universe search |
| G-I | 2× cost survival | still positive | Cost-robustness |
| G-J | Drawdown | DD95 ≤ 1.5× observed | Monte Carlo not understating risk |
| G-K | Search budget | within MinBTL for N | Not data-snooped |
| G-L | Paper trading | ≥ 100 trades AND ≥ 3 months | Forward validation |

> ⚠️ **Be aware of what this costs.** G-A…G-L are strict. Research 01 says realistic net
> Sharpe is 0.3–0.5, and G-D demands OOS Sharpe > 0.5. **These gates will reject most
> strategies, possibly all of them.** That is the intended trade: we would rather ship
> nothing than ship a curve-fit. See **OD-2** if you want a softer posture.

---

## 8. Decisions

> **All decisions are RESOLVED** — recorded in `DECISIONS.md` as D-002…D-014. The options and
> reasoning below are retained as rationale. **Where the prose below contradicts this table,
> the table wins.**

| OD | Question | Resolution | Decision |
|---|---|---|---|
| **OD-1** | Which broker first? | **BlackBull Markets** — FMA Derivatives Issuer (**FSP403326**, ACTIVE), NZ-based, **$0 minimum deposit**. Interface is **FIX 4.4** (D-019) — cross-platform, no Windows VPS. Supersedes Pepperstone (D-003), which **does not accept NZ retail clients**. IB disqualified: its 20,000-unit minimum order is ~68× this account's total notional capacity. | **D-017**, **D-019** |
| **OD-2** | Validation posture | **Strict** — all gates G-A…G-L, time-boxed 3 months. | D-004 |
| **OD-3** | Capital | **Paper at NZD 1,700; live at NZD 3,400.** Verified: 1,700 supports H4 only; 3,400 supports H4 + D1. | D-002, D-013 |
| **OD-4** | Universe + timeframe | **6 pairs — EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD, EURJPY** — on **H4 + D1**. Pruned from 8 by measured correlation (D-016): NZDUSD and GBPJPY dropped. No metals/oil/indices. | D-005, **D-016** |
| **OD-5** | NZ tax classification | **Outstanding** — no accountant ruling yet. Required before live (Phase 6/7); not blocking the build. | D-012.1 |
| **OD-6** | Oracle free vs paid | **Stay on Always Free.** $0/month cost ceiling. | D-007 |
| **OD-7** | Dashboard in v1 | **Deferred.** State store designed to bolt on. | D-009 |
| **OD-8** | Containerised vs bare-metal | **Bare-metal `systemd` + venv.** | D-008 |

**Additional locked decisions:** scope is **forex-only, own-account, personal** (D-006);
drawdown halts tightened to **10% soft / 15% hard** (D-010); session policy **conservative
first** — London/NY overlap, avoid rollover and weekly open (D-011); leverage **conservative,
never assuming above 30:1** (D-014); universe pruned to **6 pairs** by measured correlation
(D-016); broker is **BlackBull Markets**, superseding Pepperstone (D-017); broker availability
claims require a **primary source** (D-018).

> ⚠️ **Open verification items (D-017 / D-019):** BlackBull's **minimum lot size** (the entire
> D-013 sizing model assumes 0.01 lots), **`TargetCompID` casing** (`cServer` as issued vs
> `CSERVER` per spec), whether the demo FIX grant extends to a live account, and TLS/PKI
> requirements. Not settled — see `DECISIONS.md` V7–V14.

---

**OD-1 — Which broker first?** *(biggest single decision; blocks Phase 1)*

Three credible paths, and they pull in different directions:

| Path | Pros | Cons |
|---|---|---|
| **A. Interactive Brokers** | Cheapest (~0.5–0.7 pip all-in); real API (TWS/Client Portal/FIX); **native ARM/Linux** — runs on the existing Oracle VPS at $0; best data | NZ clients served under an **FMA exemption**, so some client-money protections don't apply; **IDEALPRO minimum order 20,000–25,000 units** (~USD 25k / EUR 20k notional) — a real constraint on a small account; $2.00/order minimum |
| **B. FMA-licensed NZ broker** (BlackBull FSP403326, IG FSP684191, CMC FSP41187) | On-shore recourse; segregated NZ trust funds; FSCL/FDRS dispute resolution; smaller minimum lots | Mostly **MT4/MT5 only** → Windows-only Python API → forces a paid Windows VPS (~$7–13/mo); CMC has no public retail REST/FIX |
| **C. Pepperstone (ASIC)** | Cross-border but **cTrader Open API** — genuinely cross-platform, not Windows-locked | Not FMA-licensed (cross-border entity); no NZ recourse |

> **Recommendation: A first, with a decision checkpoint.** IB is the only option that is
> cost-efficient, natively cross-platform, and API-first. **But OD-3 (account size) may
> disqualify it** — if the account is too small for a 20k-unit minimum order to express a
> 0.5% risk unit sensibly, **C then B** is the better order, and we accept the Windows VPS.
> Do not start Phase 1 until this is settled.

---

**OD-2 — Validation posture: strict or pragmatic?** *(blocks Phase 0 sign-off)*

- **(a) Strict** — ship only strategies passing all of G-A…G-L. High confidence, high risk
  of shipping nothing.
- **(b) Pragmatic** — relax G-F (DSR ≥ 0.90) and G-A (≥ 60 trades), accept more false
  positives, ship sooner with smaller size.

> **Recommendation: (a) strict, with a time-box.** Run strict for a fixed research window
> (suggest 3 months). If nothing passes, that is *information* — it means the search space
> was the problem, not the gates. Downgrading to (b) later is safe; the reverse is not.

---

**OD-3 — Initial capital and account size?** *(blocks OD-1 confirmation and all sizing tests)*

Drives: whether IB's minimum order is workable, which sizing test cases are meaningful,
whether fixed-fractional 0.5% produces expressible lot sizes, and the tax picture.

> **Recommendation:** state a figure (even a range). Needed for R-10.12's unit tests to be
> meaningful. If it is under ~USD 10k, IB likely disqualifies itself.

---

**OD-4 — Instrument universe and timeframe?** *(blocks Phase 1 universe work)*

> **Recommendation:** start with **6–8 liquid majors/crosses** (EURUSD, GBPUSD, USDJPY,
> AUDUSD, NZDUSD, USDCAD, EURJPY, GBPJPY) on **H4 and D1**, then prune by measured
> correlation per R-2.2. Explicitly avoid over-weighting USD pairs.

---

**OD-5 — Tax classification confirmation?** *(does not block build; blocks live)*

Is this trading "in business" (taxable income, provisional tax above $5k RIT, ACC levy) or
investor treatment? Cash-basis vs accrual (the IS 22/05 thresholds may exclude you).

> **Recommendation:** get an NZ accountant's written view during Phase 6. Build R-15.3's
> export regardless — it costs little and is needed either way.

---

**OD-6 — Hosting: stay on Oracle Always Free or move to paid?**

Oracle halved the free ARM allowance to 2 OCPU/12GB (enforced 18 Aug 2026) and may reclaim
idle instances. Pay-As-You-Go removes the capacity lottery but permits billing.

> **Recommendation:** stay free for Phases 1–5 (development), revisit before Phase 6's
> consistent 24/5 soak test. Hunt down the ~$10/mo budget only if reclaim becomes a real risk.

---

**OD-7 — Dashboard in v1 or deferred?**

> **Recommendation:** defer. Design the state store so it bolts on (R-13), and use the
> Telegram digest for visibility during the soak test.

---

**OD-8 — Containerised or bare-metal?**

> **Recommendation:** bare-metal `systemd` + venv for v1 (fewer moving parts, easier
> debugging), containerise once the pipeline is proven. This changes artifacts, not
> requirements.

---

## 9. Risk register

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| RK-1 | **Overfitting** — the #1 risk, evidenced in our own prior work | Silent, sustained losses | Phase 4 harness before any live consideration; trial ledger; R-11.* |
| RK-2 | **Costs erode the edge** | Strategy looks fine, bleeds live | Cost model first-class (R-4.*); 2× cost gate G-I |
| RK-3 | **Oracle reclaims the free instance** | Bot silently stops | External heartbeat R-14.2; alerting R-14.6 |
| RK-4 | **Swap/carry overlooked** | Multi-day trend returns overstated ~8× on carry-negative holds | R-4.2 |
| RK-5 | **Correlated positions stack risk** | One USD move hits every position | R-10.5/R-10.6 cluster-adjusted heat |
| RK-6 | **Auto-trading silently disabled at broker** | Bot runs, never trades | R-12.5 (MT5 error 4752); startup reconciliation R-12.3 |
| RK-7 | **DST/market-calendar bug** | Trades during closed market; wrong daily-loss window | R-14.4 exchange-timezone calendar |
| RK-8 | **FMA imposes leverage cap mid-build** | Strategy invalidated | R-15.1 no assumption above 30:1 |
| RK-9 | **FIF creep** — account diversifies into offshore equity/ETFs | Tax complexity beyond design | R-15.4 keep forex-only; flag if scope changes |
| RK-10 | **Operator (human) disables the bot at max drawdown** | Crystallises the worst point | §3 payoff-structure expectation-setting before capital |

---

## 10. Traceability

| Spec area | Research |
|---|---|
| §2.1 trend primacy, §2.2 diversification, §2.4 costs | 01, 02 |
| §3 expectations, retail base rate | 01 |
| §5.2 data limits, §5.5 execution, §5.8 broker/leverage | 02, 05 |
| §5.3 risk manager, §3 drawdown | 03 |
| §5.4 validation, §7 gates | 04 |
| §5.6 state, §5.7 operations | 06 |
| R-15.3 tax export | 05 |

**Known gap:** research 03 cites sources at domain level rather than resolvable URLs
(9 source lines, no deep links). Its mathematics is derived and self-consistent, and the
leverage-cap claims were independently spot-checked, but its citations are the weakest of
the six. Re-verify any 03-derived number before it becomes load-bearing.

---

*End of draft v0.1. Review, resolve OD-1…OD-8, then record decisions in `DECISIONS.md` and
update `DEV_STATE.md`.*
