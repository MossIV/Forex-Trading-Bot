# Decision Log

Lightweight, append-only record of decisions that constrain the build. Each entry is a
decision that a later reader (human or agent) should not silently reverse. Newest first.

---

## D-001 — `Forex-Trading-Bot` is a fresh build, not a migration

**Date:** 2026-10-04
**Status:** Accepted (user-confirmed)
**Deciders:** User

### Context

An earlier, fully-built bot exists at `D:\github\Trading_Bot` (MT5 + IB dual-broker,
pluggable strategies, backtester, ~30 modules, plus a `forex_bot_spec.md` architecture
document). This repo, `D:\github\Forex-Trading-Bot`, was created empty — a fresh `main`
branch with no commits.

The two obvious paths were:

- **A. Migrate / continue** — copy `Trading_Bot` in and iterate on it.
- **B. Fresh, cleaner start** — design from requirements up, reusing hard-won lessons
  but not inheriting the existing structure.

### Decision

**Option B.** This repo is a fresh build. `Trading_Bot` is treated as a source of
*lessons and reference material*, not as a codebase to extend.

### Consequences

- Nothing is copied in by default. Any reuse from `Trading_Bot` is a deliberate,
  individually-justified decision (record a `D-00x` entry when it happens).
- The spec starts from what a profitable bot *requires*, not from what the old code
  happened to look like. Architecture follows requirements, not precedent.
- Known lessons from `Trading_Bot` are still binding inputs — see below — because
  re-learning them the hard way would be wasteful.

### Lessons carried forward (from `Trading_Bot`, treated as prior evidence)

1. **Broker adapters must share one ABC.** `MT5Adapter` must inherit from
   `BrokerAdapter`; a standalone adapter class silently breaks the orchestrator factory.
2. **Strategies must emit `suggested_sl` / `suggested_tp`.** The risk manager rejects
   signals without them — the original MA crossover produced zero trades for this reason.
3. **Don't chunk within a backtest loop.** `df.iloc[:i+1]` slicing is O(n²); use a rolling
   window and precompute indicators over the full frame.
4. **Percentage config must not be divided twice.** Config stored `0.5` meaning 0.5%, and
   the sizing code divided by 100 a second time.
5. **Free data has hard limits.** Yahoo Finance: ~60 days of 15m, ~2 years of H1, 5+ years
   of D1, no true bid/ask, no swap data. This constrains what a free-data validation
   harness can honestly claim.
6. **Return vs Sharpe is a genuine trade-off, not a bug.** D1 forex trend capture showed
   ~22% return at Sharpe ~0.70, versus ~1.6 Sharpe at near-zero return. This is the
   overfitting signature that makes the validation requirements (research doc 04) a
   first-class part of the spec rather than an appendix.

### Open items this decision does *not* settle

- Whether any module is ported wholesale later (each port gets its own decision entry).
- Which broker is targeted first (research doc 02 / 05 feed this).
- Whether the old repo is archived, kept as reference, or deleted (user's call, later).

---

## D-002 — Trading capital: **500 NZD** — ⚠️ ACCEPTED WITH BLOCKER

**Date:** 2026-10-04
**Status:** Accepted as stated, **but it cannot support the specified risk model.** See D-003.

### Decision

Starting capital is **500 NZD** (~USD 292 at NZD/USD 0.5842).

### Why this is flagged, with the arithmetic

Pepperstone's minimum trade size is **0.01 lots** (1,000 units, pip value ≈ USD 0.10).
Spec **R-10.3** targets 0.5% risk per trade, and **R-10.2** requires
SL ≥ 1.5 × ATR. Those two rules are incompatible at this account size:

| Timeframe | ATR(14) | Min stop (1.5×ATR) | Loss @ 0.01 lot | % of account | Intended × |
|---|---|---|---|---|---|
| H4 | 30 pips | 45 pips | USD 4.50 | **1.54%** | 3.1× |
| H4 (wide) | 40 pips | 60 pips | USD 6.00 | **2.05%** | 4.1× |
| D1 | 70 pips | 105 pips | USD 10.50 | **3.59%** | 7.2× |
| D1 (wide) | 90 pips | 135 pips | USD 13.50 | **4.62%** | 9.2× |

The account's *target* 0.5% risk is USD 1.46, which at 0.01 lots implies a **14.6-pip stop** —
further below the required minimum than the model permits. The smallest position the broker
will accept already risks **3.1×–9.2×** the intended per-trade risk.

**Minimum capital for the 0.5% rule to be expressible:**

- H4 only (50-pip stop): **NZD ~1,700**
- Including D1 (100-pip stop): **NZD ~3,400**

**Drawdown consequence of the forced risk level** (45% win rate, 1,000 trades, expected
longest losing streak 11.6 losses):

| Risk/trade | Expected max drawdown | vs user's stated 15% tolerance |
|---|---|---|
| 0.50% (intended) | 5.6% | comfortable |
| 1.71% (forced, H4) | **18.1%** | **exceeds** |
| 3.42% (forced, D1) | **33.1%** | **far exceeds** |

### Resolution required

See **Q19** in `QUESTIONS.md`. The three viable paths are: increase capital to ~NZD 1,700–3,400;
run **paper-only** at 500 NZD until capital grows; or switch to a nano-lot broker
(0.001 lots) that accepts NZ clients — note Pepperstone does **not** offer nano lots.

### Consequences

- Phase 1–6 can proceed regardless — they are broker-connected but not capital-dependent.
- **Phase 7 (live money) cannot start at 500 NZD without either more capital, a nano-lot
  venue, or an explicit decision to run the bot at 3–9× its intended risk.**
- The risk manager should hard-fail rather than silently oversize if the required stop
  distance cannot be expressed at the minimum lot size.

---

## D-003 — Broker: **Pepperstone (ASIC)**

**Date:** 2026-10-04
**Status:** Accepted

Chosen over Interactive Brokers (which is disqualified by D-002: IDEALPRO's 20,000-unit
minimum order is ~68× this account's entire notional capacity) and over FMA-licensed NZ
brokers (which would force a paid Windows VPS, conflicting with D-009's $0 budget).

Verified: Pepperstone accepts NZ clients, sets **no minimum deposit**, permits algorithmic
trading, and exposes the **cTrader Open API** — genuinely cross-platform, so it does not
require Windows and runs on the existing Oracle ARM VPS.

Trade-offs accepted: cross-border ASIC entity, so **no NZ ombudsman recourse**; and no
nano lots (constrains D-002's resolution).

---

## D-004 — Validation posture: **strict**

**Date:** 2026-10-04
**Status:** Accepted

All gates G-A…G-L apply. Time-boxed to 3 months; if nothing passes in that window, revisit
the search space before relaxing the gates.

---

## D-005 — Instruments and timeframe

**Date:** 2026-10-04
**Status:** Accepted

6–8 liquid majors/crosses on **H4 + D1**, pruned by measured correlation (R-2.2). No pairs
excluded by preference; **metals, oil and indices are out of scope**. M15 remains the cost
floor, not a target.

---

## D-006 — Scope constraints

**Date:** 2026-10-04
**Status:** Accepted

- **Forex only** (no equities/ETFs → FIF rules stay out of scope; R-15.4).
- **Own account only** — no third-party money, no signals (stays clear of FMA DI/FAP
  licensing; R-15.2).
- **Personal account structure** (not a company).

---

## D-007 — Hosting, data and budget

**Date:** 2026-10-04
**Status:** Accepted

- Stay on **Oracle Cloud Always Free** (2 OCPU / 12GB ceiling; idle-reclaim risk stands, so
  R-14.2's external heartbeat is mandatory).
- **Free data tier only** (Yahoo + Dukascopy ticks for spread calibration).
- **Monthly running-cost ceiling: $0.** A Windows VPS for MT5 is therefore excluded, which
  is consistent with D-003.

---

## D-008 — Deployment: bare-metal `systemd`

**Date:** 2026-10-04
**Status:** Accepted

Bare-metal Python venv + `systemd` for v1, not containerised. Revisit after the pipeline is
proven.

---

## D-009 — Deferred items

**Date:** 2026-10-04
**Status:** Accepted

- **Dashboard: deferred.** State store designed so it can be bolted on (R-13).
- **Value (PPP/REER) strategy leg: deferred.** Not in v1; revisit once the validation
  harness exists.

---

## D-010 — Drawdown tolerance: **15%** → halt thresholds tightened

**Date:** 2026-10-04
**Status:** Accepted

User tolerance is 15%. Spec **R-10.8** is therefore amended: **soft halt 10%** (halve size),
**hard halt 15%** (stop new entries), replacing the earlier 15%/20%.

⚠️ Note the tension with D-002: at 500 NZD the *forced* risk level produces an expected max
drawdown of 18–33%, which would trip the hard halt in normal operation. This is a further
argument for resolving Q19 before any live trading.

---

## D-011 — Session policy: conservative first

**Date:** 2026-10-04
**Status:** Accepted

Trade conservatively at first and stay open to widening once confidence increases. Concretely:
start with the London/NY overlap and avoid rollover (21:50–22:10 GMT) and the first 30
minutes of the weekly open, per **R-4.4**. Revisit after Phase 6.

---

## D-012 — Open items carried forward from the answers

**Date:** 2026-10-04
**Status:** Open

1. **Tax classification (Q5):** no accountant ruling yet. Required before live trading
   (Phase 6/7), not blocking earlier phases. The R-15.3 export gets built regardless.
2. **Leverage (Q14):** answered "no leverage". In retail FX this is not literally achievable
   — a 0.01-lot EURUSD position is ~USD 1,080 notional, which is **~3.7:1** against a
   USD 292 account. Read as "keep leverage conservative, well inside 30:1" pending
   confirmation. See **Q20**.
3. **IBKR margin model (Q15):** answered "portfolio margin", but that is an IBKR concept and
   D-003 selects **Pepperstone**. The answer is moot unless the broker decision changes.
4. **Pepperstone entity/onboarding:** still to verify which legal entity holds the NZ client
   account (V2).

---

## D-013 — Capital plan: **paper at NZD 1,700, live at NZD 3,400** — ✅ RESOLVES the D-002 blocker

**Date:** 2026-10-04
**Status:** Accepted. Supersedes the "blocker" status of D-002 (the conflict is now resolved,
not merely flagged).

### Decision

- **Live capital target: NZD 3,400** (~USD 1,986 at NZD/USD 0.5842)
- **Paper-trading account size: NZD 1,700** (~USD 993)

### What each size actually supports (verified arithmetic)

**At NZD 1,700 (paper) — H4 only:**

| Timeframe | Min stop (1.5×ATR) | Risk @ 0.01 lot | Verdict |
|---|---|---|---|
| H4 | 45–60 pips | **0.50%–0.60%** | ✅ expressible — matches the 0.5% rule |
| D1 | 105–135 pips | **1.06%–1.36%** | ❌ **not expressible** — 2–3× over budget |

**At NZD 3,400 (live) — H4 and D1 both work:**

| Timeframe | Min stop | Expressing ~0.5% | Verdict |
|---|---|---|---|
| H4 | 50 pips | 0.02 lots → **0.50%** | ✅ exact |
| D1 | 105 pips | 0.01 lots → **0.53%** | ✅ within the 0.25–1.0% band |

### Consequences

- **Paper trading (Phase 6) validates H4 strategies only.** A D1 strategy cannot be honestly
  paper-traded at NZD 1,700 — the risk manager must refuse it, not oversize it.
- **D1 becomes available at the live size (NZD 3,400).**
- Lot-size granularity is coarse at these sizes: the 0.01-lot step means risk lands in
  discrete increments. The risk manager MUST round **down** and report the realised risk %,
  not silently round up into an oversized position.
- If live funding is delayed, the paper phase can proceed indefinitely at NZD 1,700 at zero
  cost. There is no dependency the other way.

---

## D-014 — Leverage: conservative, well inside 30:1

**Date:** 2026-10-04
**Status:** Accepted

Answer to Q20. The intent behind "no leverage" is **conservative leverage**, not a literal
1:1 constraint (which is unachievable in retail FX: a 0.01-lot EURUSD position is ~USD 1,080
notional ≈ 3.7:1 against the NZD 1,700 paper account).

Binding rules:

- **R-10.10 stands**: margin usage capped at **≤ 25% of equity**, monitored continuously.
- **No assumption above 30:1** anywhere in the code or config (R-15.1) — the FMA has consulted
  on a 30:1 majors / 20:1 minors condition and, although not in force, the spec must not be
  built on higher leverage being permanently available.
- Notional leverage is expected to stay in the **~3–5:1** range in practice because stops are
  wide (1.5–2× ATR) and risk is fixed-fractional — the binding constraint is stop distance,
  not the broker's margin limit.

> **New requirement (from this decision):** the risk manager MUST compute and log **notional
> exposure and effective leverage per position and for the whole book**, and reject any order
> that would push book-wide effective leverage above the configured ceiling. See R-10.14.

---

## D-015 — Free-data quality: ~7 missing weekdays/year, and Yen pairs are twice as bad

**Date:** 2026-10-04
**Status:** Accepted (finding). Produces a new Phase 3 requirement.

### Evidence

Phase 1 pulled **8 pairs × 5 years of D1 (10,005 bars)** from the free Yahoo feed and ran the
R-9.2 integrity checks. Result — unexpected (non-weekend) gaps per pair:

| Pair | Unexpected gaps | Weekend gaps | Bars |
|---|---:|---:|---:|
| USDJPY | **71** | 230 | 1231 |
| EURJPY | **69** | 238 | 1235 |
| NZDUSD | 64 | 234 | 1239 |
| GBPJPY | 62 | 233 | 1242 |
| AUDUSD | 55 | 235 | 1250 |
| EURUSD | 37 | 245 | 1265 |
| USDCAD | 33 | 246 | 1271 |
| GBPUSD | **31** | 242 | 1272 |

**~31–71 missing weekdays per pair per 5 years (≈6–14/year).** The gaps are **systemic** —
the same dates recur across pairs — so this is a property of the Yahoo FX series, not of any
one instrument. Some are genuine market holidays (US Thanksgiving is visible); the majority
are data holes.

### Bug found and fixed in the process

Five of EURUSD's 42 apparent faults were a **defect in our own checker**, not the data: the
normal weekly gap becomes **3 days + 1 hour** across a DST transition (because bars are
stamped in exchange-local time), which a hard 3-day cap misclassified as data loss. Recurred
every late October (`2021-10-28`, `2022-10-27`, `2023-10-26`, `2024-10-24`, `2025-10-23`).
`MAX_WEEKEND_GAP` is now 3 days + 6 hours, with regression tests on both sides of the boundary.

### Consequences

- **New Phase 3 requirement:** the backtester MUST define an explicit missing-bar policy
  (skip / forward-fill / no-bar). Silently closing gaps would corrupt indicator warmup and
  ATR, which feed position sizing — so the choice must be deliberate and documented.
- **Free data is adequate for strategy research, not for final validation.** This reinforces
  R-9.4 and is an argument for validating the surviving strategy against a second source
  before live money.
- **A data-quality gate should exist:** no series is backtestable until it passes
  `check_series`, and the missing-day rate must be reported alongside any performance figure.
- **Yen pairs carry roughly double the gap rate.** Relevant because JPY crosses are in the
  candidate universe (D-005) — and it is a reason to be cautious about over-weighting them.

---

## D-016 — Universe correlation measured: 8 candidates collapse to ~5 independent units

**Date:** 2026-10-04
**Status:** Finding recorded; **universe pruning recommended, awaiting user confirmation.**

### Evidence

Daily-return correlation over **1,044 aligned observations** (2021-10-04 .. 2026-10-01):

| | EURUSD | GBPUSD | USDJPY | AUDUSD | NZDUSD | USDCAD | EURJPY | GBPJPY |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **EURUSD** | +1.00 | +0.80 | −0.50 | +0.65 | +0.67 | −0.62 | +0.29 | +0.19 |
| **GBPUSD** | +0.80 | +1.00 | −0.47 | +0.69 | +0.71 | −0.63 | +0.16 | +0.40 |
| **USDJPY** | −0.50 | −0.47 | +1.00 | −0.39 | −0.46 | +0.35 | +0.68 | +0.62 |
| **AUDUSD** | +0.65 | +0.69 | −0.39 | +1.00 | **+0.89** | −0.76 | +0.11 | +0.21 |
| **NZDUSD** | +0.67 | +0.71 | −0.46 | **+0.89** | +1.00 | −0.72 | +0.06 | +0.15 |
| **USDCAD** | −0.62 | −0.63 | +0.35 | −0.76 | −0.72 | +1.00 | −0.14 | −0.20 |
| **EURJPY** | +0.29 | +0.16 | +0.68 | +0.11 | +0.06 | −0.14 | +1.00 | **+0.84** |
| **GBPJPY** | +0.19 | +0.40 | +0.62 | +0.21 | +0.15 | −0.20 | **+0.84** | +1.00 |

**Six pair-pairs breach the R-10.6 threshold (|rho| ≥ 0.70).** This is the structural
expectation, not noise: pairs share base or quote legs.

### Interpretation

The universe is **not 8 independent bets**. AUDUSD/NZDUSD at +0.89 and EURJPY/GBPJPY at +0.84
are close to the same instrument. A book of "8 positions" could be carrying ~5 units of real
risk — which is exactly the failure mode R-10.5/R-10.6 exist to prevent.

### Recommendation

Prune to **6 pairs** by dropping the two most redundant:

- **Drop NZDUSD** (0.89 with AUDUSD, 0.72 with USDCAD, 0.71 with GBPUSD — the single most
  redundant member).
- **Drop GBPJPY** (0.84 with EURJPY).

This leaves **EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD, EURJPY**. EURUSD/GBPUSD remains at +0.80,
but that is acceptable: the correlation guard treats them as one risk unit rather than
requiring a zero-correlation universe.

**Awaiting user confirmation** — D-005 delegated pruning to measurement, so this is the
measurement. Nothing downstream is blocked either way; the correlation guard handles whichever
set is chosen.

> **✅ CONFIRMED (2026-10-04):** the user approved the prune. Universe is now
> **EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD, EURJPY** (6 pairs). NZDUSD and GBPJPY dropped.

> Full report: `docs/analysis/universe-correlation.md` (regenerate with
> `scripts/universe_report.py`).

---

## D-017 — Broker changed: **BlackBull Markets** (supersedes D-003)

**Date:** 2026-10-04
**Status:** Accepted. Supersedes **D-003** (Pepperstone), which was **wrong**.

### What went wrong with D-003

The user attempted to open a Pepperstone account and was refused: **Pepperstone does not accept
New Zealand retail clients.** Confirmed against secondary sources — Pepperstone routes most
non-UK/EU/AU clients to its **SCB Bahamas** entity, and NZ retail is on its exclusion list
(alongside the US, Canada, Japan, Israel, Belgium).

**My error:** D-003 was recorded as "verified" on the strength of a broker-review aggregator
snippet rather than Pepperstone's own restricted-country list or a regulator's register. This is
exactly the failure the spec's own verification task **V2** existed to prevent. See **D-018**.

### New broker: BlackBull Markets

Verified from primary sources:

| Fact | Value | Source |
|---|---|---|
| Legal entity | **Black Bull Group Limited** | FMA licensed-providers register |
| FSP number | **FSP403326** | FMA |
| Licence category | **Derivatives Issuer** | FMA |
| Licence granted | 12/08/2020 | FMA |
| Licence status | **ACTIVE** | FMA |
| Trading name | Blackbull Markets | FMA |
| HQ | **New Zealand (Auckland)**, founded 2014 | FMA / broker |
| Platform | **cTrader** → cTrader Open API | Spotware's cTrader NZ broker list |
| Min deposit | **$0** | Spotware NZ list + broker account docs |
| Account types | ECN Standard ($0 commission, ~1.3 pip) · **ECN Prime (US$3.00/lot/side, raw ~0.46 pip)** · Prime+ | broker account docs |

**Why this is a better fit than Pepperstone was:**

1. **NZ-regulated, not offshore.** FMA Derivatives Issuer licence, so **FSCL dispute resolution**
   is available — Pepperstone's cross-border ASIC route offered no NZ ombudsman recourse. This
   removes a trade-off D-003 had explicitly accepted.
2. **cTrader → the cTrader Open API plan is unchanged.** Still cross-platform, still no Windows
   VPS, still $0 hosting (D-007 preserved).
3. **$0 minimum deposit** — works unchanged with the D-013 capital plan (NZD 1,700 / 3,400).
4. Domestic NZD funding.

### ⚠️ NOT yet verified — do not treat as settled

I am deliberately not repeating the D-003 mistake. These require confirmation **at account
opening**, not from marketing copy:

- **V7 — minimum lot size.** The whole R-10.15 / D-013 sizing model assumes **0.01 lots**.
  Unconfirmed for BlackBull. If the minimum is larger, the capital plan breaks again.
- **V8 — ✅ ANSWERED by D-019.** BlackBull provisioned **FIX API** credentials rather than
  cTrader Open API access. The interface is now FIX 4.4.
- **V9 — which entity holds the NZ account** (FMA FSP403326 vs the Seychelles FSA arm).
- **V10 — swap/rollover tables** per pair.
- **V11 — clone warning.** The FMA has published `BlackBull FX` among fake-investment-platform
  names. Only `blackbull.com` and FSP403326 are legitimate; verify the FSP number on any page
  before entering credentials.

### Backups (from Spotware's NZ cTrader list), if BlackBull fails verification

| Broker | Min deposit | EUR/USD | Commission | Max leverage |
|---|---:|---|---|---|
| FP Markets | $100 | 0.7 pips | $3/side | 1:500 |
| GO Markets | $0 | — | — | 1:500 |
| FxPro | $100 | 0.5 pips | $3.5/side | 1:30 |

### Consequences

- **D-003's broker is void.** Nothing in the codebase is broker-specific yet, so no rework —
  Phase 1a's `BrokerAdapter` ABC is precisely what made this a config change rather than a
  rewrite. That is the `BrokerAdapter` abstraction paying for itself before a single broker was
  written.
- **Phase 1b** (the cTrader adapter) is unaffected technically: it targets cTrader, not
  Pepperstone.
- All "Pepperstone" references in the spec must be updated to BlackBull.

---

## D-018 — Verification discipline: broker availability needs a primary source

**Date:** 2026-10-04
**Status:** Accepted (process lesson).

**Rule:** a broker's availability to a given country, its licence status, and its instrument
specifications must be verified against **either the regulator's register or the broker's own
restricted-country page** — never a broker-review aggregator, comparison site or SEO snippet.

**Why:** D-003 recorded "Pepperstone accepts NZ" as *verified* on the strength of an aggregator
snippet. It was false. The error survived three document revisions and was only caught when the
user tried to actually open an account. Aggregators lag and generalise; regulators do not.

**Applying it:** the checks that passed this bar were the FMA licensed-providers register
(BlackBull, ACTIVE, FSP403326) and Spotware's own cTrader country list. The checks that did not:
broker review sites, "best brokers" roundups, and marketing copy about "algo trading".

**Corollary:** where a claim cannot be sourced to a primary reference, mark it **unverified**
and add it to the verification list rather than stating it as fact. D-017 applies this to V7–V11.

---

## D-019 — Interface changed: **FIX 4.4** replaces the cTrader Open API plan

**Date:** 2026-10-04
**Status:** Accepted. Answers **V8**. Supersedes the cTrader Open API assumption carried in
D-003/D-017.

### What changed

BlackBull provisioned **FIX API** credentials for a demo account — not the cTrader Open API.
That resolves V8, but not in the direction the plan assumed.

### Verified facts

| Fact | Evidence |
|---|---|
| All four endpoints reachable from the dev host | TCP connect succeeded on `demo.cfixapi.com:5211/5212` (SSL) and `:5201/5202` (plain) |
| DNS | `demo.cfixapi.com` → **132.145.69.205** |
| Protocol version | **FIX 4.4** (cTrader FIX engine specification) |
| Cost | FIX API is **free to cTrader account holders**, no minimum volume or deposit |
| `SenderCompID` format | `<environment>.<brokerUID>.<traderLogin>` — matches what was issued |
| `TargetCompID` | spec requires the literal **`CSERVER`** |
| `TargetSubID` | **`QUOTE`** or **`TRADE`** |

### Library decision: `simplefix`

| Library | Result |
|---|---|
| **`simplefix` 1.0.17** | ✅ installs cleanly — **pure Python**, no toolchain |
| `quickfix` (the C++ engine) | ❌ **build fails** — `cl : Command line error D8021 : invalid numeric argument '/Wno-deprecated'` |

`quickfix` is the more battle-tested engine, but it needs a C++ toolchain — which on the ARM64
VPS (D-007, $0 budget) means another build risk for no benefit at our trade frequency.
**`simplefix` plus our own session layer** keeps the stack portable across Windows dev and ARM64
production.

### Session topology

| Session | Endpoint | `SenderSubID` | Feeds |
|---|---|---|---|
| **Price** | `demo.cfixapi.com:5211` (SSL) | `QUOTE` | Data Layer — market data |
| **Trade** | `demo.cfixapi.com:5212` (SSL) | `TRADE` | Execution Engine — order flow |

Two **independent** sessions with their own sequence numbers, which maps cleanly onto the
existing layer split (R-7.1: only the execution engine talks to the broker).

### Consequences

- **D-007 holds.** FIX is raw TCP/TLS, so nothing needs Windows and the $0-hosting decision
  survives.
- **We implement the FIX session state machine ourselves** — sequence numbers, Heartbeat,
  TestRequest, ResendRequest and gap handling. `simplefix` does encode/decode only. This is
  real work and the main risk of D-019; it is mitigated by testing the wire format
  independently (see below).
- **Phase 1b re-scoped:** `broker/ctrader_adapter.py` → a **FIX adapter** (`broker/fix_adapter.py`)
  on top of `broker/fix_protocol.py`.
- The `BrokerAdapter` ABC is unchanged — the FIX adapter implements the same interface, which
  is why this is a contained change.

### Security rules (non-negotiable)

1. The password lives **only** in `.env` (gitignored). It is never committed, never pasted into
   a chat, and `FixSessionConfig.password` is excluded from `repr()` so it cannot leak through
   a log line or f-string.
2. **Never log an encoded Logon message** — it carries the password in tag 554.
3. Use the **SSL** ports (5211/5212). The plain-text ports (5201/5202) work but put the account
   password on the wire in cleartext.

### New verification items

- **V12 — `TargetCompID` casing.** We were given `cServer`; the cTrader specification states the
  literal value `CSERVER`. Confirm which the engine accepts before assuming either.
- **V13 — does the demo FIX grant extend to a live account**, or must FIX be re-provisioned on
  go-live?
- **V14 — TLS/PKI requirements.** cTrader's FIX engine may require a client certificate or a
  whitelisted source IP; neither was specified with the credentials.

### Progress

`broker/fix_protocol.py` implements the cTrader standard header, `Logon`/`Logout`/`Heartbeat`/
`TestRequest` builders, config-from-environment, and an **independent** checksum implementation
used to cross-check the encoder. 34 protocol tests; full suite at **130 passing**.

---

## D-020 — First live FIX probe: protocol verified working; blocked on account credentials

**Date:** 2026-10-04
**Status:** Accepted (probe result). **V12 and V14 answered. New V15/V16 opened.**

### What the probe proved

`scripts/fix_probe.py` connected to both demo sessions over TLS. The error message **changed
between runs**, which is the evidence that the client side is correct:

| Run | Server response | Meaning |
|---|---|---|
| 1 | `58=Username is required` | Client malformed — tag 553 missing |
| 2 | `58=RET_ACCOUNT_DISABLED` | **Client well-formed; the account rejected it** |

A malformed logon produces a *different* error. Getting a credential-level rejection means the
transport, header, sequence numbering and username derivation are all accepted.

### Answered

- **V12 — ✅ `TargetCompID` = `CSERVER`.** The engine replied with `49=CSERVER` in its own
  messages. The `cServer` casing we were issued was simply informal.
- **V14 — ✅ TLS works with default verification.** No client certificate or IP whitelist was
  required for the demo. (May still apply on live — see V13.)
- **Username (tag 553) is REQUIRED by BlackBull** even though the cTrader specification lists it
  as optional. It is the numeric trader login, which is the trailing component of
  `SenderCompID`, so it is **derived** rather than configured — one less thing to get wrong.

### The blocker: `RET_ACCOUNT_DISABLED` (code 64)

Code 64 means "account blocked/disabled". However, there are **documented community reports of
this exact error on accounts that are demonstrably not disabled** (e.g. the cTrader forum thread
"fxpro via fix api: RET_ACCOUNT_DISABLED"). The ranked causes:

1. **The password is the cTrader *account* password, not the *FIX API* password.** cTrader
   issues a **separate FIX API password**, generated under **cTrader → Settings → FIX API**. The
   credentials as supplied described the password as the "a/c password", which is the likely
   error. **This is the first thing to try.**
2. FIX API not actually enabled on the account (would normally surface as `RET_NOT_ALLOWED`, but
   behaviour varies by broker).
3. Account genuinely disabled/archived (demo accounts can expire with disuse).
4. `SenderCompID` not matching the account.

### Consequence

**No code change is indicated.** The protocol layer, session layer and secret handling all
behave correctly against the live engine. This is an account-side credential issue.

### The good news about the failure mode

The probe produced a **specific, diagnosable server message** rather than a timeout. That is the
whole point of surfacing `58` from a Logout/Reject: a credential problem should say so, not
present as "nothing happened".

### New verification items

- **V15 — regenerate the FIX API password** in cTrader settings and use *that* value, not the
  account trading password. Never paste it into chat; put it in `.env`.
- **V16 — confirm FIX API is enabled** for the account, and whether demo FIX access needs
  activating separately from the demo account itself.

---

## D-021 — Spotware's reference sample confirms our construction; credential still unchanged

**Date:** 2026-10-04
**Status:** Accepted (validation + diagnosis).

### The reference implementation validates our wire format

Spotware's official `spotware/FIX-API-Sample` (C#, last touched 2017 but still the vendor's own
sample) was obtained and compared line by line:

| Element | Spotware sample | Ours | Match |
|---|---|---|---|
| Logon body order | `98=0`, `108`, `[141=Y]`, `553`, `554` | identical | ✅ |
| `TargetCompID` | `CSERVER` | `CSERVER` | ✅ |
| `SenderSubID` | the numeric login | `role.value` (QUOTE/TRADE) | ✅ |
| Price / trade ports | 5211 / 5212 | 5211 / 5212 | ✅ |
| Heartbeat | *"should not expect for a response"* (their last commit) | we do not block on it | ✅ |
| TLS | `SslStream` + cert validation | `ssl.create_default_context()` | ✅ |

**So the client is right.** That is now independently confirmed against the vendor's own sample,
not just inferred from the error message changing.

### One thing the sample reveals that we had wrong by assumption

Market-data requests in the sample use `"EURUSD:WDqsoT"` — **the symbol id carries a
broker-specific suffix**. We cannot assume `EURUSD` is the tradable symbol id on BlackBull. The
correct approach is a **Security List Request** at session start and use the ids the broker
returns. Opened as **V17**.

### Why the credential change did not take effect

Re-running the probe produced a **byte-identical** `RET_ACCOUNT_DISABLED`. Checking the file
rather than assuming:

- `.env` mtime is `2026-10-13 15:42:30` — **unchanged** across both probe runs
- file size unchanged (1349 bytes)
- ambient environment contained no `BLACKBULL_FIX_*` variables

**The corrected credential has not landed in the file the code reads.** The value is 14
characters; a truncated SHA-256 fingerprint was recorded so a future run can confirm the value
*changed* without the password ever being displayed or stored.

### Bug found and fixed in the process

`scripts/fix_probe.py` loaded `.env` with `os.environ.setdefault`, which means **a stale exported
variable silently wins over `.env`**. That is precisely the failure mode that would mask a
corrected password and produce a baffling repeat of the same error. `.env` is now authoritative
and any override is reported by key name (never value).

### New verification item

- **V17 — symbol ids are broker-specific.** Obtain them via Security List Request rather than
  assuming `EURUSD`. Affects every market-data request and every order.

### Next step for the user

1. Confirm the value was **saved** to `D:\github\Forex-Trading-Bot\.env` (the mtime should change).
2. Confirm it is the **FIX API password** from cTrader → **Settings → FIX API**, not the account
   trading password.
3. If both are true and the error persists, the account itself is the suspect: check the demo
   account is active (not archived) in the client portal, and ask BlackBull support to confirm
   the account's **FIX entitlement**, quoting the exact string `RET_ACCOUNT_DISABLED`.

---

## D-022 — Error narrowed to credentials; price and trade have SEPARATE credential sets

**Date:** 2026-10-04
**Status:** Accepted. Supersedes the V15 diagnosis.

### The error progressed again, which is the useful part

`.env` **did** update this time (value 14 → 7 characters, fingerprint changed
`47540f915013` → `47ad7ecacc23`), and the server's answer changed with it:

| Run | Server reason | Meaning |
|---|---|---|
| 1 | `Username is required` | client malformed |
| 2 | `RET_ACCOUNT_DISABLED` (64) | credentials/state rejected |
| 3 | **`RET_INVALID_DATA`** | **wrong FIX API password / invalid credentials** |

`RET_INVALID_DATA` is a *credential* verdict, not an account-state one. The account is no longer
being reported as disabled — it is now actively validating the logon and rejecting the secret.

### Root cause candidate, from cTrader's own documentation

> *"You can find the FIX API credentials directly in the cTrader settings. Select the **Cog** icon
> in the bottom left and select **FIX API**... There are 2 types of connection, **price connection
> and trade connection, and each type has its own separate set of credentials**... Use the
> **Copy** button to copy the required credentials. Select **Change Password** to change the FIX
> API credentials password."*
> — `help.ctrader.com/fix/getting-credentials`

**Price and trade each have their own credential set.** A single shared password — which is all
our config supported until now — cannot express that. If the two sessions have different
passwords, one of them is guaranteed to fail no matter how correct the other is.

### Code change

`FixSessionConfig.from_env` now resolves **per-session settings first**, then falls back to the
shared value, for `PASSWORD`, `USERNAME` and `SENDER_COMP_ID`:

```
BLACKBULL_FIX_QUOTE_PASSWORD   overrides  BLACKBULL_FIX_PASSWORD   (for the price session)
BLACKBULL_FIX_TRADE_PASSWORD   overrides  BLACKBULL_FIX_PASSWORD   (for the trade session)
```

Six new tests cover the override precedence. Suite at **162 passing**.

### Secondary suspicion: the password may be truncated

The current value is only **7 characters**. Generated FIX API credentials are normally longer, so
a partial copy/paste is plausible. Worth re-copying with the **Copy** button rather than
retyping.

### Next steps for the user

1. cTrader → **cog** → **FIX API**. Use **Copy** *separately* for the **price** connection and the
   **trade** connection — they are distinct credential sets.
2. If the two passwords differ, set `BLACKBULL_FIX_QUOTE_PASSWORD` and
   `BLACKBULL_FIX_TRADE_PASSWORD` in `.env`. If identical, the shared `BLACKBULL_FIX_PASSWORD` is
   fine.
3. Check the password was not truncated (7 characters is short for a generated value).
4. Never paste any of them into chat.

---

## D-023 — Differential proves the password is likely correct; the ACCOUNT is disabled

**Date:** 2026-10-04
**Status:** Accepted (strong inference, not proof). **Reframes V15/V18 as an account-state problem.**

### The evidence

The password was reverted to the original 14-character value, and the server's answer reverted
with it:

| Password | Length | Fingerprint | Server reason |
|---|---|---|---|
| Original | 14 | `47540f915013` | **`RET_ACCOUNT_DISABLED`** |
| Changed | 7 | `47ad7ecacc23` | `RET_INVALID_DATA` |
| Original restored | 14 | `47540f915013` | **`RET_ACCOUNT_DISABLED`** |

**Two different secrets produced two different errors, reproducibly.** That is the whole argument:

> If a disabled account short-circuited the logon, *every* password would return
> `RET_ACCOUNT_DISABLED`. It does not — the 7-character value returned `RET_INVALID_DATA`. So the
> password is evaluated **before** the account state, and the credential is evidently being
> **accepted at authentication** and rejected afterwards at the **account-state** layer.

### Inference

- `RET_INVALID_DATA` = the password does not match at all.
- `RET_ACCOUNT_DISABLED` = **the password matched**, then the account was found disabled.

Therefore the original 14-character password is **most likely correct**, and the failure is an
**account-state** problem, not a credential one. Nothing further can be fixed in `.env`.

### Consequence — this is now a broker-side action

1. Check the demo account in the BlackBull client portal: is it **active**, or archived/expired?
   cTrader demo accounts commonly lapse through inactivity.
2. Ask BlackBull support to confirm the account's **FIX entitlement** is enabled, quoting the
   exact string `RET_ACCOUNT_DISABLED` and the account login.
3. If the account is stale, create a **fresh cTrader demo** and request FIX access for it — often
   faster than un-archiving.
4. V18 (per-session credentials) remains worth checking, but is no longer the leading suspect.

### Honest framing

This is a **differential inference**, not a vendor confirmation. It is strong because it is
reproducible and it explains why the two runs differ. It is not proof — BlackBull can settle it
in one message, which is now the fastest path.

### Impact on the build

**None.** This is entirely an account-side dependency with a support-ticket lead time. The FIX
adapter and Phase 2 are both independent of it (D-019 keeps the adapter behind `BrokerAdapter`).

---

## D-024 — Session ORDER is prescribed (TRADE first); implemented and ruled out as the cause

**Date:** 2026-10-04
**Status:** Accepted. Requirement captured; **not** the cause of the current failure.

### The requirement

Stated by the broker:

> Connect, send the Logon, and establish the session on **Port 5212 (TRADE) first**. Once the
> trade session status is active, initiate the connection to **Port 5211 (QUOTE)**.

Two distinct obligations:

1. **Order** — TRADE before QUOTE.
2. **Concurrency** — the TRADE session must remain *active* while QUOTE is brought up, not be
   closed in between.

### We were doing neither

`scripts/fix_probe.py` iterated `(QUOTE, TRADE)` — the reverse — and opened/closed one session at
a time, so the trade session was never held while QUOTE connected. Both were deviations.

### Fixed

- `CONNECT_ORDER = (TRADE, QUOTE)`; teardown iterates the reverse.
- `open_session()` connects and **leaves the session open**; TRADE is held while QUOTE comes up.

### Result: no change

| Attempt | Server reason |
|---|---|
| QUOTE first (previous behaviour) | `RET_ACCOUNT_DISABLED` |
| **TRADE first (prescribed)** | **`RET_ACCOUNT_DISABLED`** (both sessions) |

The error is identical either way, **including when TRADE is attempted first and in isolation**.
Ordering is therefore ruled out as the cause of the failure. This independently corroborates
**D-023**: the rejection is account-level, not sequencing-level.

### Why it still mattered to fix

The order is a genuine broker requirement, and getting it wrong is exactly the kind of thing that
produces an intermittent, hard-to-reproduce failure once a real session does come up. It belongs
in the adapter's connection sequence — **Phase 1b must bring TRADE up first and hold it before
opening QUOTE** — rather than being rediscovered later.

### Verification items

- **V19 — is the order a hard requirement or a recommendation?** It does not affect the current
  failure, so it cannot be confirmed either way until a session actually establishes. Worth asking
  the broker alongside the `RET_ACCOUNT_DISABLED` escalation.

---

## D-025 — Spotware's OWN Python library fails identically: the client is exonerated

**Date:** 2026-10-04
**Status:** Accepted. **Closes the "is our client at fault?" question definitively.** ctrader-fix
retained as a diagnostic oracle, **not** adopted as the implementation.

### The test

Installed `ctrader-fix` (Spotware's official Python FIX package) and ran it against the **same
credentials and the same endpoints** as our client. Three variants:

| Client | Session | `TargetCompID` | Server reason |
|---|---|---|---|
| ctrader-fix (Spotware) | TRADE | `CSERVER` | **`RET_ACCOUNT_DISABLED`** |
| ctrader-fix (Spotware) | TRADE | `cServer` | **`RET_ACCOUNT_DISABLED`** |
| ctrader-fix (Spotware) | QUOTE | `CSERVER` | **`RET_ACCOUNT_DISABLED`** |

The rejection is **identical to our own client's**, and the server's Logout is structurally
byte-identical:

```
8=FIX.4.4|9=114|35=5|34=1|49=CSERVER|50=TRADE|52=...|56=demo.blackbull.<login>|57=TRADE|58=RET_ACCOUNT_DISABLED|10=245
```

**The vendor's own library cannot log on either.** Whatever is wrong, it is not our code.

### Two questions closed

- **V12 fully closed.** Both `CSERVER` and `cServer` produce the identical rejection, so the
  casing is irrelevant to target-compid resolution — it was never the issue.
- **The client-side hypothesis is dead.** Combined with D-023 (the deliberately-wrong password
  returns a *different* error, `RET_INVALID_DATA`), every client-side explanation is now excluded.

### A defect in ctrader-fix worth knowing

It fails on first use: `ssl=True` raises
`NameError: name 'CertificateOptions' is not defined` from Twisted's endpoint parser, because
**ctrader-fix does not declare `pyOpenSSL` as a dependency**. Installing `pyopenssl` and
`service_identity` is required before it can connect over TLS at all. A library that cannot do an
SSL connection out of the box is a meaningful maturity signal.

### Decision: retained as an oracle, NOT adopted as the implementation

We *could* switch. On balance we should not:

| Consideration | Assessment |
|---|---|
| Solves the current blocker? | **No** — it fails identically. |
| Session management (our D-019 risk) | Real benefit — it handles sequences/heartbeats. |
| Architecture fit | Poor. It is Twisted/reactor-driven; spec §4 has our own orchestrator loop. Adopting it means either the reactor *is* the main loop or it runs in a thread. |
| Dependency weight | Twisted + attrs + automat + constantly + hyperlink + incremental + zope.interface, pinned to **Twisted 21.7.0 (2021)**. |
| Maintenance | Last commit Jan 2023. |
| Packaging | Undeclared `pyOpenSSL` dependency (above). |
| Contained? | Yes — the `BrokerAdapter` ABC (R-7.2) means this is a swap behind an interface, not a rewrite. |

**Kept as `scripts/fix_reference_probe.py`** — a diagnostic oracle. It is now the single most
valuable artefact for the escalation, because it lets the broker reproduce the failure with
Spotware's *own* client, removing any argument about our implementation.

### Escalation content, now complete

Send BlackBull:
1. The exact string **`RET_ACCOUNT_DISABLED`**.
2. The account login.
3. That **Spotware's own `ctrader-fix` library reproduces it identically** on both 5211 and 5212,
   with both `TargetCompID` casings.
4. That a **deliberately wrong password returns a different error** (`RET_INVALID_DATA`), so the
   credential is demonstrably being *accepted* and the account is what is refused.
5. The redacted Logon from `scripts/dump_logon.py`.

Points 3 and 4 together are unusually strong: they show the failure is independent of the client
*and* that authentication succeeds before the account check fails.

---

## D-026 — Broker confirmed: FIX is a retail exclusion. Pivot options assessed.

**Date:** 2026-10-04
**Status:** Accepted. **V16 answered by the broker.** Supersedes the FIX path for live use.

### The broker's answer

> *"FIX API access is not available to retail clients, including demo accounts. Therefore the
> `RET_ACCOUNT_DISABLED` response is consistent with this access restriction. We can also confirm
> that your demo account <login> is currently active."*
> — BlackBull Markets Customer Support

**This is a policy, not a toggle.** There is no setting to enable; the entitlement is simply not
offered to retail. The account is active.

### What this validates

- **D-023's inference was correct in structure**: authentication succeeded and the *account* was
  refused. The reason is entitlement, not the credential.
- **The escalation approach was right.** Leading with evidence (the vendor library reproduces it; a
  wrong password returns a different error) produced a specific, authoritative answer on the first
  attempt instead of a "please check your integration" bounce.
- **D-018 earned its keep.** BlackBull's own copy said *"institutional account holders"*, which is
  why the question was framed as "is it available at all" rather than "turn on the toggle". The
  marketing language was the accurate signal; Spotware's "free to every cTrader account holder" is
  Spotware's policy, not the broker's.

### Pivot options

| Option | Access model | Assessment |
|---|---|---|
| **A. cTrader Open API** (BlackBull) | **User-authorized OAuth** — any cTID holder registers an app; the app acts as the user. Not broker-provisioned. | **Best candidate.** Materially different from FIX: Spotware documents it as *"available for anyone registered with a cTrader-affiliated broker"*. Trading operations match standard cTrader accounts. **Unverified for BlackBull — must be tested, not assumed.** |
| **B. Change broker (e.g. IG)** | IG publishes a **retail** REST + streaming API via `labs.ig.com`, with third-party Python clients. IG Australia serves NZ under an FMA DI licence. | **Strong fallback.** A REST API is a far lighter integration than FIX or protobuf-over-TLS, and it is documented as retail-available. |
| **C. MT5 with algo enabled** | Broker-dependent | Rejected: MT5's Python API is Windows-only, which breaks the **$0-hosting** decision (D-007) and forces a paid Windows VPS. |

### Recommendation

**Test option A first, but verify access before building** — the D-018 lesson, applied.

1. **Ask BlackBull the direct question** (one email, same shape as the FIX escalation): *is cTrader
   Open API available to retail clients on a demo account?* Cheap, and decisive.
2. **In parallel, establish whether the OAuth path is even available**: register an application at
   the cTrader Open API portal and see whether a BlackBull account can authorise it. If the app
   authorises and returns account data, the question is answered empirically.
3. **If A is refused, switch to B (IG)** rather than trying to force A.

### Architecture impact

Small, and this is the `BrokerAdapter` ABC (R-7.2) doing exactly what it was built for:

- `core/contracts.py`, `data/*`, and the 162-test suite **carry over unchanged** — none of it is
  protocol-specific.
- A new adapter replaces `fix_session.py` in the live path.
- **Honest accounting:** the FIX protocol and session layers (~600 lines, 60 tests) become unused
  for live trading. That is real sunk cost. It is *contained* sunk cost — the cost of the pivot is
  one adapter, not a rewrite — but it is not zero, and it should not be described as free.
- `fix_protocol.py` / `fix_session.py` are retained: they are correct, tested, and become valuable
  again if a FIX-capable account is ever obtained.

### Open verification items

- **V20 — is cTrader Open API available to BlackBull retail clients?** ← the decisive question.
- **V21 — does the Open API OAuth flow accept a BlackBull demo account?** Testable directly.
- **V22 — if the pivot is to IG: does IG Australia open accounts for NZ residents, and is the API
  enabled by default or on request?**

---

## D-027 — Transport: hand-rolled JSON, **not** Spotware's OpenApiPy SDK

**Date:** 2026-10-04
**Status:** Accepted (user chose option B from D-026's assessment).

### Decision

The cTrader Open API client is **hand-rolled JSON over TLS on port 5036**. No official SDK, no
Twisted, no protobuf.

### Why — measured, not asserted

`ctrader-open-api` 0.9.2 (the PyPI name for `spotware/OpenApiPy`) declares **five exact-version
pins**:

```
Twisted     ==24.3.0
inputimeout ==1.0.4
protobuf    ==3.20.1      <- 2022-era
pyOpenSSL   ==24.1.0      <- conflicts with a modern cryptography
requests    ==2.32.3
```

Installing it in the bot's venv was observed to:

- downgrade `protobuf` **7.36.2 → 3.20.1**
- downgrade `pyOpenSSL` **26.4.0 → 24.1.0**, which **broke `service_identity`**
  (`cannot import name 'asn1' from 'cryptography.hazmat'`) and thereby degraded Twisted's TLS
  hostname verification
- pull Twisted in as the event loop, conflicting with the orchestrator design in spec §4

Our message volume is **H4/D1** — protobuf's compactness buys us nothing — and the entire Open API
surface we need is about a dozen message types. That does not justify dragging the stack back four
years.

### What was built

`broker/openapi_protocol.py` — the protocol layer, fully unit-tested (**40 tests**):

- **Framing-agnostic.** JSON-over-TCP framing is **not documented**, so both candidates are
  supported: `length` (4-byte big-endian prefix — what the SDK's own `TcpProtocol` uses, since it
  subclasses Twisted's `Int32StringReceiver`) and `newline`. The default is `length` on that
  evidence, but it is a parameter, not an assumption. `scripts/openapi_probe.py` settles it
  empirically before we rely on either.
- **`MessageFramer`** buffers socket bytes and yields complete messages. A socket read is not a
  message boundary; getting that wrong produces a client that "randomly" misses responses. Tested
  with messages split across chunks, byte-at-a-time delivery, several messages per read, and
  malformed frames counted rather than raised.
- **Payload types read from the SDK's own generated classes** rather than transcribed from docs, so
  they are exact (2100/2101/2102/2103/2142/2149/2150, heartbeat 51).
- **`redact()`** masks `clientSecret`, `accessToken`, `refreshToken`, `password`, `code`
  recursively — the only sanctioned way to render a message for output.

### What the SDK is still good for

Kept installed as an **oracle for message definitions** — the same role `ctrader-fix` plays for
FIX. Its generated classes are the authoritative source for payload types and field names; its
Twisted transport is not used.

### Consequences

- **No new runtime dependencies** for the Open API path. `pyproject.toml`'s `diag` extra keeps the
  SDKs out of the trading path.
- The event loop stays ours, consistent with spec §4.
- The venv damage was **repaired** (`pyOpenSSL` 26.4.0, `service_identity` working, cryptography
  50.0.2) and the suite re-verified at 202 passing.
- **Framing remains unverified** until a live connection is possible — that is the first thing the
  probe will settle.

---

## D-028 — ✅ V20/V21 ANSWERED: the cTrader Open API WORKS. Pivot approved.

**Date:** 2026-10-04
**Status:** Accepted. **The pivot is viable.** FIX is dead for retail; the Open API is not.

### The result

`scripts/openapi_probe.py` authenticated the application and returned the account list:

```json
{"payloadType": 2150, "payload": {
    "ctidTraderAccount": [{
        "brokerTitleShort": "BlackBull Markets",
        "ctidTraderAccountId": <id>,
        "isLive": false,
        "traderLogin": <login>
    }],
    "permissionScope": 1
}}
```

**Reproducible, on both runs.** The account is the BlackBull demo, `isLive: false`. This is the
access FIX refused (D-026) and the Open API grants — because the access model is different:
**user-authorised OAuth via a cTID**, not a broker-provisioned entitlement.

Both endpoints were reached with **TLS 1.3**.

> Account ids are deliberately not committed here. The adapter discovers
> `ctidTraderAccountId` from this account-list response at runtime, which is the correct design
> anyway — it is not a constant to hardcode.

### Framing settled empirically — and it matched NEITHER documented candidate

The cTrader docs do not state the JSON-over-TCP framing. Both plausible options were implemented
and tested, and **both were wrong**:

| Candidate | Evidence against |
|---|---|
| `length` (4-byte prefix — what the SDK uses for *protobuf* on 5035) | Decoded a length of **2,065,854,561**; the first byte was `0x7B` = `{` |
| `newline` | A 73-byte reply contained **no LF and no CR** |
| **`raw`** — concatenated JSON, no delimiter | ✅ **The actual behaviour.** Objects are framed by parsing them |

`Framing.RAW` is now the default, with `raw_decode` doing whitespace-tolerant framing. The
framing-agnostic design is what made this a ten-minute discovery instead of a guessing game — the
probe *said* "the framing assumption is probably wrong" both times rather than hanging.

### A bug this surfaced

A complete-but-non-object JSON value (e.g. a stray array) consumed itself and returned `None`,
which the parse loop read as "need more bytes" — so it **stalled and silently delayed every
message behind it**. Fixed with an explicit `_SKIP` sentinel that separates "skip this and keep
parsing" from "wait for more data". A test pins it.

### The redaction layer earned its place

The account-list response **echoes the access token back**. Without `redact()`, that token would
have been printed to the terminal and into this transcript on every run. It came out as `***`.
The same protection applies to `clientSecret`.

### Consequence: GO

1. **Build the Open API adapter.** `broker/openapi_protocol.py` (234 tests total) and
   `broker/openapi_auth.py` are done; next is the session/client layer and `BrokerAdapter`.
2. **`permissionScope: 1` is view-only.** The Playground token was issued with the `accounts`
   scope. **Trading operations will need the `trading` scope** — a re-issue, not a code change.
   Tracked as **V23**.
3. **V22 (pivot to IG) is no longer needed.** Kept on file in case Open API access is withdrawn.
4. The FIX layers (`fix_protocol.py`, `fix_session.py`, ~600 lines, 60 tests) are now definitively
   unused for live trading. Retained: correct, tested, and only valuable again with a FIX-capable
   account.

### New verification items

- **V23 — obtain a `trading`-scope token** before any order placement. `accounts` is view-only.
- **V24 — confirm the demo account is enabled for trading** (not just viewable) once scope is
  upgraded.

---

## D-029 — V7 answered; scope is **demo-only** (no live money). Phase 6 reframed.

**Date:** 2026-10-04
**Status:** Accepted. **V7 answered by the user.** Two consequences and one open question.

### V7 — minimum lot size is **0.01**

Confirmed by the user from BlackBull. **The D-013 capital plan stands unchanged**: the 0.01-lot
arithmetic (paper NZD 1,700 → H4 only; live NZD 3,400 → H4 + D1) is valid. This was the last
outstanding item that could have invalidated a locked decision, and it did not.

### Scope: demo account only — **no live money at this point**

Consequences, in order of importance:

1. **The tax ruling (D-012.1) is DEFERRED, not dropped.** There is no taxable event on a demo
   account and no real money to declare. It becomes necessary the moment a funded account is
   opened — and forex is caught by the financial arrangements rules *regardless of intent*, so it
   must be done before real money, not after. Revisit then; not a blocker now.
2. **V11 (confirm `blackbull.com` + FSP403326) is deferred until a deposit is contemplated.** The
   FMA clone warning matters when money moves. **Do not skip it on that day** — it is exactly the
   check that stops a wire going to an impostor.
3. **V13 / V22 / V24 deferred**: all concerned with live-account behaviour.
4. **D-013's figures remain the SIZING BASIS even on demo.** The demo must mirror the eventual
   live size (NZD 1,700 → 3,400), or the soak test proves nothing about live viability. A demo
   account funded with an arbitrary balance would produce position sizes that transfer to nothing.
5. **V23 (trading-scope token) RISES in priority** — see the reframe below.

### Open question: what *is* Phase 6 now?

The spec's Phase 6 is "paper trading" — our own `PaperBrokerAdapter` simulating fills against live
data. But a **broker demo account** is available, which is a different and arguably better thing.

| Option | What it exercises | What it cannot |
|---|---|---|
| **A. Our own simulated fills** (as specced) | Strategy → risk → state pipeline; fully controllable and offline | **Not the real order path.** No submission, fills, partial fills, rejects, or reconnect behaviour |
| **B. Trade the broker's demo account** | The **entire** pipeline end-to-end through the real API — order submission, fills, error handling, session recovery | Demo fills are typically **idealised** (no slippage, no requotes), so results **overstate live performance** |

**Recommendation: B, with A retained.** Trading the demo exercises the parts most likely to break
in production — the order path — which simulation cannot test at all. `PaperBrokerAdapter` stays
for offline work and backtesting.

**The caveat is not optional.** Because demo fills are kind, the Phase 3 cost model must still
assume pessimistic slippage and spread, and **the go/no-go for live money must not rest on demo
results looking good.** Demo proves the plumbing works; it does not prove the strategy is
profitable.

### New verification items

- **V25 — what is the demo account's balance?** Needed to confirm it can mirror the D-013 sizing
  basis. Read it via the account/trader info request as part of the client layer.
- **V26 — does the demo server model slippage or requotes at all?** If it fills perfectly at
  quoted price, every demo P&L figure needs that discount stated alongside it.

---

## D-030 — Phase 6 = **trade the broker's demo account** (option B), user-confirmed

**Date:** 2026-10-04
**Status:** Accepted. Also confirms the OAuth redirect URI is registered and matches.

### Decision

**Phase 6 trades the BlackBull demo account through the real Open API**, rather than using a
locally simulated broker.

`PaperBrokerAdapter` is **retained** for offline work — backtesting, CI, and development without
a session — but it is no longer the Phase 6 mechanism.

### Redirect URI — verified matching

Registered in the portal as **`http://127.0.0.1:8080/callback`**, and `.env` carries the identical
string. Confirmed by reading `.env`:

```
scheme: http | host: 127.0.0.1 | port: 8080 | path: /callback
```

Exact match matters: a `localhost`/`127.0.0.1` difference or a trailing slash is the most common
cause of a redirect failure, and it presents as a generic OAuth error rather than naming the
mismatch.

### Consequences

1. **V23 (trading-scope token) is now REQUIRED, not optional.** Phase 6 places real orders — on a
   demo account, but through the live API. The current token is `permissionScope: 1` = view-only.
2. **The order path becomes testable in Phase 1/2 terms far earlier.** Order submission, fills,
   partial fills, rejects and session recovery can all be exercised as soon as the adapter exists
   — that is the main benefit and the reason B was chosen.
3. **Demo P&L does NOT demonstrate profitability.** Demo servers typically fill at the quoted
   price with no slippage or requotes. Every demo result must carry that caveat, and the Phase 3
   cost model must still assume pessimistic slippage. **A green demo equity curve is evidence the
   plumbing works, not that the strategy makes money.**
4. **G-6 is restated** for demo trading: ≥ 100 executed demo trades **and** ≥ 3 months, with the
   idealised-fill caveat recorded alongside the results.
5. **The demo balance must mirror the D-013 sizing basis** (V25), or the position sizes exercised
   in Phase 6 transfer to nothing.

### Payload types needed (read from the SDK's generated classes)

Captured for the client layer: app auth 2100/2101, account auth 2102/2103, trader info
2121/2122 (+ update event 2123), symbols list 2114/2115, symbol by id 2116/2117, subscribe spots
2127/2128 (+ spot event 2131), trendbars 2137/2138, new order 2106, execution event 2126,
order error event 2132, positions/deals 2183-2188, amend 2110, close 2111, cancel 2108,
error 2142.

---

## D-031 — Open API client layer built; **G-1 satisfied**; a serious framing bug found and fixed

**Date:** 2026-10-04
**Status:** Accepted. **V7, V17 and V25 answered.** G-1's live-data requirement met.

### The result

`scripts/openapi_read.py` runs green end to end against the live demo: session established,
account read, 2714 symbols listed, symbol ids resolved, and **199 real H4 candles** pulled from
the broker and decoded into domain `Candle` objects.

**This closes G-1's "live + historical data pulled reliably from the chosen broker"** — the data
now comes from the real broker through the real API, not from the free Yahoo feed.

### V7 — machine-confirmed, independently of the broker's word

The symbol-by-id record carries the volume limits:

```
lotSize = 10,000,000      minVolume = 100,000      ->  0.01 lots
```

cTrader expresses volume in 1/100 base units, so `lotSize` is 100,000 units × 100 and
`minVolume / lotSize` = **0.01**. The user's answer is now verified from the API itself, which is
a stronger footing than a support message.

### V17 — symbol ids are broker-specific (as feared)

Resolved by Security List Request. Notably the names carry **no suffix** on BlackBull, so a naive
`symbolName == "EURUSD"` match works here — but the ids are not sequential or alphabetical
(EURJPY=3 but USDJPY=4), so they must be looked up, never inferred. Ids are deliberately not
committed: they are discoverable at runtime, which is the correct design.

### V25 — the demo account

| Field | Value |
|---|---|
| balance | 199606 with `moneyDigits=2` → **NZD 1,996.06** |
| leverage | `leverageInCents=2000` → **1:20** |
| deposit asset | id 11 |

Balance scaling is `10 ** moneyDigits`, **not** a hardcoded `/100`. The account is close enough to
the D-013 paper basis (NZD 1,700) to exercise realistic position sizes, and 1:20 leverage is well
inside the ≤30:1 assumption (D-014).

### A serious framing bug, found and fixed

**Symptom:** a 2714-symbol response left exactly **3 stray bytes** in the framer buffer, after
which *every* subsequent request timed out — silently, with no error.

**Cause:** `_take_raw` computed the consumed offset from `raw_decode`, which returns a
**character** offset, but deleted that many **bytes** from the buffer. Any non-ASCII character
(multi-byte in UTF-8) makes the two diverge. The symbol list contains many such names.

**Proof, on the same message:** old formula consumed **65** vs **68** actual bytes — leaving
exactly the 3 stray bytes observed. Same number, same symptom.

**Fix:** convert the character offset to a byte offset before deleting. Three regression tests,
including one that *guards the guard* (asserting the test envelope is genuinely multi-byte, since
`encode_message` uses `ensure_ascii=True` and would otherwise make the test vacuous).

### Two more live-only findings

1. **`fromTimestamp: 0` is not served.** An epoch-0 window never returns. A lookback window is now
   derived from `period × count`.
2. **Large trendbar requests are PAGED.** The server replies with `hasMore: true` and part of the
   range; the remainder needs `toTimestamp` walked back to the oldest bar received. Ignoring
   `hasMore` returns a *partial* series that looks like a data gap.

### New verification item

- **V27 — H4 bar alignment differs between sources.** cTrader's H4 bars land on
  **01:00 / 05:00 / 09:00 / 13:00 / 17:00 / 21:00 UTC**, not on the 00:00-aligned grid our Yahoo
  resampling produces. **Backtest/live parity depends on aligning these**, and a silent offset
  would make a backtested edge unverifiable in live. The Phase 3 backtester must pin a single
  alignment convention.

---

## D-032 — `OpenApiAdapter` built; **G-1 CLOSED**; a serious latency bug found

**Date:** 2026-10-04
**Status:** Accepted. **G-1's adapter requirement met.** 305 tests passing.

### The result

`scripts/adapter_smoke.py` — a **broker-agnostic** contract test, reusable for any adapter —
passes every check against the live broker:

| Area | Result |
|---|---|
| Interface | is a `BrokerAdapter`, has a name |
| Connection | `connect()`, `is_connected()`, `health().is_usable` |
| Account | **balance 1996.06 NZD**, equity, margin 0.00, free margin, margin level |
| Symbol info | all 6 pairs resolved; **`min_lot` 0.01 on every pair**, step 0.01, contract 100,000 |
| Per-symbol correctness | USD-quoted digits 5 / pip 0.0001; JPY-cross digits 3 / pip 0.01; **EURJPY max_lot 100 vs 150 elsewhere** |
| Historical data | H4 99 bars and D1 99 bars, time-ordered, OHLC coherent |
| Positions / reconciliation | 0 open, clean |

The per-symbol variation (EURJPY's lower `max_lot`) is read from the API rather than assumed —
exactly what the adapter is supposed to do.

### A serious latency bug, found by timing rather than by failing

The first smoke run hung. Timing each step showed *every* request taking **exactly 15.02s**:

```
authenticate()  45.01s   (3 x 15s)
get_symbols()   15.02s
get_trader()    15.01s
```

**Cause:** `receive()` was handed the entire remaining budget as the *socket* timeout. A real
socket **blocks** when idle, so after the response arrived it sat there until the full 15 seconds
expired. Every request cost 15s and the pipeline would have taken minutes per cycle.

**Fix:** wait the full timeout only for the *first* byte, then a short idle period (0.25s) once
data has started — which still reassembles a message split across packets.

**After:** 0.5–1.9s per call; the whole connect sequence went from ~135s to ~9s.

**Why the unit tests missed it:** the fake socket raised `socket.timeout` immediately when empty,
so `receive` returned fast and the blocking behaviour never occurred. The fake now models real
socket semantics (`block_after_drain`), and a test asserts a response does not wait out the
timeout. **The lesson generalises: a fake that is kinder than reality hides real bugs.**

### A design flaw fixed in the same pass

`connect()` originally fetched full symbol records for **all 2714 symbols in batches of 100** —
28 round trips for data needed by six pairs, which is what made the smoke test appear to hang.
Now: one request for the symbol *index*, and full records loaded **lazily** per symbol (or
pre-warmed in a single batched call for a known universe).

### Order placement remains unexercised

`submit_order` / `modify_position` / `close_position` are implemented and unit-tested against a
fake client, but **cannot be run live** — the current token is `permissionScope: 1` (view-only),
so **V23 (trading scope) is the gate** before the order path is proven.

---

## D-033 — Phase 2 complete: **G-2 PASSED**

**Date:** 2026-10-04
**Status:** Accepted. Phase 2 closed. 395 tests passing.

### Deliverables

| Component | Purpose |
|---|---|
| `strategies/indicators.py` | SMA, EMA, true range, Wilder ATR, Bollinger, RSI, stdev — pure functions |
| `strategies/base.py` | The `Strategy` ABC + a minimal `StrategyContext` |
| `strategies/registry.py` | Module-path discovery (R-8.3) + config-driven construction |
| `strategies/ma_crossover.py` | Reference 1: trend following, ATR-scaled SL/TP |
| `strategies/bollinger_meanrev.py` | Reference 2: mean reversion, ATR-scaled SL/TP |
| `strategies/ml_stub.py` | Reference 3: proves the interface takes a non-technical strategy |
| `strategies/signal_log.py` | JSON-lines signal record + run summary |
| `scripts/run_strategies.py` | Phase 2 runner — signal generation only, **no execution** |

### The gate, passed against live broker data

```
6 symbols x 999 bars of real candles from BlackBull
18 strategy instances
6229 signals;  0 signals missing SL or TP
by strategy: ma_crossover=226, bollinger_meanrev=711, ml_stub=5292
by direction: long=3111, short=3118
```

### G-2 is enforced *structurally*, not merely checked

The `Signal` contract refuses to construct a directional signal without `suggested_sl`
and `suggested_tp`. So a strategy **cannot** emit one — the failure mode that produced a
bot which ran happily and never traded in the prior project is now unreachable rather
than merely detected.

The `SignalLog` still carries its own check as defence in depth; the test for it has to
*forge* a signal by bypassing the frozen dataclass, because the honest path is closed.

### Two observations worth keeping

- **`ma_crossover` emitted 226 signals across 6 symbols × 999 bars** — low turnover,
  which is exactly the cost-robustness property the research predicted for a slow
  trend signal on H4. Compare `ml_stub`'s 5,292: a signal on nearly every bar.
- **The stub's volume is the point.** It fires constantly because it has no edge — it is
  a plumbing test, not a strategy. Its 5,292 signals are a useful illustration of what
  "no filter, no edge" looks like in signal counts, and a reminder that signal volume
  must never be mistaken for opportunity.

### Bugs found by the tests

1. **`SignalLog.read_back()` raised on a closed handle** — the runner closes the log and
   *then* verifies its own output, which is exactly the sequence a self-checking run uses.
2. **The ML stub's default model emitted nothing.** It returned a raw return difference
   (~0.001) which almost always fell under `min_confidence` (0.1). A stub that never
   fires proves nothing about the interface it exists to exercise; the score is now
   scaled.

### Not in scope, deliberately

No execution, no risk decisions, no position management. Strategies propose; the risk
manager (Phase 5) disposes. Nothing can place an order until that layer exists.

---

## D-034 — The canonical bar grid: **17:00 America/New_York**

**Date:** 2026-10-04
**Status:** Accepted. Resolves **V27**. 442 tests passing.

### The problem, measured

Our H4 resampling floored on UTC midnight (pandas' default). Against the broker's own
bars, that grid agreed on **0 of 999** bars:

| Anchor | Bars overlapping the broker's |
|---|---|
| UTC 00:00 floor (previous code) | **0 / 999 — 0.0%** |
| 17:00 New York (now) | **788 / 999 — 78.9%** |

Not an offset. Every single bar sat on a boundary the broker never uses.

### What the broker actually does

The D1 bar opens at 21:00 UTC in some months and 22:00 UTC in others, and the changeovers
are **US DST dates**:

```
2023-03-12 -> UTC+3    2023-11-05 -> UTC+2
2024-03-10 -> UTC+3    2024-11-03 -> UTC+2
2025-03-09 -> UTC+3    2025-11-02 -> UTC+2
2026-03-08 -> UTC+3
```

21:00 UTC in EDT and 22:00 UTC in EST are both **17:00 New York** — the 5pm FX rollover.
H4 boundaries on that grid are 17/21/01/05/09/13 New York, giving 01,05,09,13,17,21 UTC
in summer and 02,06,10,14,18,22 in winter: exactly the two hour-sets in the histogram.

**This is why a fixed offset cannot work.** It is not "UTC with an offset"; the anchor
moves twice a year, so the grid is defined in New York **wall-clock** terms and resolved
through ``zoneinfo``. The tz database then handles future rule changes for free.

### Implementation

- ``core/bar_grid.py`` — ``bar_open``, ``is_on_grid``, ``next_bar_open``, ``grid_stamps``,
  ``trading_day``. One anchor, declared once, imported everywhere.
- ``data/feed.py`` — ``resample_ohlcv(frame, timeframe)`` buckets onto that grid. The
  plain-rule path survives as an explicit opt-in (``rule=``), never a default.

### The rule that generalises

> **Resample only from finer granularity, onto an explicitly anchored grid.**

Hourly UTC bars tile exactly into a 21:00-UTC H4 bar (21, 22, 23, 00), so bucketing is
lossless. Nothing was *wrong* with the old resampling in isolation — the anchor was
simply never a decision.

### Consequences callers must respect

- **An H4 bar crosses the UTC calendar day.** The 21:00 UTC bar runs to 01:00 UTC. A
  bar's UTC date does not identify its trading day; ``trading_day()`` exists for that.
- **The weekend gap is 52h** (Fri 17:00 UTC -> Sun 21:00 UTC in summer), and changes
  length on DST weekends. Gap checks must use the grid, not a tolerance.

### Verification

``scripts/check_bar_alignment.py`` is the guard, and it is now a pass/fail check rather
than a diagnostic. It reports **``off our grid``** for the broker's own series — currently
**0 of 999 H4 and 0 of 999 D1 bars** for every symbol — plus grid overlap against a
third-party resample. It exits non-zero below 60%.

---

## D-035 — Trendbar prices: a silent **100x error on every JPY pair**

**Date:** 2026-10-04
**Status:** Fixed. Found by D-034's parity check — indirectly, and that is the point.

### The bug

``trendbars_to_candles`` divided trendbar prices by ``10 ** digits``. cTrader scales
trendbar prices by a **fixed 100000 for every symbol**:

```
EURUSD  digits=5  raw low 111880    /100000 = 1.1188    correct
USDJPY  digits=3  raw low 15791900  /1000   = 15791.9   WRONG by 100x
                                    /100000 = 157.919   correct
```

It survived because **every 5-digit pair has ``digits == 5``**, so ``10 ** digits`` and
100000 agree there. Only the 3-digit JPY pairs exposed it — and a price of 15815.0 is a
perfectly plausible-looking number.

### Why it went unnoticed for so long

The adapter smoke test passed, and reported "6/6 symbols, digits/pip correct per pair,
OHLC ordered and coherent". All of that was true. **Coherence is not correctness.** A
100x scale error produces internally consistent bars, valid OHLC ordering, and sensible
stop distances relative to each other — it only fails against an external reference.

The module docstring had *already warned* about exactly this failure mode ("using one
divisor everywhere produces prices that are wrong by orders of magnitude while still
looking plausible"). A docstring is not a check.

It was caught because the bar-grid work compared our prices against the broker's and
printed ``diff=15762.77`` for USDJPY — a number no JPY price can produce.

### The fix

- ``TRENDBAR_PRICE_SCALE = 100_000`` in ``broker/openapi_client.py``, with the measured
  values in the comment. Order prices (``stopLoss``, ``price``) **do** use ``10 ** digits``
  and are untouched — two message types, two scalings, deliberately not unified.
- ``tests/test_trendbar_scaling.py`` pins the exact wire values from the live demo and
  asserts the invariant ``digits`` must not affect trendbar scaling.
- An existing test that asserted the **wrong** behaviour (3 digits -> /1000) was
  rewritten. It had encoded the bug while appearing to cover it: a test that agrees with
  the implementation proves nothing unless its expectation comes from outside it.

### Result

USDJPY close difference against the broker: **15762.771 -> 0.00300** (0.3 pips, in line
with cross-feed differences).

### The durable lesson

**A self-consistent system cannot detect its own scale errors.** They are only visible
against a second, independent source. This is the same shape as the SL/TP gate in D-033
and the grid in D-034: the failure was never that the code crashed — it was that it
produced output that looked right.

---

## D-036 — Cost model built; **V10 answered by measurement**, not by a swap table

**Date:** 2026-10-04
**Status:** Accepted; account type still to be chosen (OD-5). 489 tests passing.

### V10 is answered, and better than expected

V10 assumed we would need to *find* swap tables. We do not — the broker's own symbol
record carries the entire cost model. Measured on all six pairs:

| Pair | digits | pipPos | commType | commission/lot/side | swapLong | swapShort | ×3 day |
|---|---|---|---|---|---|---|---|
| EURUSD | 5 | 4 | 2 (USD/lot) | **$2.50** | −0.71 | +0.16 | WED |
| GBPUSD | 5 | 4 | 1 (USD/mil) | $0.00 | −0.39 | −0.24 | WED |
| USDJPY | 3 | 2 | 1 | $0.00 | +0.71 | −1.63 | WED |
| AUDUSD | 5 | 4 | 1 | $0.00 | −0.05 | −0.29 | WED |
| USDCAD | 5 | 4 | 1 | $0.00 | +0.32 | −1.07 | WED |
| EURJPY | 3 | 2 | 1 | $0.00 | +0.26 | −1.13 | WED |

Field semantics come from the **cTrader Open API model-messages reference**, not inference:

- `ProtoOADayOfWeek`: NONE=0, MONDAY=1, … **WEDNESDAY=3**, … SUNDAY=7
- `ProtoOASwapCalculationType`: **PIPS=0**, PERCENTAGE=1, POINTS=2
- `ProtoOACommissionType`: USD_PER_MILLION_USD=1, **USD_PER_LOT=2**, PERCENTAGE_OF_VALUE=3, QUOTE_CCY_PER_LOT=4
- `preciseTradingCommissionRate` is ×10⁸ for non-percentage types, ×10⁵ for percentage

**`swapRollover3Days = 3` on every pair = Wednesday.** R-4.1's triple-swap Wednesday is
now a measured property of the account, not an assumption.

### Independent confirmation of D-034

The symbol record also carries `scheduleTimeZone = America/New_York` with
`startSecond = 61200` = **17:00**. That is the broker's own declared session boundary —
exactly the anchor D-034 derived from bar timestamps alone. Two independent sources, one
answer.

### A currency bug caught before it ran

`measurementUnits` is the **base** currency (EUR for EURUSD, USD for USDJPY), not the
quote. The first version of `SymbolCosts` read it as the quote, which would have
denominated every EURUSD cost in EUR. Both readings are internally consistent, so nothing
would have crashed.

The rule already existed in the adapter (read the quote from the pair name) and the new
code duplicated it *and got it wrong*. Fixed by extracting `core/pairs.split_pair` and
using it in **both**, with `from_symbol_record` now cross-checking the pair name against
`measurementUnits` and refusing to guess when they disagree.

### The account-type question (OD-5) — needs a decision

The demo's commission configuration matches **no published BlackBull account**:

- **ECN Standard** (published): spreads from 0.8 pips, **no commission** on FX
- **ECN Prime** (published): raw spreads, **US$3.00 per lot per side**
- **Demo measured**: EURUSD at **$2.50/lot/side**, and the other **five pairs at zero**

Five zero-commission FX pairs is not a product anyone sells. The demo's record looks
**partially configured**. Since demo ≠ live also applies to swap (V10's own warning), the
demo's cost figures cannot be used to support an edge claim.

Consequently `CostModel` **has no default preset**. Four are provided —
`ecn_standard`, `ecn_prime`, `prime_plus`, `demo_measured` — and one must be named
explicitly, because the choice moves break-even win rate from 52.5% to 55.5% (spec §2.4).

### R-4.2 re-quantified with our own rates

R-4.2 cites swap at roughly **8×** a trade's spread+commission on a cited carry-negative
EURUSD hold. With our measured rates the same 5-night hold (including a tripled Wednesday)
comes out at **≈7.1×**:

```
spread      0.2 pips x 10 USD x 1 lot      =  2.00 USD  ->  3.40 NZD
commission  2.50 USD/lot/side x 2 sides    =  5.00 USD  ->  8.50 NZD
swap       -0.71 pips x 10 USD x 7 nights  = -49.70 USD -> -84.49 NZD
                                                     ratio = 7.10x
```

Direction confirmed, magnitude close to the citation — but it is **broker- and
account-specific** and is asserted as such rather than quoted as universal.

### Spreads are assumptions and are labelled as such

No spread value is measured yet; they come from BlackBull's published "spreads from"
figures and third-party measurements of typical conditions. They are named, overridable,
and the backtest reports which set it used. Calibrating them against the broker's live
spot feed is **V29**.

---

## D-037 — OD-5 decided; broker bar history fetched (**B**); cache provenance fixed

**Date:** 2026-10-04
**Status:** Accepted. 502 tests passing.

### OD-5 — no headline account default

The user's account type is **undecided**, and the demo's own configuration matches no
published BlackBull schedule. Therefore the backtester **runs ECN Standard and ECN Prime
side by side and reports both**, with no headline figure. Break-even win rate differs
between them by 3 percentage points (52.5% vs 55.5%, spec §2.4), so picking one silently
would be picking the answer.

### B — the broker's own bars are now the backtest source

`scripts/fetch_broker_history.py` pulls trendbars into the local cache. Measured depth:

| | bars | span |
|---|---|---|
| H4 | 8,492–8,508 per pair | 2021-04-16 → 2026-10-16 (~5.5y, server cap) |
| D1 | 6,018–6,061 per pair | 2005-01-01 → 2026-10-14 (floor applied) |

**Off-grid: 0 on every series** — so backtest/live grid parity (D-034) is now
**structural** rather than merely checked: there is no resampling step in the loop.

The D1 archive reaches back to **1989**, which is a trap. Nothing before the euro's
introduction in 1999 is a real traded EURUSD rate, so a `--since` floor defaults to
2005-01-01. A judgement call, recorded rather than silently truncated.

### The cache was mixing two bar grids

First B run reported `written 6061, cached 7326` for EURUSD D1. The extra **1,265 bars
were old Yahoo D1 bars at 23:00 UTC**, coexisting with the broker's at 21:00/22:00 because
the key was `(symbol, timeframe, ts)` and **the timestamps differ**. `read()` merged them
into one series carrying two different bar grids.

Off-grid count confirmed it exactly: **1,265** — the same number.

Fixed by adding a `source` column with the key `(symbol, timeframe, source, ts)`, defaulting
reads to `broker`. A migration rebuilds pre-`source` tables, attributing existing rows to
`legacy-unattributed` — **preserved but never returned by a default read**, so
contaminated data cannot reach a backtest. 14 tests cover the behaviour and the migration.

### Two kinds of "unexpected gap", only one of which is a fault

The integrity checker flagged ~20 unexpected gaps per series. They are not one thing:

- **Market holidays.** D1's cluster on 25–26 Dec, 1 Jan and Thanksgiving. The checker has
  no holiday calendar, so these are *expected* in reality and misreported as faults.
- **A genuine archive hole.** H4 has an identical gap on **all six pairs**:

  ```
  2023-04-04 21:00 -> 2023-04-18 05:00   (79 bars, 13 days)
  ```

  Identical to the minute across EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD and EURJPY. Six
  currency pairs do not stop trading for 13 days at the same instant — this is a
  **server-side archive gap**, not a market closure. GBPUSD has a second one
  (2023-04-25 → 2023-05-08, 76 bars).

**Consequence for Phase 4:** the validator MUST treat these windows as hard boundaries —
no position may span one, and no walk-forward split may cross one. A trade held across a
79-bar hole would be scored against a 13-day price jump that never happened.

Opened as **V30** (enumerate the archive gaps) and **V31** (holiday calendar for the
integrity checker, so real holiday gaps stop being reported as faults).

---

## D-038 — Phase 3 complete: **G-3 PASSED**, and costs exceed gross

**Date:** 2026-10-04
**Status:** Accepted. Phase 3 closed. 531 tests passing.

### G-3 — the gate

A hand-computed trade reconciles **line by line** against the engine:

```
EURUSD, 1 lot, LONG
  entry mid 1.10000, spread 2.0 pips -> half = 0.00010
  entry fill (ask)        1.10000 + 0.00010 = 1.10010
  target mid              1.11000
  exit fill (bid)         1.11000 - 0.00010 = 1.10990

  units        = 100,000 per lot x 1 lot           = 100,000
  gross        = (1.11000 - 1.10000) x 100,000     = 1,000.00 USD  -> 1,500.00 NZD
  spread       = 2.0 pips x 10.0 USD/pip x 1 lot   =    20.00 USD  ->    30.00 NZD
  commission   = 2.0 USD/lot/side x 2 sides        =     4.00 USD  ->     6.00 NZD
  swap         = no rollover crossed               =     0.00
  net                                                              = 1,464.00 NZD
```

And over **4,742 real trades**, `|net - (gross - spread - commission - swap)|` is
**0.00e+00** — exactly zero, on every preset.

### Two engine conventions chosen to be pessimistic

- **Intrabar ambiguity resolves to the STOP.** When one H4 bar touches both the stop and
  the target we cannot know which came first. Assuming the target flatters every result;
  the stop is taken. This is the single largest honesty lever in a bar-based backtest.
- **A round trip crosses the spread once.** Entry fills at the ask, exit at the bid, and
  together those cost one full spread — not two.

### The result: gross is positive, net is negative, under every preset

```
5.5 years, 6 pairs, 4,742 trades, 0.01 lots, 1,700 NZD

preset           gross        costs        net     swap share of costs
ecn_standard    +1,181.40    1,488.19    -306.78        42.0%
ecn_prime       +1,181.40    1,356.34    -174.94        46.0%
demo_measured   +1,181.40    1,560.61    -379.21        40.0%
```

**Costs exceed gross P&L by 115–132%.** The strategies produce a real positive gross and
are still net-losing, which is precisely the mechanism the research described and the
reason R-4.1 and R-4.2 exist.

**Swap is 40–46% of all costs**, on 3,656 of 4,742 trades held overnight. R-4.2's warning
was that a carry-negative EURUSD hold costs ~8× its spread+commission; across the whole
book, carry is not a footnote — it is **the largest single cost after spread**.

This is *not* a failure of the engine. Phase 2's strategies are reference implementations
whose entire job was to prove the interface; nothing has yet filtered for cost, session,
regime or turnover. What it does establish is that **no unfiltered H4 strategy from this
starting point survives costs**, so Phase 4 must be about finding whether any
configuration does — not about confirming one that looks promising.

### Spreads are now measured, not invented (V29)

`scripts/measure_spread.py` reads the broker's live spot feed:

| pair | measured median | my earlier guess |
|---|---|---|
| EURUSD | 1.10 | 1.0 |
| GBPUSD | 1.20 | 1.2 |
| USDJPY | 1.20 | 1.1 |
| AUDUSD | 1.20 | 1.2 |
| USDCAD | 1.30 | 1.4 |
| EURJPY | 1.60 | 1.5 |

The `ecn_standard` guesses were within 0.1 pip on five of six. But my `demo_measured`
guesses were **wrong by ~4×** (0.2–0.7 vs the actual 1.1–1.6) — caught only by measuring.

**Spot prices use the same fixed ×100000 scale as trendbars** (D-035 again). USDJPY bid
arrives as `15788000` = 157.88. Using `10 ** digits` here would have repeated the exact
100× error on every JPY pair.

Two caveats recorded in the code: this is a **spot reading, not a session profile** (the
window was calm, so it is a floor on typical cost), and **ECN Prime's raw spreads remain
assumed** — a spread-only demo cannot show them.

### FX conversion is derived, not assumed

The account is NZD while every pair quotes in USD/JPY/CAD. Rates are derived from the
broker's own quotes (`NZD per USD = 1.7687` at time of run), including NZDUSD as a
reference symbol that is never traded. `derive_fx_rates` refuses to run without NZDUSD
rather than substituting an assumed rate, which would silently scale every P&L figure.

### A sign bug, found by the hand computation

`CostModel.swap_cost` returns a signed cashflow (negative = money out). The engine
subtracted it, which *added* the cost and turned a losing trade into `+134.85`. Fixed by
negating it, so that on a `Trade` **all three cost lines read the same way — positive is
money out** — and a swap *credit* (a USDJPY long earns) cannot arrive with the opposite
sign and inflate results. The G-3 hand computation is what exposed it: the identity held
for spread and commission but not for swap.

### What is explicitly NOT proven

Sizing is a fixed placeholder (Phase 5 owns it). Slippage is not modelled at all (V26),
so every figure is an **upper bound**. No walk-forward, no out-of-sample split, no CPCV,
no deflated Sharpe — none exist until Phase 4. The April 2023 archive hole is skipped as
an entry point rather than scored.

---

## D-039 — Phase 4 complete: **G-4 PASSED**, and no configuration survives

**Date:** 2026-10-04
**Status:** Accepted. Phase 4 closed.

### The gate, and why it is inverted

**G-4: the harness must FAIL a deliberately overfit control strategy.** A filter that
passes everything is indistinguishable from no filter, so it is tested the only way a
filter can be — point it at something already known to be worthless and confirm it says
no. The control runs **first**; if it is not rejected, nothing the harness says about a
real strategy is worth reading.

Three controls, each attacking a different way a backtest lies:

| Control | What it attacks |
|---|---|
| `noise_matrix` | The null. N pure-noise configurations; the best of them must not clear the bar. |
| `planted_overfit_matrix` | One column fitted to the in-sample half by construction — no strategy machinery, so this tests the **statistics** alone. |
| `NoiseStrategy` | A real `Strategy` with parameters, a grid, and no edge. The realistic end-to-end control. |

### Built

| Module | Role |
|---|---|
| `validation/metrics.py` | Sharpe, probabilistic Sharpe, **deflated** Sharpe, moments, drawdown |
| `validation/ledger.py` | Every configuration ever tried — the prerequisite for deflation |
| `validation/splits.py` | Purged walk-forward and CPCV, with purge and embargo |
| `validation/pbo.py` | Probability of backtest overfitting, via CSCV |
| `validation/montecarlo.py` | Bootstrap and trade-order shuffling |
| `validation/controls.py` | The deliberately overfit things the harness must reject |
| `validation/harness.py` | Thresholds declared up front, and a verdict |

### The result: the control is rejected, and so is everything else

```
CONTROL (noise, 6 configs, 1,207 trades)
  in-sample winner SR 0.049
  [FAIL] deflated_sharpe  0.2342  (bar 0.95)
  [FAIL] pbo              0.262   (bar 0.20)
  -> G-4 CONTROL REJECTED as required

ma_crossover   winner fast=8,slow=21   SR 0.017  OOS +10.58
  [FAIL] deflated_sharpe  0.0711   [FAIL] pbo  0.726

bollinger      winner period=20,std=2  SR 0.021  OOS -121.73
  [FAIL] deflated_sharpe  0.0547   [FAIL] pbo  0.238   [FAIL] OOS SR -0.077
```

**Every real configuration fails, for the same reason the control does.** A raw Sharpe of
0.017–0.021 is not slightly below the bar — it is statistically indistinguishable from
selection noise, and the deflated Sharpe says so at 0.05–0.07 against a 0.95 bar.

The `pbo` figures are the sharpest evidence: **ma_crossover's in-sample winner fell below
the out-of-sample median in 73% of CSCV splits.** Picking the best configuration made it
*worse* than picking at random, which is what overfitting looks like when it is measured
rather than suspected.

### The seven-configuration claim, reproduced

Research doc 04's claim — that ~7 configurations can manufacture an in-sample Sharpe of 1.0
— is not a loose warning. Worked through, it fixes the implied across-trial Sharpe spread:
at sd = 0.72 the expected best of 7 is `0.72 x 1.3875 = 0.999`. It is asserted as a test.

### Bugs the gate exposed

1. **The control traded 6 times instead of ~1,200.** The pip heuristic was inverted
   (`close > 20` for a 1.1-priced pair), making stops physically unreachable, so positions
   never closed. The control was then rejected for *having no trades* — a **false pass**.
   A gate that passes for the wrong reason is worse than one that fails, because it looks
   like evidence.
2. **Drawdown read 1801%.** Drawdown is a fraction of the peak, so it is meaningless
   without the account base; it was being measured against 1.0 while returns were in NZD.
   Both the control and the real strategies failed the check for a reason unrelated to the
   strategy. Fixed by threading `initial_equity` through — and by making the equity curve
   derive from the returns when none is supplied, since a check that **cannot** fail is
   worse than no check.
3. **The trial ledger was reset.** The buggy control runs recorded configurations whose
   positions never closed — an artefact, not a trial of those configurations. Discarded
   deliberately and stated, rather than left to dilute the across-trial variance. The
   ledger's own rule is that trials are not forgotten; the exception is a trial that never
   measured what it claimed to.

### What this establishes

The project now has a harness that **rejects**, which is what Phase 4 existed to produce.
The Phase 2 strategies were reference implementations whose only job was proving the
interface, and they do not have an edge — which is a finding, not a failure. Phase 5 can
proceed on the risk layer, but **no strategy has yet earned the right to be sized by it**.

Recorded: the honest position is that this design space has not produced a tradable edge,
and nothing should go near live money until one survives this harness.

---

## D-040 — Phase 5 complete: **G-5 PASSED**

**Date:** 2026-10-04
**Status:** Accepted. Phase 5 closed.

### G-5: every veto condition fires in a unit test; ruin tables reproduce

Every `VetoCode` has a test, and `test_every_veto_code_has_a_test` asserts that the set of
tested codes equals the enum — so **adding a veto without a guarantee fails the suite**.
A veto that is never exercised does not work, and the worst moment to discover that is the
moment it matters.

| Module | Role |
|---|---|
| `risk/sizing.py` | Lots from a risk budget and the stop distance, never chosen |
| `risk/killswitch.py` | Graduated tiers with hysteresis and a cooldown |
| `risk/manager.py` | Every cap and veto, each with a code and a reason |
| `risk/ruin.py` | Ruin tables by simulation, plus the closed form for consecutive losses |

### Sizing is derived, not chosen

The only inputs are equity, the risk fraction, and the distance to the stop. Two refusals
rather than silent adjustments:

- **A stop too tight** for the account at that risk implies more than the maximum lot —
  refused, because rounding down would under-risk the trade and quietly change the
  strategy's economics.
- **A stop of zero distance** implies an infinite size. That is a division by zero to
  surface, not a rounding problem to absorb.

Lots round **down** to the broker's step, always. Currency conversion is explicit: a stop
distance in JPY compared against an equity figure in NZD is a category error, and the test
asserts that dropping the conversion changes the size by two orders of magnitude, not by a
few percent.

### The kill-switch is graduated, and hysteresis is load-bearing

Ten/15% halts (D-010) plus a caution tier below them. Without hysteresis an account sitting
at the soft threshold oscillates in and out of the halted state on every trade depending on
rounding — so recovery requires the drawdown to fall **2% below the level that triggered
it** *and* a 20-trade cooldown to elapse. A kill-switch that can un-halt itself immediately
is not a kill-switch.

Drawdown is measured from the **peak**, not the start: rising to 2000 and falling to 1800 is
a 10% drawdown and lands in REDUCED, which a from-start calculation would miss entirely.

### Heat is correlation-adjusted, and the gaps are visible

Per-trade limits can all be satisfied while the book carries far more than intended: four
positions in correlated pairs is not four independent bets. Heat therefore adds, for each
pair of open positions, `corr x min(risk_i, risk_j)`.

An unlisted pair defaults to a correlation of 0, which is **optimistic**. Rather than let
that be invisible, `missing_correlations` reports exactly which pairs were assumed
independent and `book_summary` prints `UNCORRELATED ASSUMPTION` when it applies.

### R-4.4's rollover window, reconciled with D-034

R-4.4 says no market orders during 21:50–22:10 GMT. But the broker's swap time is a **fixed**
`swapTime = 1260` (21:00 UTC) while the day boundary **moves** with New York DST (D-034).
Those two facts are in tension, and the fixed field is what the broker actually charges on,
so the window follows the field — with the discrepancy recorded in the code rather than
smoothed over.

The weekly-open window is detected from the **data** (a gap longer than 48h) rather than a
hardcoded weekday, because the week opens at Sunday 17:00 New York and that instant moves.

### Ruin tables

Two shapes of ruin kept separate: **by drawdown** (the kill-switch fires; recoverable) and
**by exhaustion** (no minimum position is affordable; terminal). Only the first is modelled,
because it is the one the limits act on.

The compounding closed form is asserted against a hand computation: at 2% risk a 15%
drawdown needs `ceil(ln(0.85)/ln(0.98)) = 9` consecutive losses. Monte Carlo agrees where it
must — all-losses ruins with probability 1.0, 5 trades cannot ruin when 9 are needed, and
ruin rises with risk and falls with win rate.

**The uncomfortable result:** at D-013's 0.5% risk and the Phase 3 win rates (~35% and ~43%),
ruin probability over 500 trades is non-zero for both — and neither strategy passed Phase 4
anyway.

### The honest position

The risk layer is complete and every promise it makes is tested. But **no strategy has
earned the right to be sized by it.** Phase 4 rejected every configuration, so this is
plumbing waiting for something worth plumbing.

---

## D-041 — Phase 6 attempted: **V23 was never the blocker.** The adapter is broken instead

**Date:** 2026-10-04
**Status:** Phase 6 BLOCKED on wall-clock time. Two real adapter bugs found and documented.

### The assumption was wrong, and measuring is what showed it

V23 has been carried since D-028 as "order placement needs a `trading`-scope token; the
current one is view-only". It was never tested. It is **false**.

A 0.01-lot EURUSD market order on the demo returned:

```
executionType: 2        errorCode: None
order.orderId: 30377429   orderStatus: 1   volume: 100000
position.positionId: 39579531
open positions after the attempt: 2
```

**The order was accepted and a position opened.** The token can trade. V23 closes as a
non-issue — not because the scope was upgraded, but because it was never the limitation.

### …and the first live order exposed two bugs

**1. `submit_order` treats ORDER_ACCEPTED as a fill.** It awaits the execution event, checks
for `ORDER_REJECTED` or an `errorCode`, and otherwise assumes a fill. But
`executionType = 2` is **ORDER_ACCEPTED**, and an accepted order is not a filled one: the
acceptance event carries `position.price = 0.0`, `position.volume = 0`, and no deal. The
fill arrives in a **later** event. The adapter then raises
`ValueError: a successful OrderResult must carry ticket and fill_price` — an exception from
inside a code path that believes it succeeded.

Two things wrong there, and the second matters more than the first: it does not handle the
accepted-then-filled sequence, **and it raises rather than returning `success=False` with a
reason**. Phase 6's engine needs to distinguish "not yet filled" from "rejected" from
"filled", and a raised ValueError collapses all three.

**2. Position prices parse wrongly.** The reconciliation read the open position as
`open_price = 1e-05` for EURUSD. That is not a EURUSD price. This path had never been
exercised with a real position — the smoke test ran against an empty book and reported
"0 positions, 0 issues", which was true and useless.

Both are recorded rather than fixed here: they need a design pass on the execution-event
state machine, not a patch.

### Housekeeping

The probe left **two 0.01-lot positions** on the demo. Both were closed and the closure
**verified by re-reading** the book rather than trusting the close calls (R-12.2), which is
the same discipline that would have caught bug 1 earlier.

### The actual blocker

**G-6 requires ≥ 100 executed paper trades AND ≥ 3 months.** That is wall-clock time, and it
cannot be compressed, parallelised, or reasoned around. It is a genuinely hard blocker in the
sense that no amount of work in a session clears it.

Two further gates that are real but *not* the current blocker, since the first one stops us:
a VPS deployment (Phase 6 says "on the VPS") would need access to the Oracle Cloud host, and
both adapter bugs above need fixing before any paper run could start.

### The uncomfortable summary

Phase 6 cannot begin, but not for the reason we believed for months. The token was always
fine; the execution path underneath it is not. **Had we not measured, we would have told the
user to go and obtain a new token — solving a problem that did not exist while the real one
sat untouched one layer down.**

---

## D-042 — Order execution is now correct: the state machine, and three scaling bugs

**Date:** 2026-10-04
**Status:** Fixed and **verified against the live broker**. 660 tests passing.

### What was asked

Fix `submit_order` so the machine works properly before any strategy search. It turned out
to be four defects, not one — and three of them were only findable by going live.

### 1. The contract could not express the state that every order passes through

`OrderResult` carried only success/failure. But cTrader reports `ORDER_ACCEPTED` (2) —
"passed validation" — as a **distinct event** from `ORDER_FILLED` (3), and the accepted
event genuinely carries `price = 0.0` because nothing has filled. The adapter treated
acceptance as the outcome and raised `ValueError: a successful OrderResult must carry
ticket and fill_price` — **from inside a path that believed it had succeeded**.

Added `OrderStatus` (FILLED / PARTIAL / ACCEPTED / REJECTED / CANCELLED / EXPIRED /
TIMEOUT / UNKNOWN) with `is_terminal` and `needs_reconciliation`. `success` is now True
**only** for a full fill, and the contract rejects any other combination.

`TIMEOUT` is deliberately *not* a failure: no terminal event means the order's fate is
unknown, and reporting failure would be a claim we cannot support.

### 2–4. Three scaling bugs, each invisible on its own

Going live exposed what no unit test could have:

| Field | What we assumed | What it is | Symptom |
|---|---|---|---|
| `position.price`, `deal.executionPrice` | `int`, ÷ 10^digits | **`double`**, decimal | `open_price = 1e-05` |
| request `stopLoss` / `takeProfit` | `int`, × 10^digits | **`double`**, decimal | a stop at 109,000 |
| validation errors | — | `ORDER_ERROR_EVENT` (2132) | rejections looked like timeouts |

Measured, not inferred:

```
stopLoss = 109000  -> [ERROR 2132] TRADING_BAD_STOPS
                      "should be < entry price. entry: 1.12262, SL: 109000.0"
stopLoss = 1.09    -> [EXECUTION] filled, order.stopLoss = 1.09
```

The docs confirm it: `ProtoOAPosition.price`, `ProtoOAOrder.executionPrice` and
`ProtoOADeal.executionPrice` are all declared **`double`**.

**`ORDER_ERROR_EVENT` was declared in the adapter and never read.** A refused request was
therefore indistinguishable from a broker that simply never answered — which is why the
first sign of trouble was a *timeout*, the least informative failure available.

`price_to_int` / `int_to_price` are gone. They were named for a convention that does not
exist, and the test asserting their behaviour **encoded the bug** — the same pattern as
D-035. They are replaced by `price_to_wire` / `wire_to_price`, which take no `digits`
argument at all: removing the parameter removes the opportunity to get it wrong.

### 5. Event routing

Events are matched to the order they belong to rather than to whichever arrives first, so a
concurrent submission cannot be credited with another's fill. Non-matching events are
**parked, not dropped**. A terminal failure carrying no identity is adopted with the
attribution flagged — swallowing a rejection and reporting a timeout is the worse error.

### Live verification

```
status           : filled
success          : True
ticket           : 39580095
fill_price       : 1.12319          <- a real EURUSD price
events_seen      : 2                <- followed BOTH events
positions after  : 1
  ticket=39580095 EURUSD long size=0.01 open_price=1.12319   <- broker agrees
PASS — reported FILLED and the position exists with that ticket
cleanup: 0 open positions (clean)
```

Broker state agrees with the reported outcome, which is the only claim worth making.

### The meta-pattern, stated plainly

**This is the fourth time a scaling assumption has been wrong in this project** — trendbar
prices (D-035), the bar grid (D-034), the demo's commission (D-036), and now prices in both
directions. Every one was invisible to internal consistency and found only against an
external reference. The lesson is not "check the docs"; it is that **a value can be
plausible, self-consistent, and wrong**, and only an outside measurement settles it.

### Housekeeping

Every probe cleaned up after itself and **verified by re-reading the book**. Four positions
were opened and closed across the investigation; the account ends with **0 open positions**.

---

## D-043 — Strategy search: the carry filter flips the sign; the harness still says no

**Date:** 2026-10-04
**Status:** Search run. First net-positive configuration found. **Still rejected by G-4.**

### The search was structural, not a sweep

Every configuration tried raises the deflated-Sharpe bar for every other one, so a parameter
sweep is **self-defeating by construction** — it cannot manufacture a pass, only make one
harder. Seven configurations, each a stated hypothesis about a measured number:

```
config                  trades      gross   spread     swap        net
H0_mac_baseline           1830     505.22   333.97   272.65    -101.40
H1_mac_carry               742     113.68   124.21  -129.43    +118.90   <- first positive
H4_mac_all                 820      57.21   136.90  -103.86     +24.17
H5_boll_baseline          2898     574.07   526.78   387.19    -339.90
H6_boll_all                938      85.35   158.20   -84.28     +11.43
```

### The carry filter works, and it works the way it was reasoned

Phase 3 measured swap at **40–46% of all costs**, so the hypothesis was: keep only the
carry-positive side. Result:

* trades fall **1830 → 742** (−59%)
* gross falls **505 → 114** — it genuinely gives up edge
* **swap flips from a 272.65 cost to a 129.43 credit**
* net moves **−101.40 → +118.90**, a **220 NZD swing**

That is the largest single improvement found, and it came from attacking the largest measured
cost. The mechanism is visible in the numbers rather than inferred from the net.

Bollinger behaves the same way, more weakly: −339.90 → +11.43.

### Two honest negative results

* **The minimum-opportunity filter is a no-op at 8× cost.** It rejected *nothing* — the
  ATR-based targets are always larger than 8 round-trip costs, so the threshold never binds.
  Reported as a non-result rather than quietly retuned until it looked useful. It produced
  **byte-identical output to the baseline**, which was the tell.
* **The time stop hurt.** H4 (carry + opportunity + 18-bar stop) came in at +24.17 against
  H1's +118.90 — capping the hold cuts winners short by more than it saves in swap.

### A methodology bug in the harness itself

Feeding the duplicates into CSCV made the winner's rank degenerate. Detecting and excluding
them moved the deflated Sharpe **0.0284 → 0.5041** — a difference of an entire conclusion,
caused by two columns that were the same column twice.

The search now fingerprints every configuration and reports duplicates explicitly, because
"this lever changed nothing" is a finding that must be stated, not hidden behind a matrix.

### The verdict is still FAIL

```
mac family,  3 distinct variants:  DSR 0.5041 (bar 0.95)   PBO 0.556 (bar 0.20)
  out_of_sample_sharpe  0.124  -> PASS   (OOS net +232.64)
boll family, 2 distinct variants:  DSR 0.3580 (bar 0.95)   PBO 0.587 (bar 0.20)
  out_of_sample_sharpe -0.062  -> FAIL
```

**A DSR of 0.5041 is a coin flip.** It means the carry-filtered result is now
*indistinguishable from chance* rather than *confidently noise* — a real improvement in
standing, and still nowhere near the 0.95 bar.

**PBO 0.556 is the more damning number.** Picking the best in-sample variant made it *worse
than picking at random* in 56% of CSCV splits. The carrying filter's apparent dominance is
not stable across the timeline.

Worth flagging: H1's out-of-sample net (+232.64) *exceeds* its in-sample net (+118.90) on
only 178 trades. Outperformance out-of-sample is a warning sign about sample size, not
evidence of robustness.

### Where this leaves the search

Genuine progress on a real mechanism, and no pass. The next lever is suggested by the
numbers rather than by enthusiasm: **carry is now income, so spread is the dominant remaining
cost** (124.21 of it, against 113.68 gross). That points at spread, which is either
measured better (a session profile, V29) or avoided (the R-4.4 filter, live-only).

Recorded in the trial ledger: **7 configurations**. The count is honest, including the ones
that failed.

---

## D-044 — Spread profiling: the infrastructure works, the feed does not cooperate

**Date:** 2026-10-04
**Status:** Store built and scheduled. **The rollover bucket is still unmeasured.**

### What was built

`costs/spread_profile.py` — an accumulating, session-bucketed store (21 tests). Repeat short
runs build a profile instead of resetting it, which is the only way to characterise a session
without running for a week. It **reports its own coverage gaps** rather than averaging over
them, and breaks the rollover window (20:00–22:00 UTC) out separately because that is the
bucket R-4.4 cares about.

Two scheduled jobs fill it. Cron schedules are **local** time, which is what made the first
schedule wrong:

| Job | Schedule | Coverage |
|---|---|---|
| rollover (`9bc86cde5f7f`) | `50 9 * * *` = 20:50 UTC (NZDT) / 21:50 (NZST) | hours 20–21 |
| quiet (`b293986e18ab`) | `10 */2 * * *`, `no_agent`, local delivery | the other 22 hours |

The first rollover schedule was `50 20 * * *`, which the runner interpreted as **local** —
`next_run_at` came back as `20:50+13:00`, i.e. 07:50 UTC, nowhere near the rollover. Both DST
cases of the corrected schedule land inside the 20:00–22:00 window, so it cannot drift out.

### Two bugs, one of them mine and one of them the market's

**1. Mine: the flush fired only on message arrival.** A version checked the flush deadline
*after* receiving an event, so when the feed went quiet at 30s nothing was written for the
rest of a 600s run — 325 samples sat in memory while the store looked idle and the script
appeared to be working. A run that *looks* like it measured ten minutes and actually measured
thirty seconds is worse than a run that fails. Fixed by checking on a time basis, and by
warning when the feed is silent for 90s rather than reporting a successful run.

**2. The feed's: the spot stream stalls after roughly a minute.** Reproduced twice:

```
... 201 samples, 07:44:45 UTC
... 537 samples, 07:45:15 UTC
... feed quiet for 90s (market may be closed, or the subscription dropped)
```

The market was open (07:44 UTC, London). The stream delivers ~500 events in 60s and then
stops, sharply — not a taper, which would suggest a genuinely quiet market. Every run so far
therefore yields about **one minute** of 1Hz data per symbol, not the duration requested. The
sampler now says so out loud instead of implying a longer sample.

Cause not yet established. Candidates are a dropped subscription, a server-side stream
timeout, or the client's receive path after a large burst. Recorded rather than guessed at.

### What the data does say, and what it does not

One minute at 07:44 UTC (London open) against the cost model's Asian-session figures:

| pair | London (n≈30) | Asian (cost model) |
|---|---|---|
| EURUSD | 1.10 | 1.10 |
| GBPUSD | 1.20 | 1.20 |
| USDJPY | 1.20 | 1.20 |
| AUDUSD | 1.20 | 1.20 |
| USDCAD | 1.20 | 1.30 |
| EURJPY | 1.60 | 1.60 |

**Five of six agree exactly**, so the cost model's spreads are corroborated across two
sessions rather than resting on one calm reading. That is a genuine, if modest, improvement
in confidence — and it is *not* the thing that was needed.

**The rollover bucket remains empty.** It is the widest-spread hour of the day by hypothesis,
the window R-4.4 forbids trading in, and the moment swap is charged. Every cost figure in the
model still describes the two calmest hours measured and none of the worst one. Until the
scheduled job fills that bucket, **the recorded spread remains a floor on cost, not an
average** — which is exactly the caveat V29 raised and this work has not yet cleared.

### A resolution limit worth stating

The store keys on `(symbol, second)`, while the feed is sub-second, so ~73% of events collapse
into an upsert. This does **not** bias the per-hour median — it retains the last quote of each
second, which is a consistent 1Hz sample — but it is why 537 counted events yield 177 stored
rows. Sub-second resolution would raise the count without changing the answer, so it is
documented rather than fixed.

### Nothing has been fed back into the cost model

Deliberate. The spreads it would change are the ones already corroborated, and the one bucket
that might actually move them — the rollover — has no data yet. Updating the model now would
be changing a number on the strength of a measurement that says the number is fine.

---

## D-045 — The rollover is **not** the expensive hour, on the demo

> ⚠️ **SUPERSEDED BY D-046 — this conclusion is WRONG.**
> It was drawn from hours 07:00–20:00; the rollover is **21:00 UTC**, which was not sampled.
> Measured, hour 21 is **8–11× wider** than any calm hour. R-4.4's premise is confirmed.
> The body below is **kept unaltered** so the reasoning that produced the error stays
> visible — see D-046 for the measurement and the diagnosis.

**Date:** 2026-10-18
**Status:** ❌ **SUPERSEDED by D-046 — conclusion incorrect.** See D-046.

### The campaign has been running

Two scheduled jobs have filled the profile since D-044. Coverage is now **8 of 24 hours**
(07:00–20:00 UTC), 1,335 samples, from the quiet tick every two hours plus the rollover job.

```
EURUSD   07:00 n=26 median 1.10 | 09:00 n=25 1.10 | 11:00 n=19 1.10 | 13:00 n=28 1.10
         15:00 n=27 1.10 | 17:00 n=26 1.10 | 19:00 n=12 1.10 | 20:00 n=20 1.10  <- rollover
USDJPY   07:00 n=33 median 1.20 | 09:00 n=24 1.20 | 11:00 n=34 1.20 | 13:00 n=29 1.20
         15:00 n=27 1.20 | 17:00 n=24 1.20 | 19:00 n=28 1.20 | 20:00 n=25 1.20  <- rollover
```

### The finding

**Every hour from 07:00 to 20:00 UTC carries the same spread.** EURUSD is 1.10 in all
eight; USDJPY is 1.20 in all eight. The **20:00 hour — the one adjacent to the rollover —
is indistinguishable from the calm Asian and London hours.**

R-4.4 forbids market orders in the rollover window on the grounds that spreads blow out
there. **On this demo, they do not.** Measured worst case across all eight hours is 1.20
on EURUSD and 1.30 on USDJPY — a fraction of a pip over the median.

This is a negative result and it is worth stating as one: it does not *refute* R-4.4, it
removes the measured basis for it. The rule may still be right for reasons the spread
stream cannot show — slippage on thin liquidity, requotes, or the rollover being a moment
where fills are poor rather than quotes being wide. But **"spread blows out at
rollover" is not supported by any measurement we now hold.**

### What this does and does not settle

| | |
|---|---|
| ✅ Spreads are uniform 07:00–20:00 UTC | Supports a **single-value** spread in the cost model |
| ✅ The 20:00 hour is not special | Weakens R-4.4's stated mechanism |
| ❌ **21:00 UTC is not sampled** | That is our broker's measured `swapTime` (1260) |
| ❌ **21:50–22:10 GMT is not sampled** | The exact window R-4.4 names |
| ❌ Sunday/Saturday | Market closed; nothing to measure |
| ❌ Live account | Demo spreads need not match live |

The two windows that matter most are still missing, and they are 24 hours apart on the
clock. The rollover job samples at 20:50 UTC, which lands in the **20:00** hour; the 21:00
hour needs the job to start later or run longer.

### A scheduling detail worth correcting

R-4.4 names **21:50–22:10 GMT**, but our broker's measured swap time is **21:00 UTC**
(`swapTime = 1260`, D-036/D-040). Those are nearly an hour apart, so the job is currently
sampling the right *neighbourhood* but not necessarily the right *minute*. That tension was
recorded in D-040 and is now concrete: the sampler should bracket **20:50–21:15 UTC**, not
20:50–20:55.

### One thing the schedule revealed

The quiet tick reports `last_status: ok` while collecting **nothing at all** on a closed
market. "The script ran without error" and "samples were collected" are different claims,
and the job summary conflates them — which would read as a healthy campaign through an
entire weekend. The tick now reports its per-run delta so a zero-collection run is visible
rather than inferred from a coverage gap three days later.

---

## D-046 — Correction: the rollover **IS** the expensive hour (supersedes D-045)

**Date:** 2026-10-20
**Status:** Accepted. **D-045's headline was wrong.** R-4.4's premise is confirmed on our own data.

### The correction in one line

D-045 concluded *"the rollover is not the expensive hour"* from data covering hours 07:00–20:00
UTC. **The rollover is 21:00 UTC** — our broker's own measured `swapTime = 1260`. Measured now
across all six pairs, **hour 21 is 8–11× wider** than any other sampled hour.

### The measurement

| pair | calm median | **hr 21 median** | hr 21 worst | n | ratio |
|---|---|---|---|---|---|
| EURUSD | 1.10 | **11.90** | 14.60 | 15 | **10.8×** |
| GBPUSD | 1.20 | **11.30** | 15.00 | 9 | **9.4×** |
| USDJPY | 1.20 | **9.20** | 17.00 | 11 | **7.7×** |
| AUDUSD | 1.21 | **10.05** | 15.00 | 12 | **8.3×** |
| USDCAD | 1.20 | **13.70** | 13.70 | 2 | **11.4×** |
| EURJPY | 1.60 | **14.80** | 20.00 | 18 | **9.3×** |

All six pairs. Median around **9×**. Read from the store, not from a job's prose summary.

### The onset — new, and only visible after the merge

```
EURJPY   hr19  n=74  median  1.60  worst  1.80     calm
         hr20  n=32  median  4.25  worst  7.80     widening begins
         hr21  n=18  median 14.80  worst 20.00     rollover
```

The widening **starts at hour 20 for EURJPY** — it is already 2.7× by 20:00. **REFINED after the store merge: this is EURJPY-SPECIFIC.** The five USD pairs are flat at hour 20 (all 1.10–1.20) and step at 21:00. EURJPY is a cross with no USD leg, and crosses thin out first. The sentence above generalised one pair to all six — the same error as D-045, one order of magnitude smaller. and reaches ~9× an
hour later. That came from merging the Windows store, which had hour 20 and the NAS did not.
It also raises a question D-046 does not answer: whether the move begins *before* 20:00 at a
smaller magnitude, or whether 20:00 is where it starts.

### Why D-045 was wrong

Its own table contained the answer:

> ❌ **21:00 UTC is not sampled** | That is our broker's measured `swapTime` (1260)

**It identified the gap, then drew a conclusion the gap forbade** — generalising from the
20:00 bucket to the hour in question. Its rows are even labelled `<- rollover` against
20:00, which is the error in miniature.

The two hours are one apart and behave nothing alike: EURUSD is **1.10 at 20:00 and 11.90 at
21:00**.

The lesson is narrow and worth keeping:

> **A flagged limitation does not license the headline above it.** If the decisive bucket is
> missing, the finding is *"not yet measured"*, not *"measured absent"*.

D-045's framing ("it does not refute R-4.4, it removes the measured basis for it") was
carefully hedged — and still wrong, because the hedge was in the body and the negative claim
was in the title and status line. **Where a claim sits matters as much as how it is
qualified.**

### What D-045 got right, and what survives

The discipline was right even though the conclusion was not:

- ✅ It flagged that 21:00 UTC was unsampled, and that it was the `swapTime`
- ✅ It flagged that 21:50–22:10 GMT (R-4.4's exact window) was unsampled
- ✅ It identified that the job was sampling 20:50 and would need to start later to reach
  21:00 — which is exactly what was then fixed, and is why hour 21 exists at all
- ✅ **Spreads are uniform across the calm hours.** That part stands: 07:00–19:00 really is
  flat at ~1.1–1.2

The claim that does **not** survive is one specific step further: that uniformity extends
*through* the rollover. It does not.

### Consequence — the cost model is optimistic at the rollover

`CostModel` applies a **flat** spread per symbol. Any trade held across 21:00 UTC therefore
pays roughly **9× the spread it was modelled at**, and the same instant is when **swap** is
charged — so the widest spread and the carry bill arrive together.

Every Phase 3 result involving a trade open at 21:00 UTC is **optimistic**. That does not
invalidate the G-3 arithmetic (which reconciles exactly), but it does mean the modelled cost
is wrong for that window, and Phase 3's headline — costs 115–132% of gross — is a **floor**,
not an estimate.

Two ways to close it, recorded for the next piece of work:

- **Implement R-4.4's filter** — refuse entries in the window. `VetoCode.ROLLOVER_WINDOW`
  already exists and is tested; the backtester needs the same rule or backtest and live
  diverge. Cheapest, already specified, and it leaves G-3's single-spread identity intact.
- **Model a time-varying spread** — generalises to news and events, but breaks the identity:
  a round trip would cost an entry half-spread plus an exit half-spread rather than exactly
  one full spread, so **the G-3 proof would have to be rebuilt**. More capable, more expensive.

### What this changes in R-4.4's status

R-4.4 was inherited from research, not from measurement. It now has **our own numbers behind
it**, on our broker, on the demo. The rule was right for the reason it claimed.

Still unverified, and worth stating rather than assuming: **21:50–22:10 GMT** — the exact
window R-4.4 names — remains unsampled. We have 21:00–21:59. The two are nearly an hour apart
(the D-040 tension between the spec's stated window and our broker's `swapTime`), so the
window R-4.4 literally describes still has no data of its own.

---

## D-047 — R-4.4's filter is implemented, and **it makes things worse**

**Date:** 2026-10-20
**Status:** Accepted. **D-046's "do 3b first" recommendation is withdrawn.** The filter is kept,
its semantics are wrong, and the real question is still unmeasured.

### What was built

`core/trading_windows.py` — the R-4.4 windows defined **once**, imported by both the risk
manager and the backtester. That part is not in question and stands on its own: before this,
the two would have drifted, and a backtest that trades through a window live refuses
overstates what the system can achieve.

`BacktestConfig.avoid_rollover` / `avoid_weekly_open`, defaulting to **off** so every Phase 3
and Phase 4 result stays reproducible. 732 tests pass.

### The measurement

`scripts/rollover_impact.py`, on the configuration Phase 4 liked best (ma_crossover + carry):

| policy | trades | blocked | gross | spread | swap | **net** | SR |
|---|---|---|---|---|---|---|---|
| none | 742 | 0 | 112.06 | 123.81 | −128.91 | **+117.16** | 0.013 |
| rollover 10min | 673 | 4,408 | 5.39 | 112.28 | −121.04 | **+14.15** | 0.002 |
| rollover 240min | 564 | 11,395 | −84.76 | 94.09 | −93.46 | **−85.39** | −0.013 |

**The filter destroys the net.** Blocking 69 entries out of 742 removed **107 of the 112 gross
profit** — those entries carried ~10× the average edge. Costs barely moved.

### Reason 1 — it CANCELS the signal, and R-4.4 says DEFER

This is my error, and it is a design error rather than a coding one.

R-4.4 says *"MUST NOT send market orders during 21:50–22:10 GMT"* — **do not send an order in
this window**. It does not say abandon the trade. The natural reading is that the order is
**deferred to just after** the window.

What was implemented is `continue` — the signal is **discarded**. For a crossover strategy that
means waiting for the *next crossover*, which may be days away. So blocking an entry does not
cost one bar of the move; it costs the entire trade.

That is why 69 blocked entries cost 107 of 112 gross. The mechanism is not subtle once seen,
and it was invisible until the number came back wrong.

**A correct implementation defers**: hold the intent, re-evaluate the next bar, and enter if
the signal still stands. That is a different piece of work, and it should be measured before
anyone concludes the window is expensive to avoid.

### Reason 2 — the filter does not touch the cost it was meant to address

**The cost model uses a FLAT spread.** The ~9× widening at 21:00 UTC (D-046) is **never
charged** — not before the filter, and not after it. Every trade in that table paid the calm-hour
spread regardless of when it was open.

So this experiment never tested whether the rollover is expensive to trade through. It tested
only whether *refusing entries on the 21:00 bar* helps. It does not.

The distinction matters: **the thing D-046 measured is still unmeasured in the backtester.**
There is a known 9× cost sitting outside the model, and no result to date — Phase 3's included —
accounts for it.

### Therefore: D-046's ordering is withdrawn

D-046 recommended "3b (the filter) first, 3a (time-varying spread) later if it earns its
place". The measurement says the opposite:

- **3b, as implemented, is not justified** — it is a net loss, for two independent reasons
- **3a is the thing that would answer the actual question** — what does holding through the
  rollover cost?

A minimal version of 3a is now the priority, and it can be small: charge the **measured** spread
for bars inside the rollover window rather than modelling a full time-varying curve. That
quantifies the cost. Whether to then avoid it is a separate decision, and it becomes answerable
once the cost has a number.

### The pattern, for the third time in a week

| | claim | overturned by |
|---|---|---|
| D-045 | "the rollover is not expensive" | sampling hour 21 instead of 20 |
| D-046 | "the widening starts at 20:00" | merging the stores (EURJPY only) |
| D-047 | "implement the filter first" | running the filter |

Each was a plausible recommendation resting on an assumption that had not been exercised.
The common fix is not more care in reasoning — it is **running the thing before recommending
it**. D-046's recommendation was made from a table, and the table could not have shown this.

### What is not in doubt

- The shared windows module — one definition, used by both layers
- That the rollover spread is ~9× (D-046), measured
- That the cost model does not represent it, and Phase 3's cost figures are therefore a floor

---

## D-048 — R-4.4 with **deferral** works; and the cost model was hiding 53% of the edge

**Date:** 2026-10-20
**Status:** Accepted. **Resolves D-047** — cancelling hurts, deferring helps. The wide-window
variant is flagged, not adopted.

### What changed first: the cost model now sees the rollover

`costs/measured_spread.py` + `CostModel.spread_pips(symbol, when)`. The spread is now charged
**at the moment of each fill**: a round trip crosses the spread once, split across entry and
exit, so each side pays what applied then, and the trip costs the mean of the two.

Two deliberate choices, both to avoid inventing numbers:

- **Unmeasured falls back, it does not interpolate.** The store covers 14 of 24 hours. Hour 22
  is adjacent to the rollover and unmeasured; borrowing hour 21's value would be D-045's error
  in a new costume. The flat default applies and the gap stays visible.
- **Buckets below `min_samples` are treated as absent.** A median of two is not a measurement
  (D-046's USDCAD rollover bucket had n=2). Median, not mean, so one spike cannot drag an hour.

With **no lookup attached** — the default, and every prior result — nothing moves at all. That
is asserted directly rather than assumed.

### The correction: Phase 3 and 4 overstated the edge by 53%

| policy | trades | gross | spread | swap | **net** | SR |
|---|---|---|---|---|---|---|
| flat, no filter | 742 | 112.06 | 123.81 | −128.91 | **+117.16** | 0.013 |
| **measured, no filter** | 742 | 112.06 | **185.56** | −128.91 | **+55.41** | 0.006 |

**The true spread cost is 185.56, not 123.81 — 50% higher.** Net falls from 117.16 to 55.41.
Every backtest before this used calm-hour spreads on trades that opened at the rollover, and
the difference is the entire reported edge over a flat cost model.

**Attribution makes it exact:**

```
round trips touching the rollover :  132     63.14 NZD
round trips not touching it       :  610     -1.38 NZD
                                          -----------
                                          61.75 NZD
```

The whole 61.75 discrepancy is the **132 of 742 trades (18%)** that enter or exit at 21:00 or
22:00 UTC. Everything else nets to zero. D-046 predicted this from a spread table; here it is
in money.

**Note what this does NOT say.** Holding through the rollover costs nothing in spread — a
round trip crosses it once, at the fills. R-4.4's rule is about **not sending orders there**,
and that is exactly right: the cost lands on the fill.

### Deferral works; cancellation does not

| policy | trades | deferred | gross | spread | net | SR |
|---|---|---|---|---|---|---|
| measured, no filter | 742 | 0 | 112.06 | 185.56 | +55.41 | 0.006 |
| measured + cancel | 673 | 0 | 5.39 | 134.44 | **−8.01** | −0.001 |
| **measured + defer** | 742 | 78 | 117.81 | 148.28 | **+98.44** | 0.011 |
| measured defer 240 | 742 | 198 | 155.69 | 147.39 | +127.10 | 0.015 |

**Deferring recovers +43.03 NZD against the honest baseline** — and the mechanism matches the
claim: spread falls 185.56 → 148.28 (**−37.28**, 87% of the gain) by moving 78 entries off the
rollover fill, and gross changes by only +5.75. The improvement comes from the cost it says it
addresses, which is what a real effect looks like.

D-047's "the filter makes it worse" stands for **cancelling**. R-4.4 read literally — don't
send the *order*, keep the *trade* — is a genuine improvement.

### The wide-window variant is NOT adopted — it fails the smell test

`measured defer 240` posts the best net (127.10) and I am **not** taking it. Between the
10-minute and 240-minute variants:

- spread improves by only **1.89** (148.28 → 147.39)
- gross improves by **37.88** (117.81 → 155.69)

So 95% of that variant's gain has **nothing to do with the rollover cost**. A 240-minute window
also refuses the 17:00 bar, where the spread is calm — there is no cost rationale for it at
all. What it does is shift entries to 01:00, and on this particular 5.5-year sample that shift
happens to be worth +38 NZD. That is a **timing parameter fitted to the sample**, which is the
exact thing G-4's controls exist to catch.

It is a one-line config change away from looking attractive and it must not be adopted on this
evidence. **It goes through the validation harness or it does not go in.**

### Consequence for the strategy itself

Even with deferral, net is **98.44 NZD on 1,700 over 5.5 years** — roughly **1% a year**, at
Sharpe 0.011. The edge is thin and the corrected cost model makes it thinner. Nothing here is
yet a reason to trade this strategy with money; it is a reason to have stopped believing a
number that was 53% too good.

### Method note

Three claims of mine were overturned this week by running them (D-045, D-046, D-047), and this
entry is the first where the pattern ran the other way: D-047's *mechanism* (cancellation loses
the trade) pointed at a fix (deferral), and the fix worked, with the gain arriving through the
channel it was supposed to. **The way to tell a real effect from a fitted one is whether the
improvement comes through the mechanism you claimed.** The 240-minute variant does not.

---

## D-049 — The wide window is fitted (confirmed), and the strategy fails on drawdown

**Date:** 2026-10-20
**Status:** Accepted. D-048's judgement upheld and **the strategy is not viable as configured**.
This ends the "is the rollover policy the problem?" line of enquiry: it was never the problem.

### Testing my own claim instead of asserting it

D-048 declined the 240-minute variant on the reasoning that 95% of its gain arrived through
gross rather than through the spread it claims to address. That was an **assertion about a
parameter**. `scripts/policy_robustness.py` tests it: split the history into 6 contiguous
folds, score every policy independently inside each one, and see whether an advantage is
carried by the sample or by the market.

```
fold     bars     no filter   defer 10min  defer 240min
0        1333         84.94         90.01         76.67
1        1333       -358.16       -338.70       -313.39
2        1333         41.73         44.73         75.53
3        1333        -69.83        -81.94        -71.01
4        1333        229.14        241.55        220.12
5        1333         83.54         96.81        103.76
-------------------------------------------------------
total                 11.35         52.47         91.68
folds positive         4/6           4/6           4/6
```

**defer 240min − defer 10min = +39.21 NZD, and its single best fold contributes 79% of
that lead.** Verdict: **fitted.** Not adopted. The prediction from D-048 held.

**defer 10min, by contrast, improves on no-filter in 4 of 6 folds** and is positive in the
same 4. The narrow window is a consistent, small, mechanism-matched improvement — which is
what D-048 claimed and what this was meant to check.

### The finding that actually matters

**Fold 1 loses 338–358 NZD under every policy.**

At the fixed 0.01 lots used throughout, that is a **~20% loss of the 1,700 paper account in a
single ~11-month stretch** — against halts set at **10% soft / 15% hard** (D-010). The kill
switch would have fired. Not "might have": a 20% drawdown crosses a 15% hard halt.

And it is not one bad policy — **all three lose in fold 1, and all three lose in fold 3.** The
strategy is negative in **2 of 6 folds**, whichever window rule is applied. The window question
was a rounding error next to this.

**Caveat, stated rather than glossed:** the folds are scored independently, each re-warming up
inside its own slice, so these six numbers do **not** compose into one equity curve. Fold 1's
−358 is therefore not "the account lost 358 at some point"; it is "that ~11-month regime, traded
alone at this size, lost 358". The drawdown conclusion does not depend on the distinction —
a period that loses 20% alone would breach the halt — but the arithmetic must not be presented
as a continuous curve.

### So: the strategy is not tradeable, and that is the answer

Every result in this thread now points the same way:

| | |
|---|---|
| Gross edge | real but tiny — 112 NZD over 5.5 years at 0.01 lots |
| True costs | 50% higher than modelled before D-048; net falls 53% |
| Best net, corrected | **98.44 NZD on 1,700 over 5.5 years ≈ 1%/yr**, Sharpe 0.011 |
| Fold behaviour | negative in 2 of 6 folds; one fold at −20% |
| Verdict | **fails the drawdown gate. Not tradeable at this sizing.** |

The rollover work is not wasted — the cost model was wrong by 53% and now is not, and the
R-4.4 window is implemented correctly in one shared place. But **no window policy rescues a
strategy whose Sharpe is 0.011 and whose worst fold is −20%.** The lever is strategy
selection, not the rollover.

### What this changes about the plan

The next piece of work is **not** another cost refinement. It is a strategy search that is
scored on **fold robustness and drawdown** — the two things that just killed this candidate —
rather than on whole-sample net. Whole-sample net is exactly the number that was 53% fiction
one commit ago.

Concretely, any candidate must clear, before it is looked at:

1. **Positive in the majority of folds**, not on the sample as a whole
2. **No fold breaching the 10% soft halt** at the intended size
3. Costs computed with the measured spread and the R-4.4 window applied

`scripts/policy_robustness.py` already does the first two for a given strategy and should be
generalised rather than rewritten.

---

## D-050 — Strategy search: the compression-pullback pattern has no robust edge

**Date:** 2026-10-20
**Status:** Accepted. The pattern is **not tradeable as made mechanical**. Fourteen variants,
twelve reject, and both survivors are suspect on their own output.

### What was built

`strategies/compression_breakout.py` — the pattern stated as four things that must happen in
order: **chop** (Kaufman efficiency ratio low, box contained in ATR), **a decisive candle**
(range ≫ ATR, real body, volume well above its recent average), **a correction** (entry on the
retracement, not the breakout), and a **structural stop** beyond the impulse's origin.

New indicators: `efficiency_ratio`, `rolling_high`, `rolling_low`, `volume_ratio`,
`range_ratio`. Three self-reference guards, because a measure that includes the bar it judges
shrinks its own reading: the volume baseline excludes the current bar, the compression box
excludes the impulse bar, and the expansion ratio uses the ATR from *before* the impulse.

23 tests, most of them asserting **silence** — no volume, no expansion, a doji, a trend, a
pullback too shallow or too deep, an expired setup, a taken-out origin.

### The search

`scripts/strategy_search.py` — 14 variants, one axis moved at a time, scored on fold
consistency and drawdown (never on whole-sample net, per D-049), with measured spreads and
R-4.4 deferral throughout.

| variant | trades | net | folds+ | worst DD | verdict |
|---|---|---|---|---|---|
| default | 195 | **−386.76** | 2/6 | 14.3% | reject |
| expansion 1.5 | 256 | −453.66 | 2/6 | 18.1% | reject |
| expansion 2.2 | 128 | −231.32 | 2/6 | 12.3% | reject |
| volume 1.2 | 282 | −114.81 | 2/6 | 8.8% | reject |
| volume 2.0 | 83 | +73.82 | 2/6 | 3.7% | reject |
| chop 0.25 | 161 | −261.75 | 2/6 | 12.8% | reject |
| chop 0.50 | 216 | −388.68 | 2/6 | 16.8% | reject |
| box 2.0 ATR | 21 | +6.93 | 4/6 | 3.0% | ~~admit~~ **void, n=21** |
| pullback 0.5–0.9 | 81 | +84.31 | 5/6 | 2.8% | admit, but concentrated |
| wait 8 bars | 226 | −450.82 | 2/6 | 13.8% | reject |
| rr 2.0 | 188 | −272.49 | 2/6 | 14.7% | reject |
| rr 1.0 | 198 | −401.47 | 2/6 | 15.3% | reject |
| no volume gate | 317 | −287.31 | 2/6 | 11.2% | reject |
| no chop gate | 220 | −402.31 | 2/6 | 17.4% | reject |

**The default — the faithful mechanical reading of the pattern — loses 386.76 NZD on 1,700,
which is −23%, with a 14.3% fold drawdown against a 15% hard halt.**

### The observation that settles it

**Twelve of the fourteen variants are negative in folds 0, 1 AND 2.** The two exceptions are
exactly the two that "passed". Across five and a half years the early sample is uniformly
hostile to this pattern, whichever thresholds it is given, and the survivors are the ones that
escaped that loss by chance rather than by design.

A strategy whose *sign* is set by the era, and not by the setup, is not a strategy.

### Both survivors fail on their own evidence

**`box 2.0 ATR` cleared the fold test on 21 trades** — 0.6 per pair per year. Clearing a
six-fold test on 21 observations is luck. It also has the *fewest* trades of any variant, and
tightening the box from 3.0 to 2.0 ATR is a strange place to find an edge.

**`pullback 0.5–0.9` is the better case and is still not enough**: 81 trades, positive in 5 of
6 folds, worst fold drawdown 2.8%. But **its single best fold carries 73% of its total.** That
is the D-049 signature of a fitted parameter, and my own script flagged it.

### A flaw in my own gate, found by reading the output

The first run reported **`box 2.0 ATR` as ADMIT on 21 trades.** The gate had fold consistency
and drawdown and **no minimum sample**. Added as `MIN_TRADES = 60`, and the reason is recorded
in the code — this is the third false pass this project has had to remove, and the first one
that was mine rather than inherited.

### What is worth keeping

**Volume is not obviously noise, but it is not a clean signal either.** The volume gate is
**non-monotonic** — 1.2 → −114.81, 1.5 → −386.76, 2.0 → **+73.82**, none → −287.31. A real
effect would trend one way. This wanders, which is what sampling noise looks like at 83–317
trades.

**The one interpretable finding: a deeper correction is the most consistent improvement.**
Widening the entry band from [0.236, 0.786] to [0.5, 0.9] turned −386.76 into +84.31 and took
fold consistency from 2/6 to 5/6. That has a mechanism — entering deeper into the retracement
gets a better price while the stop stays structural — and it is the only change in the grid
that both helped and can be explained. **It is not yet evidence.** It has to survive the
validation harness (CPCV, PBO, deflated Sharpe) before it means anything, and given the
concentration it probably will not.

### Where this leaves the search

The pattern is not disproven as an idea. It is disproven **as implemented on H4 across these
six pairs over this history**, which is a narrower and more honest claim. Two directions
remain, and neither is another threshold sweep — that is how the 240-minute window got
adopted-by-accident in the first place:

1. **Put `pullback 0.5–0.9` through the harness.** Cheap, decisive, and the honest way to
   close the one loose end. The prediction, stated in advance, is that it fails PBO.
2. **Change the timeframe or the universe, not the thresholds.** The pattern's premise is that
   a coiled market releases on volume. On H4 majors, that premise may simply not hold at
   retail costs — and the same pattern on a different bar size or in a thinner cross is a
   genuinely different test rather than a fitted variant of this one.

---

## D-051 — I predicted the survivor would fail PBO. **It did not** — and that is not a green light

**Date:** 2026-10-20
**Status:** Accepted. The survivor is **neither disproven nor established**. The binding
constraint is now the **granularity of the analysis**, not the strategy.

### The prediction, and the result

D-050 recorded a prediction in advance: `pullback 0.5-0.9` **fails PBO**, because 73% of its
total came from a single fold. `scripts/pbo_survivor.py` runs CSCV over the 14 configurations
× 6 fold-periods that the search already produced.

```
PBO            : 0.100
in-sample best : +0.810
out-of-sample  : +0.198
```

**0.100, not high.** For reference, G-4's deliberately-overfit control scored **0.262** on PBO
— and was caught by its **deflated Sharpe (0.234)**, not by PBO. So a low PBO was never
strong evidence on its own, and the prediction was simply wrong. That is the fourth claim
overturned by running it this week and the cleanest kind: stated in advance, in writing.

### Why the low PBO is a weak endorsement, not a result

PBO is **relative**. It asks whether the in-sample winner stays above the **median**
configuration out-of-sample. **Eleven of the fourteen configurations lose money.** Beating the
median of a field of losers is a low bar, and clearing it says nothing about whether the field
contains an edge at all.

Both numbers are needed, and only one of them came back clean.

### The deflated Sharpe is **undefined**, and that is the real finding

```
survivor's per-period Sharpe         : +0.397
variance of Sharpe across 14 trials  : 0.0862
deflated Sharpe                      : nan
```

The multiple-testing-aware test — the one that actually caught the G-4 control — **cannot be
computed at 6 periods.** The skew and kurtosis of a six-point sample are not stable enough for
the correction to mean anything, and the function correctly refuses rather than returning a
number that looks like an answer.

**The analysis has run out of resolution before the strategy ran out of candidates.** No
amount of further parameter searching fixes this: it needs **finer periods**, which means
capturing per-month or per-trade returns rather than six folds, so the deflated Sharpe has
enough observations to be defined.

### What is true about the survivor now

- **Not disproven.** It passed the fold test (5/6), stayed inside the 2.8% drawdown, and did
  not fail PBO.
- **Not established.** 81 trades, over 6 coarse periods, in a field where 11 of 14 variants
  lose. The deflated Sharpe — the test that would settle it — is undefined.
- **Still suspect.** 73% of its total from one fold remains a fact about it, and D-049 showed
  exactly this pattern in the 240-minute window before the fold test killed it.

### The honest position

`pullback 0.5-0.9` is the first configuration in this whole thread to survive a gate rather
than fall at one. It deserves the finer test; it has not earned anything more than that. The
next step is **not** to trade it, size it, or search around it — it is to re-run the backtest
capturing **monthly returns**, which turns 6 periods into ~66 and makes the deflated Sharpe
defined.

Stated in advance, again, so it can be checked: **at monthly resolution the deflated Sharpe
will still be below 0.95, and the fold test's 5/6 will look less impressive than it does now.**

---

## D-052 — The rollover moves with New York DST. **D-046's "21:00 UTC" is half wrong**

**Date:** 2026-11-16
**Status:** Accepted. Supersedes D-046's *timing*, keeps its finding. The cost model has a
**systematic flaw** as a result.

### What the store looked like once it was no longer EDT-only

The sampler ran for a month and the store now spans **both** DST eras — 90,242 samples,
24/24 hours, 2026-10-16 → 2026-11-13. Splitting at the US DST boundary (2026-11-01) and asking
the same question D-046 asked:

```
EDT era (before Nov 1)            EST era (Nov 1 onward)
pair      h21 med/p90               h21 med/p90      h22 med/p90
EURUSD   9.20 / 12.00  <- blowout   1.10 / 1.10      6.50 / 9.00   <- moved here
GBPUSD  10.80 / 15.00               1.20 / 1.30     11.20 / 15.00
AUDUSD  12.00 / 14.30               1.20 / 1.30      5.90 / 11.20
USDCAD   8.90 / 12.00               1.20 / 1.30      9.40 / 14.40
EURJPY   9.30 / 13.50               1.70 / 4.00      9.25 / 12.30
```

**The blowout moved from hour 21 to hour 22 when US DST ended.** It is not a fixed UTC hour.

### What D-046 got right, and what it got wrong

**Right:** the rollover is genuinely the expensive window, ~8–11× the calm hours, across all
six pairs. That measurement stands and is now confirmed on 90k samples rather than 1,335.

**Wrong:** "the rollover is 21:00 UTC". That was derived from data collected **entirely during
EDT**, and generalised to the year. The rollover tracks the broker's **17:00 New York** anchor
— which is 21:00 UTC in EDT and 22:00 UTC in EST. D-046 stated a UTC hour for a phenomenon
that does not have one.

**This is the same error as D-045 and D-046, one level deeper.** D-045 sampled one *hour* and
generalised to another; D-046 sampled one *era* and generalised to the year. Each time the
mistake is a claim wider than the data, and each time it read as obvious from the sample in
front of me.

### The consequence: `MeasuredSpreadLookup` blends two regimes

`costs/measured_spread.py` buckets samples by **hour-of-day UTC**. That is now known to be the
wrong key, and the damage is concrete:

| | EDT reality | EST reality | all-time bucket |
|---|---|---|---|
| EURUSD h21 | 9.20 | 1.10 | **1.10 / 5.40 / 14.60** (med/p90/worst) |
| EURUSD h22 | 1.10 | 6.50 | **4.40 / 8.80 / 11.80** |

The model charges a **blend of two eras that never coexist**. In any given week it:
- **understates** the rollover cost, because half the bucket's samples come from the era where
  that hour is calm; and
- **overstates** the calm hour adjacent to it.

So **D-048's cost figures are approximate in a way I did not know when I wrote them.** The
direction of the headline still holds — the flat model understated the spread badly and the
rollover is real — but the measured model is not yet the exact instrument it was presented as.

**The fix follows D-034's lesson**: the broker's day boundary follows New York, so the rollover
does, and the profile must be bucketed by the **schedule anchor**, not by UTC hour. That is a
change to `MeasuredSpreadLookup` and to the sampler's bucketing, not a new measurement.

### Two operational findings from the same mount

1. **The sampler died on 2026-11-13 21:54 UTC** — the same revoked-credential failure that
   blocked this session's backtest. Both jobs depend on one token, and when it lapsed **nothing
   said so**.
2. **The failure message is actively misleading.** The quiet job reports
   `COLLECTED NOTHING (market closed?)` for *both* a closed market and a connect failure. It
   kept printing "market closed?" for three days while actually failing to authenticate. A
   message that names the wrong cause is worse than no message: it is the same defect class as
   D-045's headline — a confident label over an unmeasured cause.

A prior agent run had already flagged the structural version of this: *"there is no proactive
refresh — auth is a manual 30-day chore that fails silently."* `scripts/openapi_refresh.py`
now exists (added this session) and is the missing piece, but nothing calls it on a schedule.

### What is not in doubt

- The rollover is real, expensive, and ~8–11× calm hours — now on 90k samples
- It moves with New York DST
- The flat cost model understates it badly (D-048's headline)
- The store is complete at 24/24 hours, so this can be fixed by re-bucketing rather than by
  waiting for more data

---

## D-053 — Stage 1 answer: trend context does not help, and the sample is the binding constraint

**Date:** 2026-11-16
**Status:** Accepted. The look-ahead-safe machinery stands; the **filter does not earn its
place**. Stage 2 (dropping to M15) is now recommended for a *different* reason than the one
that motivated it.

### The measurement

`scripts/trend_filter_impact.py` — the D-050 best pattern, parameters **fixed**, with only the
D1 filter varying. Measured spreads, R-4.4 deferral, same admission gate as D-049/D-050.

| filter | trades | net | folds+ | worst DD | verdict |
|---|---|---|---|---|---|
| **no filter (D-050 best)** | **81** | **+109.64** | 5/6 | 2.5% | **ADMIT** |
| D1 ema50 slope+side | 34 | +50.47 | 4/6 | 1.4% | reject |
| D1 ema20 slope+side | 43 | +47.28 | 5/6 | 1.5% | reject |
| D1 ema100 slope+side | 29 | +64.94 | 5/6 | 1.2% | reject |
| D1 ema50 slope only | 34 | +50.47 | 4/6 | 1.4% | reject |
| D1 ema50 side only | 38 | +55.73 | 4/6 | 1.4% | reject |
| D1 ema200 slope+side | 30 | +63.58 | 5/6 | 1.2% | reject |

**Every filtered variant loses between 41% and 57% of the net**, and every one drops below the
60-trade minimum — so none can even be evaluated on its own terms.

*(The baseline reads +109.64 here against D-050's +84.31. Not a change in the strategy: the
spread profile grew from 14/24 hours and 4,225 samples to **24/24 and 90,242**, so fewer hours
fall back to the flat preset. The comparison within this table is like-for-like.)*

### What the filter genuinely did

It is not useless, and the honest read has to say so:

- **Per-trade net improved**: baseline 1.35 NZD/trade → **2.24** at ema100 and **2.12** at
  ema200. The filter *is* selecting better trades.
- **Drawdown improved consistently**: 2.5% → **1.2–1.5%** across every variant.
- **Fold consistency held or improved**: 5/6 for ema20, ema100, ema200.

So the filter does exactly what it claims — fewer, safer, higher-quality trades. **It simply
removes good trades along with bad ones, and it removes them faster than it improves them.**

### The real answer: the pattern is under-powered, not mis-directed

At H4 across six pairs over 5.5 years the pattern produces **81 trades total** — about
**15 per pair per decade**. That is the constraint. A filter can only *remove* signals, so
applying one to a strategy with 81 observations cannot produce a verdict; it can only produce a
smaller, unjudgeable sample.

This is the same wall D-051 hit from the other side. There, 6 fold-periods made the deflated
Sharpe `nan`. Here, 81 trades make a filtered variant unadmittable. **Both are resolution
failures, and neither is fixable by another parameter sweep.**

### So Stage 2 is recommended — for the reason the data gives, not the one I assumed

I originally framed dropping to M15 as *"M15/H1 is where the research says filtered entries
work"*. The measurement says the useful part is different and simpler: **M15 produces roughly
16× the bars, which is the only thing that would let any of this be tested at all.**

The cost argument against lower timeframes (D-052's context: spread is 12.7–21.7% of a median
M15 bar against 3.2–5.4% on H4) is unchanged and still real. But a strategy that cannot be
measured has no expected return to compare against those costs, so the measurement problem
comes first.

**Stated in advance, so it can be checked:** at M15 the pattern will produce enough trades for
the deflated Sharpe to be defined, and it will still not clear it. The value of the exercise is
to replace "we cannot tell" with a number, not to find an edge.

### What stands regardless

- The look-ahead-safe alignment (`core/timeframe_context.py`) — tested, and reusable for any
  future multi-timeframe work
- The `TrendFilter` itself — correct, tested, and **not adopted**; the fold and per-trade
  evidence says it works and does not pay
- **D-052's DST finding** — the cost model needs re-bucketing by the New York schedule anchor
  before its numbers can be called exact

---

## D-054 — The profile is keyed on New York, and the rollover is one clean bucket

**Date:** 2026-11-16
**Status:** Accepted. Implements D-052. The cost model's inputs are now correct; its numbers
change.

### What was wrong

`SpreadProfile` bucketed samples by **hour-of-day UTC**. D-052 showed the rollover follows the
broker's **17:00 New York** anchor, so it sits at 21:00 UTC in EDT and 22:00 UTC in EST — two
different UTC hours. A UTC key therefore split one phenomenon across two buckets, each of
which mixed the rollover with a genuinely calm hour:

| | what the UTC key produced | what is true |
|---|---|---|
| hour 21 | 1.10 median / 5.40 p90 | 9.20 in EDT, **1.10** in EST |
| hour 22 | 4.40 median / 8.80 p90 | 1.10 in EDT, **6.50** in EST |

So the model **understated the rollover** — the expensive hour was diluted by the era in which
it is calm — and **overstated the calm hours** beside it.

### The fix

Samples are now keyed on **New York local hour and weekday**. The UTC columns are retained and
explicitly labelled legacy; they are not the lookup key. `MeasuredSpreadLookup` converts the
moment to the session timezone before matching, so a 21:00-UTC sample from summer and a
22:00-UTC sample from winter land in the same bucket — which is the property that was missing.

**The migration needs no new data.** `ts` is stored, and the New York hour is a pure function
of it, so an existing store is backfilled on open. Idempotent, and it reports how many rows it
converted so a fresh store is distinguishable from a converted one.

### Verified against the real store

A copy of the 90,242-sample NAS store, migrated:

```
rows backfilled  : 90242
NY hours covered : 24/24
```

And the payoff — the rollover as a single bucket, against its neighbours:

```
pair      NY 17:00 median / p90      n
EURUSD        7.00 / 12.00         479
GBPUSD       11.10 / 15.00         497
USDJPY        3.20 /  8.30         308
AUDUSD        8.10 / 13.80         589
USDCAD        9.20 / 13.30         336
EURJPY        9.30 / 13.20         529

EURUSD   NY 15:00  1.10     NY 16:00  1.10
         NY 17:00  7.00  <- the rollover, and nothing else
         NY 18:00  1.10     NY 19:00  1.10     NY 20:00  1.10
```

**The spike is confined to exactly one hour**, where before it was smeared across two. That
sharpness is the evidence the key is now right: a correct key does not need a wide window to
catch the effect.

### Consequence

D-048's cost figures were computed with the blended key, so they are **approximate** and now
superseded in detail. The direction is unchanged and in fact strengthened — the flat model
understated the rollover, and so did the blended measured model. **Any cost figure produced
before this commit should be recomputed rather than quoted.**

### Also fixed: the sampler named the wrong cause

`sample_spread_quiet.py` reported `COLLECTED NOTHING (market closed?)` for **three** distinct
situations. Two bugs sat behind it:

1. **The return value of `profile_spread.main()` was discarded.** It returns 1 for "could not
   connect" and 2 for "could not load .env", and the caller dropped it on the floor — so a
   three-day authentication outage printed a closed-market message and read as a quiet weekend.
   The failure code is the *only* thing that distinguishes a broken connection from a shut
   market, and it was being thrown away.
2. **The message named one of three causes.** A shut market is expected, a quiet window is
   unremarkable, and a failed connection is an incident.

Now: a non-zero code reports `FAILED — <reason>` with the credential hint; and with a clean
exit, zero samples resolve to `market closed (weekend) — expected` or `CONNECTED BUT NO TICKS
— market is open, so this is UNEXPECTED`, decided by `is_market_open()` (weekend-aware, anchored
on New York, holidays explicitly *not* claimed).

**A message that names the wrong cause is worse than no message** — it is the same defect class
as D-045's headline and D-052's blended bucket: a confident label over an unexamined cause.

---

## D-055 — M15 closes the resolution problem, and the answer is no

**Date:** 2026-11-16
**Status:** Accepted. D-051's `nan` is resolved. **D-053's prediction is confirmed.** The
pattern has no edge, and that is now a *measured* statement rather than an absence of one.

### What M15 fixed, and what it did not

M15 gives **59,999 bars per pair** (the server cap), 2024-06 → 2026-11 — about **7× the H4
bar count**. It did exactly what D-053 said it would: the pattern produces **1,192 trades**
against 81, so the sample is finally large enough to judge.

But the *fold* structure was still six periods, so the deflated Sharpe would have been `nan`
again. `scripts/m15_resolution.py` re-buckets the same trades by **calendar month**: **30
months** is enough for the correction to be defined.

### The result

```
variant               trades       net   months+  median/mo
default                 1192   -378.34    9/30       -13.57
volume 2.0               601   -100.89   12/30        -2.78
pullback 0.5-0.9         625   -180.37    8/30        -7.83
no volume gate          2042   -629.98    7/30       -23.40
```

**Every variant loses, and every one loses in the majority of months** — between 18 and 23 of
30 months are negative.

```
PBO            : 0.020
in-sample best : -0.170
out-of-sample  : -0.202

deflated Sharpe : 0.003        (was `nan` at 6 periods)
monthly Sharpe  : -0.154
skew / kurtosis : -3.363 / 0.125
```

**The deflated Sharpe is now defined, and it is 0.003** — indistinguishable from zero, and
below 0.5, which means the evidence points at a true Sharpe *at or below* zero rather than
merely failing to prove one above it.

**D-053's prediction, recorded before any of this ran: *"the deflated Sharpe will become
defined and will still not clear."* It is defined, and it does not clear.**

### The PBO is low and that means nothing here

PBO 0.020 looks like a pass and is not one. PBO asks whether the in-sample **best** stays
above the **median** out-of-sample — and here the in-sample best is itself **negative**
(−0.170). Being the best of a field in which everything loses is not an achievement. This is
the same trap D-051 flagged, now with enough periods to see it clearly: **PBO is relative, and
a relative test cannot detect the absence of an edge when the whole field lacks one.**

### On volume, stated carefully

At M15 the volume gate is **monotonic**: no gate −629.98 → default (1.5) −378.34 → volume 2.0
−100.89. Tightening it consistently reduces the loss, which suggests the gate is filtering
something real — the trades it removes are net-negative.

**But it is not monotonic at H4** (no gate −287.31, 1.2 −114.81, 1.5 −386.76, 2.0 +73.82), and
that inconsistency is the honest finding: the relationship is not stable across timeframes.
Volume carries *some* information; it does not carry an edge, and the pattern's costs exceed
whatever it carries in every configuration tried.

### The shape of the whole enquiry

| timeframe | trades | best net | verdict |
|---|---|---|---|
| H4 | 81 | +84.31 (D-050, before the cost fix) | could not be judged |
| H4, corrected costs | 81 | +109.64 | admitted, then failed the filter test (D-053) |
| **M15** | **601–2,042** | **−100.89** | **negative, and now measurable** |

The pattern is not mis-directed, and it is not under-powered any more. **It is unprofitable.**
Every mechanism-level explanation was tested and each one was real but insufficient: the cost
model was 53% too optimistic (D-048), the rollover is 7–11× (D-052/D-054), trend context helps
per-trade but not in total (D-053), and volume filtering reduces the loss without reversing it.

### What is now settled

- The **infrastructure** is correct and reusable: measured spreads keyed on the broker's
  session, R-4.4 enforced in one place, look-ahead-safe multi-timeframe alignment, a symbol
  cache so backtests need no token, and fold/monthly scoring that has now killed four
  candidates including three of mine.
- **The pattern is closed.** Not "promising but unproven" — measured, on 30 months and 1,192
  trades, with the multiple-testing correction applied and the cost model corrected.

### What is not

A different *family* of strategy, tested on this harness. The harness is the durable output of
this work; the compression-pullback pattern is not. Any candidate from here must clear the
gate that killed this one: positive in a majority of periods, no period beyond the soft halt,
enough trades to judge, and a deflated Sharpe that clears 0.95 with the trials declared.

---

## D-056 — Time-series momentum: the first positive 21-year result, and still not tradeable

**Date:** 2026-11-17
**Status:** Accepted. **Fails the gate**, but it is the first candidate that is not simply
losing money — and its best look-back lands exactly where the research said it would.

### The capability that had to exist first

The engine could not express trend following at all. `if open_trade is not None: continue` meant
that while a position was open, signals were **not even evaluated**, so the only exits were
price and time — and a trend system's defining exit is *the trend flipping*.
`BacktestConfig.exit_on_reverse` closes on an opposite signal and falls through, so the same
signal can open the other way (a flip, not a flat exit). Off by default; all prior results
unchanged.

The subtle part: the reversal exit needs a signal while a position is open, and the obvious
implementation calls `on_bar` a second time — which would advance a **stateful** strategy twice
per bar. The compression-pullback pattern counts bars while waiting, so that would have
silently corrupted it. `signals` is computed at most once per bar and reused, with a
counting-strategy test asserting it. A flat signal is explicitly **not** a reversal: treating
silence as an exit would close every position a strategy stopped talking about.

### The strategy

Long if the look-back return is positive, short if negative, hold until it flips. No filters, no
confirmation, no thresholds to tune — deliberately the simplest thing that could work, because
if a family this plain cannot survive the costs, the lesson is about the costs.

### The result (D1, 21 years, ~250 monthly periods)

| variant | trades | net | months+ | worst DD | Sharpe |
|---|---|---|---|---|---|
| 12mo, daily | 1,030 | −786.71 | 81/223 | 96.2% | −0.021 |
| 12mo, monthly | 361 | −1,566.42 | 66/187 | 140.6% | −0.050 |
| **6mo, daily** | **1,458** | **+895.05** | 103/240 | **128.6%** | +0.023 |
| 6mo, monthly | 423 | −743.39 | 81/212 | 142.1% | −0.021 |
| 3mo, daily | 2,076 | −398.18 | 94/252 | 120.4% | −0.009 |
| 12mo, deadband 1% | 491 | −1,190.18 | 71/209 | 115.5% | −0.032 |
| 12mo, deadband 3% | 336 | −1,934.64 | 50/165 | 153.4% | −0.058 |

**Six of seven lose money over twenty-one years.** One is positive: 6mo daily, +895.05 on 1,700
— about **+53% over 21 years, roughly 2%/year**.

### Two reasons it still fails, and both are decisive

**1. The drawdowns exceed 100% — that is ruin, not a drawdown.** Every variant, including the
positive one, has a worst drawdown above 100%: a cumulative loss larger than the account. On
1,700 at 0.01 lots the **10%/15% kill switch (D-010) would have stopped every one of them** long
before. Reporting these as percentages understates what they are; a figure above 100% means the
account is gone.

Risk-adjusted, the best variant earns **895 of net against 2,186 of maximum drawdown** — a
return/drawdown ratio of **0.41 over twenty-one years**, or roughly 0.02/year. That is not a
marginal edge; it is noise with a positive mean.

**2. The deflated Sharpe is 0.428**, against the 0.95 the gate requires, with the seven trials
declared. Not close.

### What is genuinely interesting: the look-back peak is where the research said it is

The research anchor reads: *"post-cost FX momentum returns **increase** as you lengthen the
look-back to **~6 months**."*

```
3mo   -398.18
6mo   +895.05     <- the only positive, and the peak
12mo  -786.71
```

**The peak is at six months**, exactly where the literature puts it, and it is the only
configuration that makes money. That is a real — if weak — out-of-sample confirmation of a
published effect, arrived at without tuning towards it: the look-backs were chosen from the
research *before* the run.

It is also why the result is worth recording rather than discarding. The family is not noise in
the sense the compression-pullback pattern was. It is a genuine effect whose magnitude, at
retail costs and this sizing, is smaller than its own drawdown.

### A modelling limitation that makes the costs optimistic

**The measured spread model is entirely inert for D1.** The profile covers 2026-10-16 →
2026-11-13; the D1 history ends **2026-10-14**. So **0 of 6,061** D1 bars have a measured
bucket, every lookup falls back to the flat preset, and the two "models" in the run are the
same numbers.

Two consequences, stated rather than glossed:

1. **Every D1 figure above uses calm-hour spreads.** The rollover — 7–11× wider (D-052/D-054) —
   is not charged at all. The true costs are higher, so the positive variant is an **upper
   bound**.
2. **The D1 close coincides with the rollover.** Every D1 bar's stamp is at NY hour 17, so a
   system trading the daily close trades at the worst spread of the day, and R-4.4's filter
   cannot be applied to D1 at all because *every* entry falls inside the window. A real D1
   system would time entries away from 17:00 New York; the engine's enter-at-bar-close
   convention cannot express that. **This is now the largest known distortion in the backtester
   and it lands squarely on the timeframe the research rates highest.**

### What this changes about the plan

The next infrastructure item is **entry timing**: let a strategy choose when within the bar to
enter, so a D1 system is not forced to trade the rollover and R-4.4 becomes applicable to it.
Until that exists, D1 results cannot be trusted in either direction — the costs are too low
(no measured rollover) and the entry moment is pathological.

The family is worth revisiting **after** that fix, not before. The look-back peak says there is
something there; the drawdown says it is not tradeable as sized; the cost model says we do not
yet know what it costs.

---

## D-057 — Entry timing works; it just doesn't rescue anything, and the 21-year result was era-dependent

**Date:** 2026-11-17
**Status:** Accepted. The fix is correct and worth keeping. **D-056's positive result is
withdrawn** — it does not survive being restricted to the recent period.

### The fix

`run_backtest(..., signal_bars_by_symbol=...)` decouples the **signal** timeframe from the
**execution** timeframe. The strategy is driven by the signal series — fed only bars that had
already **closed**, via the look-ahead-safe `HigherTimeframeSeries` — and its latest view is
applied to every execution bar until it changes. Fills happen on the execution bars, at their
own moment.

It was needed because of a hard problem with D1: every D1 bar's stamp is at **NY hour 17**, the
rollover, so entering at a D1 close pays the worst spread of the day; and the *next* D1 bar
opens at that same instant, so no reordering of D1 bars avoids it. Only a shorter execution bar
can.

**It works, and the unit test pins the point**: the same D1 signals, executed on H4 instead of
D1, drop the entry spread from **9.0 pips to 1.0**. Nothing about the strategy changed.

Two details: `signals_seen` counts *signal* bars, not execution bars (one D1 view spans six H4
bars, so counting each would inflate it by the ratio), and the strategy is called once per
signal bar — asserted, since a D1 strategy speaking once per H4 bar would advance its own state
six times too often. Opt-in and default-off: absent or `None` gives byte-identical results.

### What it did not do

**It made the results slightly worse, not better.** Over an identical window:

| variant | D1 fill | H4 fill |
|---|---|---|
| 12mo, monthly | **−474.93** | −754.49 |
| 12mo, daily | −666.06 | −858.84 |
| 3mo, daily | −613.45 | −887.63 |
| 6mo, daily | −1,385.62 | −1,494.08 |
| 6mo, monthly | −1,725.93 | −1,893.87 |

Consistently worse, across every variant. **Costs were not the binding constraint here** — which
is what the fix assumed. A slightly later entry adds trades (432 against 402) and each pays its
own spread, and over 5.5 years that difference is adverse. The rollover spread was a real
distortion, but it was not what was making TSMOM lose.

### The finding that actually matters: D-056's positive result was era-dependent

**This is the reason the two runs had to share a window.** D1 history reaches back to 2005 and
H4 only to 2021, so "H4 is worse" could simply have meant "2021–2026 was worse". Restricting
**both** to 2021-04 onward settles it:

| 6mo daily | window | net |
|---|---|---|
| D-056 | 2005–2026 (21 years) | **+895.05** |
| D-057 | 2021-04–2026-10 (5.5 years) | **−1,385.62** |

**The same configuration, the same strategy, the same parameters: positive over twenty-one
years and badly negative over the last five and a half.** The profit came from the earlier
period.

**D-056's +895 is withdrawn as evidence of an edge.** It was a whole-sample number, and
whole-sample numbers are exactly what D-050 and D-055 taught us not to trust. The look-back peak
at 6 months was real *within that sample*; it does not survive the sample being split.

This is also the same failure shape as D-050: **a sign set by the era rather than by the setup.**
That pattern has now killed two families, and it is the single most reliable way a result in
this project has turned out to be wrong.

It is consistent with the literature's own finding that FX momentum has **decayed** — the effect
is documented and has weakened. A retail bot reading the 2005–2020 literature would be trading
an edge that is no longer there.

### One more note: the deflated Sharpe is `nan` again, for a new reason

Not too few periods this time — the monthly returns are **severely negatively skewed** (the
skew enters the correction's denominator, and with a negative Sharpe the product can push it
below zero, at which point the correction is undefined). That is a real property of the return
distribution rather than a resolution problem, and the function correctly refuses.

### Where this leaves the search

- **Two families tested, two closed.** Compression-pullback: no robust edge. Time-series
  momentum: an edge that existed historically and does not survive the recent period.
- **The infrastructure is now substantially better than when the search started**: correct
  measured spreads on the broker's session anchor, R-4.4 enforced in one place, look-ahead-safe
  multi-timeframe *filtering* and *execution*, a symbol cache, a reversal exit, and fold/monthly
  scoring that has now killed five candidates including four of my own claims.
- **The next candidate should be chosen on the strength of the recent period**, not the long
  history. Anything that only works on 2005–2020 is untradeable now, and the harness should
  default to reporting the recent window *alongside* the full sample rather than instead of it.

---

## D-058 — A silent fallback made three runs lie about their costs, and D-057's stated cause was wrong

**Date:** 2026-11-17
**Status:** Accepted. **D-057's cause is corrected.** The affected results are optimistic and
need re-running.

### The bug

D-054 re-keyed the spread profile on New York and changed `MeasuredSpreadLookup.from_store` to
read the new columns:

```python
rows = connection.execute("SELECT symbol, ny_hour, ny_weekday, pips FROM spread_samples ...")
except sqlite3.OperationalError:
    return cls()          # "not a profile store"
```

**The store on the NAS still has the old schema** — `['symbol','ts','hour','weekday','pips']`,
no `ny_hour`. So the query raised `OperationalError` on **every** read, the `except` swallowed
it, and an **empty lookup** came back.

An empty lookup behaves exactly like "this store has no data": every `spread_pips` call falls
through to the flat default. So a run that said **`measured`** was really **flat**, and nothing
said so.

### What it affected

| run | when | cost model actually used |
|---|---|---|
| D-048 | before the NY change | measured — **correct** |
| D-053 | before the NY change | measured — **correct** |
| **D-055 (M15)** | after D-054 | **flat, labelled measured** |
| **D-056 / D-057 (TSMOM)** | after D-054 | **flat, labelled measured** |

### D-057's stated cause was wrong

D-057 explained the inert model as: *"the profile covers 2026-10-16 → 2026-11-13; the D1 history
ends 2026-10-14; so 0 of 6,061 bars have a measured bucket."*

That reasoning is **wrong**, and the check that produced it was measuring the wrong thing — it
called `lookup()`, got `None` for every bar, and concluded the *dates* were uncovered. The real
cause was that the store could not be read at all.

**The profile does not expire.** Its key is hour-of-day, so an all-hours store covers **any**
date — including 2005. With the read fixed, coverage over the D1 history is **100%**, not 0%.

That matters beyond the explanation: it means the D1 backtests *should* have been charged the
rollover spread on every entry all along. Fixing the read makes D1 results **worse**, not better.

### The fix

`from_store` reads **both schemas**: if `ny_hour` is absent it derives the bucket from `ts`,
which is stored in every version and is a pure function. A store that exists can no longer read
as empty.

Verified against the real NAS store:

```
hour buckets read            : 144      (was 0)
hour+weekday buckets         : 719
coverage, D1 / H4 / M15      : 100% / 100% / 100%
EURUSD at NY 13:00           : 1.10 pips
EURUSD at NY 17:00           : 5.30 pips   <- the rollover, and it was being charged as 1.10
```

### The pattern, for the fifth time

| | a confident label over an unexamined cause |
|---|---|
| D-045 | "the rollover is not expensive" — hour 21 unsampled |
| D-052 | "21:00 UTC" — one DST era generalised to the year |
| D-054 | `COLLECTED NOTHING (market closed?)` — a discarded return code |
| D-057 | "0% coverage" — a swallowed `OperationalError` |
| **D-058** | **"measured" — a store that would not read** |

Four of the five are in code I wrote. **The common shape is not a wrong calculation but a
swallowed signal**: something failed, the failure was absorbed, and the output named a plausible
cause instead. `except ...: return cls()` is the same mistake as `except: pass`.

The guard added in the same commit — a warning when the measured model covers under 5% of the
period — would have caught this. It was written *before* the cause was understood, for a
different reason, and it is the right shape: it checks the property the label claims, rather
than trusting the label.

### Consequence

**D-055's M15 results and D-056/D-057's TSMOM results used flat (optimistic) costs.** The
direction of each conclusion is unlikely to change — both were already failing on drawdown and
period-consistency — but the figures are not trustworthy as stated and should be re-run before
being quoted. Any *future* run now gets the measured model by default, which is the first time
that has been true since D-054.

---

## D-059 — With the costs actually applied, the only positive result is gone

**Date:** 2026-11-17
**Status:** Accepted. **The trend family is closed twice over.** The entry-timing fix helps a
little and cannot rescue it.

### The corrected 21-year run

D-058 fixed the silent fallback that made the measured model read as empty. Re-running D-056's
configuration with costs that actually apply:

| variant | flat (D-056) | **corrected** | change |
|---|---|---|---|
| 12mo, daily | −786.71 | **−1,867.38** | −1,081 |
| 12mo, monthly | −1,566.42 | **−1,958.18** | −392 |
| **6mo, daily** | **+895.05** | **−663.88** | **−1,559** |
| 6mo, monthly | −743.39 | **−1,187.70** | −444 |
| 3mo, daily | −398.18 | **−2,597.73** | −2,200 |
| 12mo, deadband 1% | −1,190.18 | **−1,705.30** | −515 |
| 12mo, deadband 3% | −1,934.64 | **−2,288.38** | −354 |

**The project's only positive result — 6mo daily at +895.05 — is −663.88 once the rollover
spread is charged.** It was reported in D-056 as the first real signal, withdrawn in D-057 for
being era-dependent, and now it turns out it was never costed either.

**Two independent reasons the same number was wrong.** D-057 caught one by splitting the sample;
D-058 caught the other by noticing the cost model was inert. Neither check was in place when the
claim was made, and both are in place now.

The drawdowns worsened with the costs too — 6mo daily from 128.6% to **177.3%**, which is ruin
by any reading.

### The entry-timing question, now answerable

D-057 could not settle whether executing on H4 helped, because the costs were flat and the
rollover charge was therefore absent — and the rollover charge is the *entire* reason the fix
exists. With costs corrected, over an identical window:

| variant | D1 fill | H4 fill | |
|---|---|---|---|
| 12mo, daily | −959.81 | **−870.71** | H4 better |
| 12mo, monthly | **−552.32** | −755.47 | D1 better |
| 6mo, daily | −1,841.10 | **−1,498.76** | H4 better |
| 6mo, monthly | −1,850.09 | **−1,896.22** | H4 better |
| 3mo, daily | −1,170.05 | **−899.07** | H4 better |
| 12mo, deadband 1% | **−953.94** | −1,014.37 | D1 better |
| 12mo, deadband 3% | **−635.13** | −774.71 | D1 better |
| **totals** | **−7,962.44** | **−7,709.31** | **H4 better by 253** |

**H4 execution wins on the total and on 4 of 7 variants — about 3%.** So the fix is real and
directionally right: avoiding the rollover fill is worth something, and it now shows up because
the cost it avoids is finally being charged.

**But it cannot rescue a family with no edge.** A 3% cost improvement on a strategy losing
thousands of NZD is not a strategy. The fix's value is as *infrastructure* — it makes D1
backtests honest and it generalises to any signal/execution split — not as a rescue.

### The trend family, closed

Every route has now been tried and every one failed for a reason that was verified rather than
assumed:

| check | result |
|---|---|
| Whole sample | +895.05 — **withdrawn**, era-dependent (D-057) |
| Recent window | −1,386 (D-057) |
| Corrected costs, full sample | −663.88 (this entry) |
| Corrected costs, recent | −1,499 (this entry) |
| Look-back sweep | peak at 6 months, matching the literature — real, and too small |
| Execution timeframe | H4 3% better; both catastrophic |
| Drawdown | 177% — ruin, the kill switch would have stopped it |

The **6-month peak** remains the one genuine finding: the effect is real, it is where the
literature says it is, and at retail costs and this sizing it is smaller than its own drawdown.
That is a much narrower claim than D-056 made, and it is the one that survives.

### What this says about the process

Three consecutive entries — D-056, D-057, D-058 — were needed to get one family's answer right,
and each correction came from a check that was not in place when the previous claim was made.
The infrastructure now has:

- **two-window scoring**, so a whole-sample figure cannot decide on its own (D-058)
- **a coverage warning**, so a "measured" label that measures nothing says so (D-058)
- **a schema-tolerant read**, so a store that exists cannot read as empty (D-058)
- **a stated recent-window requirement** in the admission gate

The next family is the first that will be judged by all four at once.

---

## D-060 — Carry is the first family with a real edge, and it is blocked by the metric, not the market

**Date:** 2026-11-17
**Status:** Accepted. **The first positive, non-era-dependent result in the project.** Not yet
admissible — and the reason is the deflated Sharpe's own applicability, not carry's returns.

### The result (D1 signals, 21 years)

| variant | full sample | | recent 5y | | |
|---|---|---|---|---|---|
| | net | DD | net | DD | |
| carry, monthly | **+3,054.14** | 81.0% | **+3,067.57** | 12.7% | |
| carry, daily | +2,936.18 | 75.6% | +2,798.60 | 11.4% | |
| carry, tight stop | **+3,132.81** | 85.8% | +2,490.68 | 18.8% | |
| carry, wide stop | **+3,300.44** | 49.8% | +2,519.34 | 8.9% | |
| carry, deadband 0.5 | +1,261.28 | 24.5% | +1,023.32 | 5.4% | |

**Every variant is positive over twenty-one years *and* in the recent window.** That is the
first time either has been true here. On 1,700, +3,300 is roughly **+194% over 21 years**, or
about **5%/yr** — not spectacular, but real, and unlike TSMOM it does not depend on the sample
being chosen carefully.

**The two-window test therefore does not reject it.** D-056's signature — profitable
historically, losing recently — is absent: the recent window is positive in every variant.

### The blocker is the deflated Sharpe, and the reason is the bucketing

Every variant is rejected with **`deflated Sharpe undefined`**, and the cause is mechanical:

```
denom = 1 - skew*sr + (kurt-1)/4 * sr^2
```

Carry's monthly series has a **negative kurtosis** (about −0.4 on 87 months), because a
low-turnover strategy produces many months holding one trade and a few holding several — a
spiky, thin-tailed distribution. With a large skew as well, the denominator goes deeply
negative and `probabilistic_sharpe_ratio` returns `nan` **by design**.

**That is a property of monthly bucketing applied to a low-turnover family, not a property of
carry.** The correction is refusing to produce a number for a distribution it was not designed
for, which is the right behaviour and the wrong instrument here.

### The drawdown gate is a genuine failure, and it is the one the literature predicts

Full-sample drawdowns run **24.5% to 85.8%** — far beyond the 10% soft and 15% hard halts. At
0.01 lots on 1,700 the kill switch would have stopped every variant.

This is not a modelling artifact; **it is what carry does.** The family's documented failure
mode is a crash — a basket earning a little each day and losing a great deal when the funding
currency rallies — and the return distribution is negatively skewed for exactly that reason.
The harness has reproduced the known shape of the risk.

Note what the recent window shows: drawdowns of **5.4% to 18.8%**, far gentler. That is not
evidence carry became safe; it is evidence **no carry crash has occurred in the last five
years**. A strategy judged only on the recent window would be judged on the one period in which
its defining risk did not appear.

### The sign inversion, briefly

The first carry run lost ~2,800 NZD at a 168% drawdown. The strategy had negated the broker's
swap values, so it held the **charged** side of every pair — and the test named "the sign
convention" asserted the same inverted reading and passed. It was caught only by checking
against the **engine's own P&L arithmetic**, which is the one place that settles it. See the
commit for the detail; the lesson is that a test written from the same wrong premise as the code
cannot catch the error.

### Verdict

**Carry is the first family worth continuing with.** It is positive, it is not era-dependent,
and its failure is on a gate that a low-turnover strategy cannot currently pass for mechanical
reasons.

Three things would need to be true before it could be called tradeable, and only one of them is
about carry:

1. **The deflated Sharpe needs a period structure that suits a low-turnover family** — per-trade
   or quarterly periods rather than monthly, so the correction is defined. *This is the next
   piece of work and it is about the metric.*
2. **The drawdown has to be managed, not accepted** — position sizing scaled to realised
   volatility, or a carry-specific exposure limit. A 50–86% drawdown is a real risk that the
   kill switch exists to refuse.
3. **The recent window must be treated with suspicion**, because it excludes the crash.

Of these, (1) is the blocker and it is solvable. (2) is a design problem with known approaches.
(3) is a standing caveat that does not go away.

---

## D-061 — The moments fix, and the first candidate to pass the gate

**Date:** 2026-11-17
**Status:** Accepted, **with a methodological caveat that matters more than the pass.**

### The bug that was blocking it

`moments()` returns `(mean, skew, kurt)`. Four call sites unpacked it as `(skew, kurt, _)`,
feeding the **mean** in as skewness. The correction's denominator is
`1 - skew*sr + (kurt-1)/4*sr²`, so a mean of 26 entering as a skew of 26 drove it to **−3.1** and
every deflated Sharpe came back `nan`.

Fixed in `validation/scoring.py`, `scripts/m15_resolution.py`, `scripts/pbo_survivor.py` and
`scripts/tsmom_search.py`. The correct form was already used in `validation/harness.py`,
`validation/metrics.py` and `tests/test_validation.py` — the Phase 4 code was right, and every
site I added got it wrong. **The convention was documented and tested; the callers were not.**

**This invalidates every deflated Sharpe computed outside the harness**: D-051's 0.003, D-055's
0.003, D-056/D-057's TSMOM figure. All superseded.

**And it means D-060's stated cause was wrong.** Carry's undefined DSR was blamed on a spiky
monthly distribution. The distribution was fine; the arguments were swapped. I reached that
conclusion from a probe that unpacked `moments` the same wrong way — so the probe **confirmed**
the bug rather than exposing it. Same failure as the carry sign test, in the same session: **a
check written from the same wrong premise cannot catch the error.**

### The first pass

With the correction actually computing:

| variant | full | | | recent 5y | | | |
|---|---|---|---|---|---|---|---|
| | net | months+ | DD | DSR | net | months+ | DD | DSR |
| carry, monthly | +3,054 | 16/44 | 81.0% | 0.977 | +3,068 | 7/14 | 12.7% | 0.995 |
| carry, daily | +2,936 | 16/44 | 75.6% | 0.970 | +2,799 | 6/10 | 11.4% | 0.990 |
| carry, tight stop | +3,133 | 22/87 | 85.8% | 0.977 | +2,491 | 7/16 | 18.8% | 0.995 |
| **carry, wide stop** | +3,300 | 13/27 | 49.8% | 0.987 | **+2,519** | **4/5** | **8.9%** | **0.980** |
| carry, deadband 0.5 | +1,261 | 6/15 | 24.5% | 0.963 | +1,023 | 3/4 | 5.4% | 0.927 |

**`carry, wide stop` PASSES the deciding window**: positive in 4 of 5 months, drawdown 8.9%
(inside the 10% soft halt), deflated Sharpe **0.980** against the 0.95 bar.

**This is the first candidate to pass any gate in this project** — after three families and
some twenty configurations, every one of which was rejected.

### Why the pass should not be read as a green light

Three things, and the third is the important one.

**1. It rests on eight trades.** The recent window contains 8 trades across 5 months. "Positive
in 4 of 5 months" is a statement about five observations. The deflated Sharpe corrects for the
number of *configurations* tried, not for a sample this thin.

**2. The full sample fails on drawdown for every variant** — 24.5% to 85.8%, against a 10% soft
and 15% hard halt. `carry, wide stop` passes the recent window while its own history contains a
**49.8%** drawdown.

**3. The recent-window rule is wrong for this family, and it passed anyway.** That rule was
introduced (D-058) to catch *decay* — TSMOM's edge existing historically and not now. It works
because decay shows up as the recent window being worse.

**Crash risk is the opposite shape.** A crash-prone family looks *better* recently when no crash
has occurred, so a rule that decides on the recent window is structurally biased in carry's
favour. `carry, wide stop` passes on a five-year period that, by the family's own history, has
not yet contained the event that defines its risk.

**The gate is not wrong to be satisfied — it is being asked the wrong question.** "Is this
better than its history?" and "has this survived its own worst case?" are different tests, and
only the first is implemented.

### What this means for the plan

The pass is real and it is thin, and the honest position is that **carry is the first family
worth continuing with, and the harness cannot yet tell us whether it is safe.**

Two things are now needed, in this order:

1. **A worst-case gate alongside the recent-window gate.** The full sample's drawdown is not
   noise to be outweighed by a good recent period — for a crash-prone family it is the most
   informative number there is. A candidate should have to survive its own worst historical
   episode, not merely its most recent five years.
2. **Drawdown management, then re-judge.** A 49.8% drawdown at fixed 0.01 lots is a sizing
   problem as much as a strategy problem, and volatility-scaled sizing is the standard answer.
   Whether carry survives *that* is a different question from whether it is profitable.

Only after both would a pass mean what it looks like it means.

---

## D-062 — The worst-case gate refuses carry, and says what to re-test at

**Date:** 2026-11-17
**Status:** Accepted. **D-061's pass is withdrawn.** Carry is not admissible at the size tested —
and for the first time in this project, a rejection comes with a number to act on.

### The result

| variant | recent window | | | | worst case | re-test at |
|---|---|---|---|---|---|---|
| | net | months+ | DD | DSR | full DD | |
| carry, monthly | +3,068 | 7/14 | 12.7% | 0.995 | 81.0% | 0.12× (acct ~13,764) |
| carry, daily | +2,799 | 6/10 | 11.4% | 0.990 | 75.6% | 0.13× (acct ~12,852) |
| carry, tight stop | +2,491 | 7/16 | 18.8% | 0.995 | 85.8% | 0.12× (acct ~14,591) |
| **carry, wide stop** | **+2,519** | **4/5** | **8.9%** | **0.980** | **49.8%** | **0.20× (acct ~8,462)** |
| carry, deadband 0.5 | +1,023 | 3/4 | 5.4% | 0.927 | 24.5% | 0.41× (acct ~4,158) |

**`carry, wide stop` still passes the deciding window** — positive in 4 of 5 months, 8.9%
drawdown, DSR 0.980. **And it is now refused**, because its own history contains a **49.8%**
drawdown against a 10% soft halt.

**D-061's pass is withdrawn.** It was a pass on the old gate, and the old gate was asking one
question where two were needed.

### The rejection is actionable

The gate reports the scaling that would bring the worst case inside the halt, and the account
size at which the tested lot would be safe:

- **`carry, wide stop` — re-test at 0.20×, or run 0.01 lots on ~8,462 rather than 1,700.**
- **`carry, deadband 0.5` — the cheapest to make safe at 0.41× / ~4,158**, though it also fails
  the deflated Sharpe at 0.927 and scaling does not change that (the DSR is scale-invariant).

At a survivable size, `carry, wide stop` returns **+506 on 1,700 over five years — about 5.4%
a year.** That is the first honest, size-adjusted return figure the project has produced: not
the +148% the raw number suggested, and not nothing.

**The whole family needs roughly 4,200–14,600 NZD rather than 1,700** to run at its minimum lot
without breaching its own halt. That is a concrete constraint on the account, not on the idea.

### I nearly shipped a gate that could not fail

The first version of `survivable` was:

```python
return self.scaling > 0 and self.scaled_net > 0
```

**That is vacuously true whenever the deciding window passes** — a positive net stays positive
under a positive multiplier. There is no input that makes it return `False` alongside a passing
recent window, which means it would have added a line to the report and changed no verdict.

It was caught by asking what input would falsify it, and finding none. **A check that cannot
fail is worse than none, because it implies protection that is not there** — which is the same
defect as the recent-window rule itself, one level up: a gate that looks like it is asking a
question it is structurally unable to ask.

There is now `test_the_gate_is_not_vacuous`, which asserts the strategy *is* refused in exactly
the case the vacuous version would have passed.

### Where carry stands

| question | answer |
|---|---|
| Is it profitable? | **Yes** — positive over 21 years and recently, unlike either previous family |
| Is it profitable at a size it survives? | **Yes, ~5.4%/yr** — modest, and real |
| Is it admissible at 0.01 lots on 1,700? | **No** — its own worst case breaches the halt |
| Is it era-dependent? | **No** — the recent window does not contradict the history |
| Has it survived a carry crash? | **Yes, historically** — 49.8–85.8% drawdowns, which is what the family does |

**Carry is the first family here that is worth pursuing rather than closing.** The next step is
specific: **re-run at the scaled size** and judge it on its own evidence, because a strategy at
0.20× is a different configuration and has to be measured rather than extrapolated.

After that, the remaining work is drawdown management — volatility-scaled sizing rather than a
flat lot — which is the standard answer and would change the scaling requirement itself.

---

## D-063 — Risk sizing fixes the drawdown, and carry now fails on evidence rather than on danger

**Date:** 2026-11-17
**Status:** Accepted. The drawdown problem is **solved**. The blocker moved.

### Step 1 collapsed into step 2, and the reason is in the code

"Re-run carry at 0.20×" turned out to be **a rescaling, not new evidence**.
`FixedLotSizing` returns a constant and **ignores equity entirely** — so the trades come out
identical and only the denominator of the drawdown fraction changes. There is a test pinning
that (`test_fixed_sizing_ignores_equity_entirely`).

So the real experiment is risk-based sizing, which changes the trades themselves.
`risk_budget_sizing` is an **adapter over `size_position`** — the Phase 5 layer already had the
budget arithmetic, lot-step rounding and margin ceiling.

### On 1,700 it refuses everything

`base_units_per_lot` is 100,000, so 0.01 lots risks 0.16 NZD per pip. At a 0.5% budget the
largest stop a minimum-lot position can carry is:

| equity | 0.5% budget | max stop at 0.01 lots |
|---|---|---|
| 1,700 | 8.50 NZD | **53 pips** |
| 3,400 | 17.00 | 106 pips |
| 8,500 | 42.50 | 266 pips |
| 9,600 | 48.00 | 300 pips |

Carry's stops are 6–10 ATR — **400–600 pips on D1**. The implied size is below the broker's 0.01
minimum, and the risk layer **refuses rather than rounding up** (rounding up would risk 20× the
budget). The run confirms it: **zero trades**, every variant.

**On a 1,700 account, carry cannot be traded at any sane risk budget.** That is not a modelling
choice; it is the minimum lot against the account size.

### At 9,600 the drawdown problem disappears

| variant | full net | **full DD** | full DSR | recent net | **recent DD** | recent DSR |
|---|---|---|---|---|---|---|
| carry, daily | +1,407 | **3.0%** | 0.993 | +390 | 1.4% | 0.886 |
| carry, no deadband | +1,023 | **3.1%** | 0.986 | +464 | 0.8% | 0.922 |
| carry, deadband 0.5 | +465 | **1.6%** | 0.928 | +255 | 0.3% | 0.855 |
| carry, tight stop | +2,370 | 12.5% | 0.971 | **+1,688** | **2.8%** | **0.981** |
| carry, wide stop | +299 | 0.4% | 0.916 | −40 | 0.4% | nan |

**Drawdowns fall from 49.8–85.8% at fixed lots to 0.3–12.5%.** Four of five variants are now
comfortably inside the 10% halt, and `tight stop` needs only **0.80× (account ~12,011)**.

**Risk sizing is the answer to the crash problem**, and it is the standard one. The earlier
conclusion — that carry's 50–86% drawdowns made it untradeable — was a statement about *flat-lot
sizing*, not about carry.

### And the blocker moved to evidence

Nothing now fails on danger. They fail on **thin recent samples**:

- `daily` — recent DSR 0.886, positive in 4/9 months
- `no deadband` — recent DSR 0.922
- `deadband 0.5` — recent DSR 0.855, and only 3 trades recently
- `tight stop` — recent DSR **0.981** (clears), 32 trades, DD 2.8% — fails on **7/21 months
  positive** and the full-sample 12.5% (fixable at 0.80×)

**`tight stop` is the strongest candidate the project has produced**: 153 trades over 21 years,
+2,370, recent +1,688 with a 2.8% drawdown and a deflated Sharpe of 0.981. Its remaining
failures are one months-positive count and a drawdown that scaling fixes.

The recent-window DSR figures are low because those windows hold **1–32 trades**. That is the
resolution problem again (D-051), now at the level of a single family rather than the harness.

### The account answer, from two independent directions

> ⚠️ **SUPERSEDED IN PART — see D-068.** These figures are **carry-specific**, and two of the three
> routes below resolve to the same arithmetic at **266–300 pips** (carry's *tight* stop) even though
> the paragraph above states carry's stops as **400–600 pips**, which the identical formula puts at
> **14,550–21,826 NZD** at today's rate. They were also computed at **0.16 NZD per pip** (an NZD/USD
> of ~1.6), where the table now reads **0.1819** (1.8188) — 14% higher on every requirement. The
> shape of the conclusion survives; **use D-068's per-pair table for the number.** Kept unaltered
> below because it shows how the reasoning went.

| method | requirement |
|---|---|
| worst-case gate at flat lots (D-062) | ~8,462 |
| risk budget against carry's stop distances | ~8,500–9,600 |
| `tight stop` at 0.80× | ~12,011 |

**Three routes converge on roughly 9,000–12,000 NZD.** The account is **about five to seven times
too small** for this strategy — and that is a statement about the account, not the idea.

### An arithmetic error corrected

While checking this I read `lotSize = 10,000,000` from the symbol record as units per lot and
concluded a 0.01-lot trade used **518% of equity as margin**. `base_units_per_lot` is **100,000**;
the margin is a few percent, comfortably inside D-014's 25% ceiling. **The margin was never the
problem — the minimum lot is.** Recorded because the wrong figure was stated in the analysis
before it was checked, which is the same pattern this project keeps finding.

---

## D-064 — Carry passes the gates, and still is not worth trading

**Date:** 2026-11-17
**Status:** Accepted. **The gates and the economics now disagree, and the economics win.**

### The mechanical fix: attribute P&L by holding period

Bucketing by **exit month** put a six-month hold's entire P&L into the single month it closed.
"Months positive" was therefore measuring **exit clustering**, not monthly returns — and carry
holds for months, so its exit months are sparse by construction. `attribute_by_hold` spreads
each trade's net across every month it was open.

The effect is large and it was entirely artifact:

| variant | months+ before | months+ after |
|---|---|---|
| carry, tight stop | **7/21** | **107/123** |
| carry, monthly | 7/14 | 40/44 |
| carry, daily | 6/10 | 48/59 |

### And four of six now pass

| variant | recent net | months+ | DD | DSR | verdict |
|---|---|---|---|---|---|
| carry, monthly | +464.04 | 40/44 | 0.8% | 1.000 | **PASS** |
| carry, daily | +390.18 | 48/59 | 1.4% | 0.998 | **PASS** |
| carry, no deadband | +464.04 | 40/44 | 0.8% | 1.000 | **PASS** |
| carry, deadband 0.5 | +255.04 | 17/20 | 0.3% | 0.999 | **PASS** |
| carry, tight stop | +1,687.68 | 107/123 | 2.8% | 1.000 | fail — full DD 12.5% |
| carry, wide stop | −40.04 | 0/4 | 0.4% | nan | fail — 1 trade |

**This is the first time any candidate has passed.** Four do.

### And they are not worth trading

The pass is real and the answer is still no, because of what the passing configurations *earn*
on the account they require. On 9,600 NZD, over the recent five years:

| variant | recent net | on 9,600 | **per year** |
|---|---|---|---|
| carry, monthly | +464.04 | +4.8% | **0.95%** |
| carry, daily | +390.18 | +4.1% | **0.80%** |
| carry, deadband 0.5 | +255.04 | +2.7% | **0.52%** |
| *carry, tight stop* | *+1,687.68* | *+17.6%* | ***3.29%*** |

**The four that pass return between 0.5% and 1.0% a year. The one that returns 3.3% fails the
drawdown gate.** There is no configuration that both passes and earns.

### Against the alternatives, in NZD

| | return | effort | drawdown |
|---|---|---|---|
| RBNZ OCR (Sept 2026) | **2.75%** | none | none |
| NZ 6-month term deposit | **~3.5–4%** | none | none |
| NZX 50 total return, 10y | **~9.0%** | none | 30–50% |
| NZX 50 price return, 10y | ~0.4% | none | 30–50% |
| **carry, passing configs** | **0.5–1.0%** | a broker, a VPS, code, monitoring | 0.3–1.4% |
| carry, tight stop | 3.29% | as above | 2.8% |

**A term deposit returns 3.5–4% with no drawdown and no work. Carry returns 0.5–1.0% with
drawdown, leverage, operational risk and a codebase.**

Over twenty-one years it is worse still: `tight stop` returns **1.06% a year** on 9,600 — below
the OCR for most of that period.

**The honest answer to "does 3–5%/yr beat buy-and-hold" is: it does not beat buy-and-hold, and
at the sizes this strategy can actually run, it does not beat a bank deposit either.**

### What this says about the gates

The gates are working — they passed four configurations and refused two, and every decision was
traceable to a number. **They are not sufficient.** A candidate can clear every gate and still
be economically pointless, because the gates test *statistical validity* and never test *whether
the return is worth having*.

That is the missing gate, and it is the obvious one:

> **The return on the capital required must exceed the risk-free alternative by enough to pay
> for the operational risk.**

Carry fails it by a wide margin. Every family tested here would fail it. That is not a reason
to discard the harness — it is the harness doing its job — but it means the search has been
optimising for the wrong acceptance criterion.

### Where the project actually stands

Three families closed, one family that passes the gates and does not pay. **The binding
constraint is no longer methodology — it is that no edge found so far is large enough to matter
at retail costs and retail account sizes.**

The two remaining directions are honest ones:

1. **Add the economics gate** and re-run every family through it. Cheap, and it makes the
   harness complete rather than merely correct.
2. **Accept that the search may have no answer at this scale** and treat the harness as the
   deliverable — it has now killed six candidates including five of my own claims, and it did
   so for stated, checkable reasons.

---

## D-065 — Raising the lot size does not help: return and drawdown are the same dial

**Date:** 2026-11-17
**Status:** Accepted. The lever was tested rather than argued about. It does not work.

### The question

*"What if I increase the lot size from 0.01 to something higher?"*

It is the obvious lever, and the naive expectation — bigger positions, bigger returns — is
wrong in a specific and important way.

### The theory

With risk-based sizing at fraction ``f``, position size is proportional to ``f``. So **net P&L,
absolute drawdown, return% and drawdown% all scale together**, and the ratio between them is
invariant. Raising the size moves you along a fixed risk/return line; it does not tilt it. The
only way it produces a better *absolute* number is by spending drawdown budget that was not
being used.

### The measurement

`carry, monthly`, D1, risk-sized on 9,600, four risk fractions:

| risk/trade | full net | full DD | return/yr | net/DD | recent DD |
|---|---|---|---|---|---|
| 0.005 (base) | 1,023 | **3.1%** | 0.48% | **330** | 0.8% |
| 0.010 | 1,998 | 13.9% | 0.90% | 144 | 3.7% |
| 0.020 | 5,048 | 20.7% | 2.03% | 244 | 4.5% |
| 0.050 | 14,912 | 57.1% | 4.56% | 261 | 12.1% |

**The absolute return does rise** — 0.48% to 4.56% a year. So the naive expectation is not
unreasonable. But three things kill it:

**1. Every size breaches the 10% halt on the full sample**, and the gate's answer is always the
same: *use less risk*. At 0.005 the worst historical episode is 3.1%; at 0.010 it is 13.9%; at
0.050 it is 57.1%. There is no size at which the strategy is both larger and admissible.

**2. The drawdown grows FASTER than the return.** Doubling from 0.005 to 0.010 multiplies the
return by 1.95 and the drawdown by **4.5**. A leveraged equity path is more adverse, and a
losing streak shrinks the account, which shrinks the next position, which makes the recovery
slower. The scaling is not linear in the direction that would help.

**3. The risk-adjusted return does not improve** — the net/DD ratio goes 330 → 144 → 244 → 261.
Noisy across four points, but it never gets better, and it starts at its best.

### So the answer

**The largest size that stays inside the halt returns well under 1% a year.** Raising the lot
size buys a bigger absolute number by taking a bigger drawdown, and the drawdown is already the
binding constraint at the smallest size tested. The lever is not a lever.

**The return and the drawdown are the same dial.** A strategy whose *ratio* is fixed cannot be
improved by turning it up — only made more dangerous.

### What this confirms

D-064 concluded that carry passes the statistical gates and does not pay, returning 0.5–1.0% a
year against a term deposit's 3.5–4%. This entry rules out the one escape route from that
conclusion. **Position size was the last free parameter, and it is not free.**

The remaining levers are all about the *ratio* rather than the size, and none has been tried:

- **a different family** — the ratio is a property of the strategy, not of the sizing
- **a different instrument set** — lower-cost pairs, or a broker with finer lot granularity
- **accepting the conclusion** — that at retail costs and retail account sizes, this search has
  not found an edge worth the capital

The third is the honest default, and it is where the evidence points.

---

## D-066 — The risk layer runs inside the backtest, and it makes a material difference

**Date:** 2026-11-18
**Status:** Accepted. The layer is wired in and **OFF by default**; the first measurement with it
on is below. No strategy verdict changes: everything still fails every gate.

### What was actually wrong

`risk/manager.py` and `risk/killswitch.py` had every veto, and **nothing called them**. A grep
for `RiskManager` across the repo found its own module, its own tests and `risk/__init__.py` —
no engine, no script. Only `scripts/carry_search.py` injected a *sizing* callable.

So every published number was produced with **the 10%/15% halts, the margin ceiling, the spread
rule and the R-4.4 windows described but not in force**. The worst-case gate (D-062) *measured*
the drawdown a candidate would have produced; nothing *stopped* it. A limit that runs only in a
unit test is not a limit, it is a description — and the earlier statement that "the risk layer is
built" was true of the code and false of the system.

### What changed

- **`risk/gate.py`** — sizing plus every veto, with refusals counted **by reason**. Sizing comes
  first so that the margin and heat checks receive real lots rather than placeholders; passing
  zeros and sizing afterwards would have left those two structurally unable to fire.
- **`backtest/engine.py`** — an optional `gate=`, **default OFF** so every existing result stays
  reproducible, with refusals recorded in `BacktestResult.gate_vetoes`. Exit paths now go through
  one `settle()` so the gate's book state is updated on all four of them; a hook on three of four
  is how a position count goes quietly wrong.
- **One leverage, one margin ceiling.** The manager hardcoded `/ 20.0` while `RiskBudget.leverage`
  was configurable, so the sizer could cap at one ceiling and the manager veto against another,
  making whichever ran first decisive and the other dead code. `RiskLimits.leverage` now holds the
  single definition, and a test asserts the two layers never disagree on margin.

### The measurement

`scripts/risk_gate_impact.py`, one configuration twice — gate off, gate on. **Both arms risk-sized
at 0.5%**, because the gate owns sizing: comparing against a fixed-lot arm changes two things at
once (see below). Raw output: `docs/analysis/d066-risk-gate-ma-risk-sized.txt`.

ma_crossover, H4, 6 pairs, 8,508 bars, 9,600 NZD:

| | gate OFF | gate ON | difference |
|---|---|---|---|
| trades | 2,135 | 1,253 | **−882** |
| full net | −6,278.93 | −3,382.59 | **+2,896.34** |
| full drawdown | **79.2%** | **42.0%** | **−37.1 pts** |
| recent net | −4,581.25 | −2,430.34 | +2,150.92 |
| passes | no | no | — |

Refusals: **631 kill-switch, 250 spread, 1 sizing**.

Three things follow.

**1. The drawdown figures already published were measured with no halt in force.** 79.2% →
42.0% is the same family, the same bars and the same sizing: the only change is that the layer
that exists to stop it was running. The gate's answer is not "trade this" — it is that the
worst-case numbers in D-062 and D-065 describe paths a live account could not have travelled.

**2. The spread veto fires, and it had never been tested with the cost charged.** 250 refusals
at more than twice the trailing median. D-048's conclusion was that the rollover filter was
uninterpretable because "a filter cannot be evaluated against a cost the model does not charge";
with the measured profile attached, the rule now has a cost to act on and it acts. This is new
evidence for R-4.4, and it is the first time it has been enforced rather than assumed.

**3. The kill switch is doing most of the work, and it is not sufficient.** 631 of 882 refusals
are the halt. It still ends at **42%** drawdown, far past the 15% hard limit, for two structural
reasons: the halt blocks **new entries** while leaving open positions to be managed (reduce-only,
by design), and it is evaluated on **one symbol's** equity path because the engine replays one
symbol at a time. Neither is a tuning problem.

### The trap this measurement set, and caught

The first ma comparison ran the gate-off arm at a **fixed 0.01 lots** against a risk-sized
gate-on arm and showed the gate making things **worse** — net −1,158 → −3,383, drawdown 15.4% →
42.0%. That looked like an indictment of the layer and was entirely an artifact: two things had
changed at once (sizing *and* the vetoes), and risk sizing on 9,600 with tight ATR stops implies
lots far above 0.01. Kept as `docs/analysis/d066-risk-gate-ma-fixed-lot-confounded.txt`, because
the shape is the lesson: **when a comparison moves two things, the difference cannot be
attributed to either.**

### What is still not wired

- **The book-cumulative rules cannot bind.** Correlated heat and the cross-symbol position count
  need a **time-interleaved replay**, and the engine walks one symbol at a time. Interleaving
  changes every published result, so it is deliberately not smuggled into this change.
- **The halt is per symbol and reduce-only**, per the two reasons above.
- Two defects found while wiring, neither fixed here because each changes risk behaviour on its
  own: the kill switch's `cooldown_trades` counts **`evaluate()` calls** (its docstring says
  "call before every entry and after every close", so 20 "trades" is ~10), and the lot step is
  floor-divided straight from a float, so a 1-ULP error in `equity x fraction` can drop a
  position by a whole step — measured: equity 700 x 0.5% / 340 = 0.009999999999999998, floored to
  **0.00 lots**, refusing a trade that is exactly at the minimum. Conservative direction, but the
  size should not depend on floating-point noise near a step boundary.

### The honest summary

The layer was built and unused, and wiring it in changes a run materially — in the direction of
"less destructive", never toward "tradeable". The family still fails every gate on every window.

---

## D-067 — The deflated Sharpe was never deflated, the rebalance schedule followed the cache, and three smaller labels that named the wrong thing

**Date:** 2026-11-20
**Status:** Accepted. Four defects fixed, one of them in the *method* rather than in a strategy.
No candidate verdict changes, and the reason it does not is recorded below rather than assumed.

### 1. The deflated Sharpe was a plain PSR, and the trial count was decoration

`score_candidate` takes `n_trials` and `variance_of_sharpe`, and every search script passed the
first and not the second. The benchmark is

    E[max SR] = sqrt(Var(SR_trials)) * ( (1-g)*Z^-1(1 - 1/N) + g*Z^-1(1 - 1/(N*e)) )

so at `variance_of_sharpe = 0` it is **exactly zero for any N**. Measured directly:

| | n = 1 | n = 7 | n = 50 | n = 500 |
|---|---|---|---|---|
| variance 0.0 | 0.8919 | 0.8919 | 0.8919 | 0.8919 |
| variance 0.01 | 0.8919 | 0.6477 | 0.4322 | 0.2576 |

So the "deflated Sharpe" every search reported was a probabilistic Sharpe against zero, and the
number of trials — the one input that exists to correct for selection — did nothing. The ledger
and harness path (`validate_strategies.py` → `harness.py`) always passed the variance; the
**scripts did not**, and the DSRs quoted in D-061 and D-064 came from `carry_search.py`.

**Fixed, and then exercised rather than recommended.** `variance_of_trial_sharpes(scores)` takes
the variance of the variants' deciding-window Sharpes, `carry_search` and `xsmom_search` now score
in two passes (once to learn the dispersion, once to correct for it) and print the variance they
used, and `CandidateScore.report()` **says so when the deflation is inert** — the label is on the
number, not in a footnote.

**The consequence is smaller than it looked, and that is the honest finding.** Re-running the
D-061 setup with a live variance of **0.28448**:

| variant | recent DSR, undeflated (D-061) | recent DSR, live variance |
|---|---|---|
| carry, monthly | 0.995 | **0.997** |
| carry, daily | 0.990 | 0.770 |
| carry, deadband 0.5 | 0.963 | 1.000 |
| carry, tight stop | 0.927 | 0.985 |
| carry, wide stop | 0.977 | 1.000 |

Raw: `docs/analysis/d067-carry-deflated.txt`. **The correction is now live and the verdicts do not
move**, because these variants' recent-window per-period Sharpes are large relative to the
dispersion between trials. The defect was real — the method was not doing what its name said — and
the practical consequence for this family is small. Reporting only the first half would have been
a more dramatic entry and a less true one.

### 2. `--gate` with a D1 execution was self-defeating, and seasonally biased

Every D1 bar is stamped at NY 17:00, which *is* the broker's swap time, so `R-4.4` refuses the
order — D-059 recorded this ("R-4.4 cannot be applied to D1 at all"). Measured on a real run: **67
refusals, 66 of them `rollover_window`**. And because the window is a fixed 21:00 UTC while the
stamp moves with US DST, what it actually admits is a *seasonal* subset:

| months | refused by the window | admitted |
|---|---|---|
| Dec, Jan, Feb | 40, 46, 41 | **0, 0, 0** |
| Apr – Sep | 0 | 34–46 |
| Mar / Nov (DST edges) | 12 / 40 | 31 / 2 |

So a gated D1 run trades only while New York is on EDT. `xsmom_search.py` now **refuses that
combination** (exit 2, with the reason) and defaults to H4 fills with D1 signals — the same
signal/fill decoupling the carry work uses.

### 3. The rebalance schedule was a property of the data window

All three rebalancing strategies used `len(history) % rebalance_days`, so which bars rebalanced
depended on where the cached series started: re-fetching history or slicing a different `--bars`
window moved every rebalance date and therefore every trade. Reproducible for one cache, not
reproducible in principle. The rule now lives once in **`strategies/schedule.py`**, with two named
anchors:

- `calendar` — the trading-day ordinal (rolling at 17:00 New York), so the schedule is the same
  set of dates whatever window is replayed. **`cross_sectional` uses this.**
- `bars` — the old count-from-the-series-start rule. `carry` and `tsmom` still pass it, **and not
  because it is better**: their published numbers were produced under it, and switching them moves
  every rebalance bar. Unifying them is a separate, results-changing decision.

`tests/test_schedule.py` demonstrates the window-dependence (same dates, two windows, different
rebalance days) rather than asserting it, and asserts the calendar rule cannot see the bar count.
The search labels changed from "monthly" to `21d` at the same time: 21 calendar days is not a
month (a month averages 30.4), and the old label named neither the rule nor its anchor.

### 4. Three smaller things that named the wrong thing

- `Signal.metadata["rank_of"]` held **the size of the universe**, not the symbol's rank — and the
  test pinned the misnomer (`== 4` for a four-pair book). Now `rank` (1 = weakest) and `universe`.
- `min_spread` was named for transaction cost and justified as detecting "a ranking of noise". It
  measures the **dispersion between the extremes**, which a volatile trendless book produces just
  as readily. Renamed `min_dispersion`, and the docstring now says what it cannot detect — with a
  test asserting that a big dispersion is taken whatever its cause.
- `min_spread`/`min_carry_pips` style floors that reject nothing: measured, **"12mo 2v2 21d" and
  "12mo 2v2 21d disp 2%" are byte-identical** on this universe, and so are "carry, monthly" and
  "carry, no deadband" (fingerprint check, `docs/analysis/d067-carry-duplicate-check.txt`; the
  full-sample carry log shows the same thing as identical trade counts and nets). Both searches now
  fingerprint every variant and **report duplicates explicitly**, because a lever that changed
  nothing is a finding, and identical columns make a winner's rank degenerate in any selection
  statistic.

### What was measured with the gate, and what it shows

`xsmom_search.py`, seven variants, 25,000 NZD, **both arms risk-sized at 0.5%** so the only
difference is the vetoes (D-066's confounded-comparison rule). Raw:
`docs/analysis/d067-xsmom-gate-{off,on}.txt`. (Those two logs predate the duplicate-report block
added later in this pass, so re-running the same command prints one extra `DUPLICATE
CONFIGURATIONS` line and no different numbers.)

| | gate OFF | gate ON |
|---|---|---|
| trades per variant | 28 – 67 | 28 – 67 |
| net range | −1,228 … −2,044 | −1,228 … −2,044 |
| entries judged | 0 (not wired) | 973 |
| refusals | — | **628** (623 sizing, 5 spread) |
| worst case | inside the halt, all seven | inside the halt, all seven |
| DSR | 0.000, all seven | 0.000, all seven |
| passes | **0 of 7** | **0 of 7** |

**The gate refused 628 entries and changed almost no trade**, because 623 of those refusals are
the sizer refusing exactly what it already refused in the other arm — the same "sizing dominates"
result D-066 found on carry. The five spread refusals moved two variants' nets by pennies, and one
of them *worsened* by 68 NZD (refusing a wide-spread entry removed a trade that would have paid).
So on this family the layer's non-sizing vetoes are again nearly inert, and the honest reading is
that **the account-size arithmetic is the binding constraint, not the risk rules**.

That arithmetic is now printed rather than discovered later — the feasibility table at the top of
the run shows the same pairs **REFUSED at both 1,700 and 3,400** and expressible only at ~25,000:

| pair | ATR | stop | loss/lot | implied at 1,700 | at 3,400 | at 25,000 |
|---|---|---|---|---|---|---|
| EURUSD | 66 pips | 399 pips | 7,248 NZD | REFUSED | REFUSED | 0.02 lots |
| EURJPY | 135 | 808 | 9,237 | REFUSED | REFUSED | 0.01 |
| USDJPY | 105 | 629 | 7,192 | REFUSED | REFUSED | 0.02 |

The default balance is now D-013's live 3,400 (not an invented 5,000), a fixed-lot run says in its
own output that its sizes transfer to nothing, and `--sizing` exists on this script so two arms
can be compared at the same sizing.

> **Correction (D-068): "~25,000" above is not the requirement — it was the balance this run was
> launched at.** The requirement is per pair and the run now prints it: **EURJPY needs 18,523 NZD**
> at 0.5% risk (9,262 at 1.0%), EURUSD 14,494. The sentence should have read "expressible on the
> balance this run chose", not "expressible only at ~25,000".

### The honest summary

Four defects, one of them in the measurement method, and the family's answer is unchanged: seven
variants, seven losses, no variant passes, DSR 0.000. The most useful output of this pass is not
a number — it is that the deflation now *is* a deflation (and moves little), the gate/dataset
interaction is refused instead of silently seasoning a sample, and the rebalance schedule no
longer depends on which cache happens to be on disk.

---

## D-068 — The account requirement is per pair, and both published figures were loose

**Date:** 2026-11-20
**Status:** Accepted. Supersedes **D-067's "~25,000"** and **D-063's "~9,000–12,000"** as the
figure to use. Both wrong entries are kept with a banner, per the rule that a decision record is
corrected by superseding it.

### The question

D-063/D-065 concluded the account needs **~9,000–12,000 NZD** and ran everything at 9,600. D-067
then wrote that the cross-sectional family is "expressible only at **~25,000**". Both cannot be the
requirement, and the answer is that **neither was**.

### The arithmetic, once

A stop is expressible when the **minimum lot's** loss at that stop fits inside the risk band:

    min equity = min_lots x loss_per_lot / risk_fraction

`loss_per_lot` is the strategy's own stop distance in pips times the pip value of a full lot, in
NZD. The requirement therefore depends on the **strategy's stop distances**, which are a property
of the family — not of the account, and not of the balance a run was launched at.

### What each family actually needs

Measured by `xsmom_search.py`'s feasibility table (now printed on every run), 0.5% risk, 0.01-lot
minimum, NZD/USD **1.8188**:

| family | stop | binding pair | needs at 0.5% | at 1.0% |
|---|---|---|---|---|
| **xsmom** | 6 x ATR, D1 | EURJPY 808 pips | **18,523** | 9,262 |
| xsmom | | EURUSD 399 pips | 14,494 | 7,247 |
| xsmom | | USDCAD 382 pips | 9,699 | 4,850 |
| **carry** | 3 x ATR (tight) ≈ 300 pips | any USD-quoted | 10,913 | 5,456 |
| carry | 6 x ATR ≈ 400 pips | any USD-quoted | **14,550** | 7,275 |
| carry | 10 x ATR (wide) ≈ 600 pips | any USD-quoted | 21,826 | 10,913 |

At today's rate a **USD-quoted** pair costs **0.1819 NZD per pip per 0.01 lot**; the older figure
used **0.16** (an NZD/USD of ~1.6), so every requirement computed then is **~14% low** in NZD.

### What was wrong with each figure

- **D-067's "~25,000"** was the balance the A/B run was *launched* at, presented as if it were the
  requirement. The requirement for the same family is **18,523** (binding pair, 0.5%) — 35% lower —
  and **9,262** at the top of the permitted band.
- **D-063's "~9,000–12,000"** is carry-specific and its **three routes are not independent**: the
  "worst-case gate at flat lots" and "risk budget against carry's stop distances" both reduce to the
  same formula at **266–300 pips**, which is carry's *tight* (3 x ATR) variant — while the paragraph
  directly above them states carry's stops are **400–600 pips**. At 400–600 pips the identical
  formula gives **14,550–21,826 NZD**. So the headline both understates the default family's
  requirement and rests on two routes that are one route, twice, at the wrong stop distance.
- **The stated risk band was also not held fixed**: 1.0% risk halves every number above, and no
  entry said which end of the band its figure assumed.

### What changes

- **Use the per-pair table**, not a single headline. `xsmom_search.py` prints the requirement beside
  the implied sizes on every run, and names the binding pair, because a requirement and a run's
  balance are different facts and conflating them is exactly this error.
- **State the risk fraction with any requirement.** "9,000" is meaningless without "at 0.5%".
- **D-063's account conclusion survives in shape** — a small retail account cannot express D1
  stop distances, and the account, not the idea, is the binding constraint. It is the *number* that
  moves, and it moves to **~10,900–18,500 NZD** depending on the family and the risk fraction
  chosen, rather than a flat "9,000–12,000".

---

## D-069 — Interleaved portfolio replay, ATR trailing stops, and Donchian breakout: 0 of 8 pass

**Date:** 2026-11-21
**Status:** Accepted (prepared on branch `feat/strategy-improvements`). **Closes D-066's
book-cumulative replay gap.** No strategy or portfolio clears all five gates.

### What was built

Three structural upgrades aimed at the two remaining levers (drawdown control and multi-leg
diversification) plus closing D-066's single-symbol replay limitation:

1. **Time-interleaved portfolio replay (`backtest/portfolio.py`).** Walks the unified chronological
   timeline across all symbols and legs under one shared `balance` and one `RiskGate`, so
   `max_positions`, correlation-adjusted `max_heat_fraction` (D-016), cross-symbol margin, and the
   portfolio-level `KillSwitch` actually bind. Also fixed `RiskManager.evaluate` to accept a
   per-symbol `account_rate` (wired from `RiskGate._rate`) so JPY margin is not evaluated at a
   single USD rate.
2. **Opt-in ATR Chandelier trailing stop (`BacktestConfig.trailing_stop_atr`, default `None`).**
   Ratchets stops only in the favourable direction strictly *after* intrabar touch checks (zero
   intrabar look-ahead), closing the choice between a capped fixed TP and full-reversal giveback.
3. **Donchian channel breakout (`strategies/donchian.py`).** Low-turnover 55-bar breakout with
   bounded history reads and `max_distance_fraction` clamping.

### The measurement (interleaved, RiskGate ON, live DSR deflation, 15,000 NZD, 0.5% risk)

`scripts/portfolio_improvement_study.py` ran 8 pre-declared configurations (2 baselines + 6
structural variants) across **both** `ecn_standard` (measured NY spread profile) and `ecn_prime`
(raw preset spreads + $3/lot/side — without double-charging the spread-only demo profile), and
across **both** the full H4 window (2021-04..2026-10) and a **strict post-2022-04 window** (4.5y)
that removes 2021 static-swap look-ahead. Raw output:
`docs/analysis/d069-portfolio-improvement-study.txt`.

**Strict post-2022-04 window (`n_trials=8`, live `trial_variance=0.233` std / `0.230` prime):**

| variant | ECN Standard net | DD | DSR | econ/yr | ECN Prime net | DD | DSR | econ/yr |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| B1: `ma(12,26)` H4 | −941 | 10.5% | 0.000 | −4.29% | −1,031 | 11.2% | 0.000 | −4.07% |
| B2: `carry(3ATR)` D1→H4 | +1,500 | **1.6%** | **0.996** | +2.16% | +1,502 | **1.6%** | **0.996** | +2.17% |
| V1: `donchian(55)` H4 (price-only) | −775 | 11.7% | 0.000 | −2.35% | −895 | 11.6% | 0.000 | −2.76% |
| V2: `donchian(55)` + trail(3ATR) | −549 | 11.7% | 0.004 | −3.44% | −365 | 11.1% | 0.005 | −2.40% |
| V3: `donchian(55)+carry` H4 | +1,292 | 12.8% | 0.000 | +1.53% | +1,214 | 13.0% | 0.000 | +1.42% |
| V4: `donchian(55)+carry` + trail | +494 | 11.7% | 0.001 | +1.49% | +572 | 11.9% | 0.001 | +1.69% |
| V5: `ma(12,26)+carry` + trail | +118 | 11.6% | 0.000 | +0.27% | **+4,638** | 12.0% | 0.000 | **+5.20%** |
| V6: PORTFOLIO carry + donchian+carry | +2,098 | 11.8% | 0.000 | +2.52% | +1,353 | 12.3% | 0.000 | +1.58% |

**Summary: 0 of 8 pass all five gates in any of the four suites.**

### Four findings from the run

1. **Interleaved portfolio risk kills naive multi-leg optimism.** Before interleaving, summing
   independent per-symbol runs of `carry(3ATR)` + `donchian(55)+carry` looked like `+8.65%/yr` at
   `9.4%` DD. Under real time-interleaved replay, `heat_exceeded` (10–274 vetoes), `max_positions`
   (5–208 vetoes), and the shared `kill_switch` (103–2,364 vetoes) genuinely bound, pulling V6
   down to `+1.58–2.52%/yr` post-2022-04 at `11.8–12.3%` DD and DSR `0.000`.
2. **Trailing stops help pure-price trend and hurt carry-aligned trend.** On pure price-only
   `Donchian(55)`, a 3×ATR Chandelier stop cut swap drag by 70% (`+660 → +195` full std) and
   improved net (`−895 → −350` std, `−1,441 → −65` prime), still negative. On carry-aligned
   `Donchian(55)+carry`, trailing exited winning holds early and cut swap credit (`−1,533 → −390`).
3. **Static 2026 swap look-ahead was material in 2021.** Stripping 2021 (before the 2022 Fed hike
   cycle) cut `donchian(55)+carry` net from `+4,303` to `+1,292` (std) and `ma+carry+trail` on
   Prime from `+9,204` (`+6.96%/yr`) to `+4,638` (`+5.20%/yr`). Any carry-filtered result over
   multi-year history must either restrict to the matching rate regime or use historical policy
   rates.
4. **The economics + halt gate demands Calmar ≥ 0.90.** Requiring ≥ 9.0%/yr (NZX 50's return,
   which carries 30–50% DD) inside a 10% soft halt asks for 3–5× the equity index's risk-adjusted
   efficiency. Even the strongest post-2022-04 H4 variant (`ma+carry+trail` on Prime at
   `+5.20%/yr`) clears the 3.5% NZ term deposit yet still fails DD (`12.0%`), live-deflated DSR
   (`0.000`), and the 9% hurdle.

### Also tested and closed in the same pass

- **FX Value (5-year D1 mean reversion, quarterly rebalance — D-009 deferred item):** fails
  cleanly standalone (`−606` over 21y D1, `−2,673` on D1→H4, DSR `0.000`), matching the contested
  SSRN finding in `docs/research/01-edge-and-strategy.md` §1.3.

### Verdict

Six families tested (including Donchian breakout, Chandelier trailing exits, FX Value, and
interleaved Carry+Breakout portfolio). **Still 0 strategies worth trading under the five-gate
harness.** The durable gain is infrastructure: book-cumulative risk (`heat_exceeded`,
`max_positions`, portfolio `kill_switch`) is now actually enforced in backtests rather than
described in unit tests.

---

## D-070 — Cross-asset CFD expansion on BlackBull + DD-matched economics hurdle (5.07%/yr at 10% DD): 0 of 8 pass

**Date:** 2026-11-21
**Status:** Accepted. **Updates `EconomicsPolicy` (superseding D-064's unadjusted 9.0%/yr raw equity
hurdle)** while keeping the 10%/15% halts (D-010) and live-deflated DSR (D-067) intact. Expands
cost/sizing infrastructure to handle non-FX CFDs (percentage swaps, Friday triple-swap, per-symbol
broker minimum lots). **No strategy passes in any suite.**

### 1. EconomicsPolicy updated to the DD-matched hurdle (~5.1%/yr at 10% DD)

D-069 observed that requiring ≥ 9.0%/yr (NZX 50's 10y total return, which carries 30–50% drawdown)
inside a 10% soft halt implicitly demanded a Calmar ratio ≥ 0.90 — 3–5× higher than the passive
equity alternative. `EconomicsPolicy` (`validation/scoring.py`) now compares a strategy against the
**drawdown-matched passive blend** of risk-free cash (`risk_free = 3.5%`, 0% DD) and passive
equities (`equity_benchmark = 9.0%` at `equity_drawdown = 35%`, conservative lower-mid of D-064's
30–50% band) capped to `target_drawdown = SOFT_HALT (10%)`:

    w_eq   = min(1.0, 0.10 / 0.35) = 28.57%
    hurdle = 3.5% + 0.2857 x (9.0% - 3.5%) = 5.07%/yr  (~5.1%/yr at 10% DD)

The 10%/15% halts (D-010), majority-positive months, worst-case gate (D-062), and live-deflated
DSR ≥ 0.95 (D-067) are unchanged. Passing `equity_drawdown=None` recovers the unadjusted 9.0% bar.
**Crucially, this calibration changes zero strategy verdicts** (0 of 8 pass under both 5.07% and
9.00% across every suite below, and 0 of 8 in D-069).

### 2. BlackBull Open API cross-asset symbol audit (read-only, no orders)

`scripts/cross_asset_audit.py` queried BlackBull's Asset List (2112), Symbol List (2114),
Symbol-by-ID (2116), Dynamic Leverage (2177), and live spot feed (Saturday 2026-11-21 05:50 UTC —
Friday market-close spreads, conservatively wide). Raw log: `docs/analysis/d070-cross-asset-audit.txt`.
`scripts/fetch_broker_history.py` cached H4 and D1 broker bars for all 9 new symbols (**0 off-grid
bars** across all 18 series; FX + XAUUSD run back to 2021-04 H4 / 2005-01 D1; `SPX500`/`NAS100`/
`WTI`/`BRENT` run back to 2023-05; `US500` runs only to 2024-08, so `SPX500` is used).

**Measured specs, Friday-close spreads, swaps, and D-068 per-pair account requirements at 3,400 NZD
(1:20 account leverage, NZD/USD 1.8292):**

| symbol | quote | units/lot | minLot | sprPip (bps) | swap (type, x3) | H4 2×ATR @0.5% | @1.0% | fits 3,400? | D1 3×ATR @0.5% |
|---|---|---:|---:|---:|---|---:|---:|:---:|---:|
| `SPX500` | USD | 1 | **0.10** | 5.0 (0.72) | −6.45 / +1.45 %pa (FRI) | **2,187** | 1,093 | **0.5%** | 9,830 |
| `US500` | USD | 100 | **0.001** | 4.0 (0.58) | −6.45 / +1.45 %pa (FRI) | **2,336** | 1,168 | **0.5%** | 11,162 |
| `NAS100` | USD | 1 | **0.10** | 12.0 (0.48) | −6.45 / +1.45 %pa (FRI) | 14,608 | 7,304 | **NO** | 54,327 |
| `XAUUSD` | USD | 100 | 0.01 | 2.2 (0.62) | −6.31 / +2.43 pips (WED) | 25,513 | 12,756 | **NO** | 117,821 |
| `WTI` | USD | 100 | 0.01 | 8.4 (9.90) | +4.90 / −6.63 pips (FRI) | **1,153** | 576 | **0.5%** | 4,511 (1.0%: 2,256) |
| `BRENT` | USD | 100 | 0.01 | 8.4 (8.95) | +13.17 / −17.82 pips (FRI) | **1,196** | 598 | **0.5%** | 4,704 (1.0%: 2,352) |
| `AUDJPY` | JPY | 100,000 | 0.01 | 3.6 (3.43) | +0.59 / −1.39 pips (WED) | **1,692** | 846 | **0.5%** | 7,295 |
| `USDCHF` | CHF | 100,000 | 0.01 | 1.2 (1.43) | +0.51 / −1.18 pips (WED) | **1,859** | 930 | **0.5%** | 7,236 |
| `EURGBP` | GBP | 100,000 | 0.01 | 1.8 (2.15) | −0.54 / +0.13 pips (WED) | **1,037** | 519 | **0.5%** | 4,068 (1.0%: 2,034) |

**Three infrastructure upgrades required by the real broker records (all unit-tested):**

1. **Percentage-of-notional swaps (`SwapCalculationType.PERCENTAGE = 1`)** in `costs/model.py` and
   `backtest/engine.py`, with exact 360-day annualised financing and Friday triple-swap (`swapRollover3Days = 5`).
2. **Per-symbol broker lot minimums and steps** in `costs/symbol_costs.py`, `risk/sizing.py`, and
   `risk/gate.py` — because `SPX500`/`NAS100` have `min_lots = 0.10` (`lot_step = 0.10`), while
   `US500` has `0.001`. Hardcoding `0.01` would have traded 10× below BlackBull's real index floor.
   Also fixed the IEEE-754 step-flooring boundary (`0.3 / 0.1 = 2.9999999999999996`) and the eager
   `.get(sym, preset.spread_for(sym))` evaluation bug in `CostModel.spread_pips`.
3. **Non-FX CFD symbol records** (`baseAsset`/`quoteAsset` from the broker's Asset List cached in
   `data/symbol_cache.py`, non-currency `measurementUnits` `"Oz"`, `"Index"`, `"Barrel"` accepted
   without weakening the FX base-currency mismatch guard).

**Empirical cross-asset diversification (D1 returns, 2023-05..2026-11):**
`WTI` is genuinely orthogonal to `SPX500` (−0.05), `XAUUSD` (+0.02), `EURUSD` (−0.11), `EURGBP` (−0.06);
`SPX500` is orthogonal to `EURUSD` (+0.10), `USDJPY` (+0.07), `USDCHF` (+0.04). Conversely,
`WTI`/`BRENT` (+0.97) and `SPX500`/`NAS100` (+0.95) are near-duplicates. All measured pairs with
`|r| ≥ 0.25` are fed into `RiskManager(correlations=...)` so cross-asset heat binds honestly.

### 3. Interleaved cross-asset portfolio results (`scripts/cross_asset_study.py`)

8 pre-declared variants across all four families (`tsmom`, `donchian`, `ma_crossover`, `carry`, plus
multi-family portfolio) on the strict common cross-asset window (`2023-05-15 -> 2026-10-16`, ~3.4y,
zero 2021 rate-regime look-ahead), `ecn_standard` (NY spread profile on core FX + conservative
Friday-close spreads on new symbols), interleaved `RiskGate` ON, live two-pass DSR (`n_trials=8`).
Raw output: `docs/analysis/d070-cross-asset-study.txt`.

| variant | Suite 1 (3.4k, 7-sym) net / DD / DSR / econ | Suite 2 (15k, 7-sym) net / DD / DSR / econ | Suite 3 (30k, 9-sym +XAU/NAS) net / DD / DSR / econ |
|---|---|---|---|
| F1: `tsmom(126)` D1→H4 | −75 / 3.5% / 0.001 / −1.03% *(WTI only)* | −780 / 6.9% / 0.000 / −1.61% | −2,371 / 9.5% / 0.000 / −2.45% |
| F2: `tsmom(63)` + trail | +2 / 0.4% / 0.016 / +0.03% *(WTI only)* | −39 / 2.0% / 0.053 / −0.08% | −148 / 2.1% / 0.001 / −0.15% |
| F3: `donchian(55)` H4 | −304 / 11.0% / 0.000 / −3.70% | −1,206 / 11.4% / 0.040 / −6.96% | −2,447 / 11.0% / 0.001 / −3.48% |
| F4: `donchian(55)` + trail | −218 / 10.4% / 0.014 / −7.69% | −1,060 / 10.7% / 0.035 / −8.58% | **+1,214** / 11.7% / 0.016 / +1.52% |
| F5: `ma(12,26)` + trail | −90 / 11.4% / 0.055 / −2.89% | −810 / 10.8% / 0.115 / −5.91% | −1,243 / 10.9% / 0.043 / −4.72% |
| F6: `carry(3ATR)` D1→H4 | **+347** / **1.7%** / 0.835 / +2.99% | +239 / 7.1% / 0.165 / +0.47% | **+3,145** / **2.9%** / 0.643 / +2.98% |
| F7: `donchian+carry` H4 | −118 / 11.3% / 0.040 / −3.38% | −887 / 11.2% / 0.062 / −5.82% | −1,993 / 10.7% / 0.000 / −2.38% |
| F8: PORTFOLIO donch+carry | −243 / 10.7% / 0.000 / −2.98% | −1,107 / 10.9% / 0.023 / −3.18% | +860 / 12.3% / 0.004 / +0.68% |

**Summary: 0 of 8 pass all 5 gates in every suite (both under D-070's 5.07% hurdle and legacy 9.00%).**

### Four structural findings from the cross-asset test

1. **Contract granularity is solved on `SPX500` and `WTI`, NOT on `XAUUSD` or `NAS100`.** At 3,400
   NZD (0.5% risk), `SPX500` (2,187 NZD min) and `WTI`/`BRENT` (1,153–1,196 NZD min) trade freely on
   H4 alongside all 9 FX pairs. By contrast, Gold at $3,535/oz needs **25,513 NZD** on H4 (117,821
   on D1) and `NAS100` needs **14,608 NZD** on H4 — worse than FX. On D1 stops at 3,400 NZD, 6 of 7
   sleeves are refused (`1,368–1,568 sizing_refused` vetoes), leaving only `WTI`.
2. **Overnight retail CFD financing eats trend-following alpha on macro CFDs.** On Suite 3's
   `donchian(55) + trail` (pure price-only, zero swap look-ahead), gross trend P&L was genuinely
   positive at **`+5,623 NZD`** (led by `USDCHF`, `XAUUSD`, `NAS100`), but **78% of it was consumed
   by spread (`2,107`) and overnight swap (`2,302`)**, leaving `+1,214` (`+1.52%/yr`, DD 11.7%, DSR
   0.016). Holding leveraged long trends on cash equity indices (`−6.45%/yr`) and spot gold
   (`−6.31 pips/night`) pays retail broker financing markup every night — a drag institutional
   futures CTAs do not pay.
3. **Naive `CarryStrategy` on cash equity indices systematically shorts the bull market.** Because
   index cash CFDs charge `−6.45%/yr` long and pay `+1.45%/yr` short, `CarryStrategy` shorted
   `SPX500` (−580 / −797) and `NAS100` (−467) throughout 2023–2026 while `WTI` (+2,065), `USDJPY`
   (+1,330), and `AUDJPY` (+953) earned. Even on the 30k book, carry returned `+2.98%/yr` (DSR
   0.643) — still below the 3.50% NZ term deposit.
4. **Updating to the DD-matched 5.07%/yr hurdle did not rescue any family.** Every directional H4
   variant still breached the 10% soft halt (triggering 844–2,663 `kill_switch` vetoes) and posted
   live-deflated DSR `0.000–0.115`; every D1 carry/momentum variant stayed below 3.0%/yr and DSR
   `< 0.85`.

### Verdict

**Cross-asset expansion on BlackBull cTrader cash CFDs + DD-matched hurdle (5.07%/yr): 0 of 8 pass
across 3,400, 15,000, and 30,000 NZD.** The binding obstacles at retail CFD scale are now fully
measured: (1) high minimum-lot capital on Gold/NAS100 and all D1 stops, and (2) retail cash-CFD
overnight financing (~6.5%/yr on indices and gold) which consumes the majority of multi-week trend
gross profit.

---

## D-071 — Path A: BlackBull US Equity CFDs 5-Minute "Stocks in Play" ORB — Broker Feasibility PASS, Causal Edge Found on `RVOL>=1.5` (`0/8` Pass All 5 Gates Due to 11-Month Sample & Sizing)

**Date:** 2026-11-21
**Status:** Recorded — **Promising, NOT yet deployable** (0 of 8 pass all 5 gates; two concrete verification gates remain).

### Context & Why US Equity CFDs on BlackBull cTrader

After D-070 showed that H4/D1 FX and macro cash CFDs are blocked at 3,400 NZD by minimum contract size (`XAUUSD` 25.5k, `NAS100` 14.6k) and retail overnight financing (`−6.45%/yr` indices, `−6.31 pips/night` Gold), and preliminary M5/M15 tests showed FX (`EURUSD` spread = 31% of M5 ATR) and broad-index M15 ORB/VWAP strategies fail net of costs, we evaluated **Path A: 5-Minute "Stocks in Play" Opening Range Breakout (Zarattini, Barbon & Aziz 2024, SSRN 4729284)** on **BlackBull cTrader US Equity CFDs**. Staying on cTrader preserves 24/7 unattended Linux VPS execution without IB Gateway's weekly manual 2FA.

### 1. BlackBull US Equity CFD Broker Feasibility Audit (`scripts/us_equities_audit.py`)

Read-only query of BlackBull's live symbol catalogue (`docs/analysis/d071-us-equities-audit.txt`): **ALL broker feasibility gates PASS**:

- **Universe:** **1,152 enabled USD equity/ETF CFDs** (`1,074` regular `09:30–16:00 NY`, `78` `-24` extended-hours tickers); **`enableShortSelling = True` on 1,152/1,152**.
- **Granularity & commissions:** **1-share minimum (`minVolume = 100`, `lotSize = 100`, 1 lot = 1 share)**, **`$0.01/share/side`**, **`preciseMinCommission = $0.01`** (no hidden ticket minimum!).
- **Leverage:** `1:5` on regular US equities (`1,054` symbols), `1:20` on `-24` tickers (`77` symbols).
- **Spreads (Friday-close snapshot):** `SPY` `$0.02` (0.29 bps), `AMZN` `$0.02` (0.81 bps), `COIN` `$0.01` (0.98 bps, 1.5% M5 ATR), `PLTR` `$0.02` (1.39 bps), `NVDA` `$0.03` (2.38 bps, 3.5% M5 ATR) — **8×–20× cheaper per M5 ATR than FX**.
- **Overnight swap:** `−6.68%` to `−7.43%/yr` overnight, **`$0.00` intraday** (all positions flattened at `15:55 NY`).

### 2. Infrastructure & Look-Ahead Trap Caught Mid-Study

- Added `Timeframe.M5 = "M5"` (`300s`) in `core/contracts.py` and `broker/openapi_client.py` (unit-tested in `tests/test_contracts.py`).
- `scripts/fetch_us_equities_m5.py` cached M5 + D1 bars for a pre-declared 83-stock cross-sector US equity basket into `data/cache/us_equities.sqlite` (gitignored) and broker symbol records into `reports/us_equities_records.json` (gitignored; 66 measured spot spreads, median `$0.04`, 17 defaulted to `$0.05`). `82` symbols met `>=1,000 M5` and `>=30 D1` bars; restricting to dates with `>=40` active stocks yields the common cross-sector window **`2026-01-05 .. 2026-11-20` (223 trading days, 10.5 months, 40–78 active stocks/day)**.
- **Critical Trap Caught & Fixed — cTrader D1 17:00 NY Rollover Timestamp:** BlackBull's D1 bars open at `17:00 NY` (`21:00/22:00 UTC`) on calendar day `D-1` and represent day `D`'s session (`open` = day `D` `09:30 NY`, `close` = day `D` `16:00 NY`). Aligning by `d1_bar.timestamp.astimezone(NY).date() < day` silently leaked **today's own closing price** into `gap_atr`, manufacturing a fake `PF = 5.75 / +828%/yr` on `V4`/`V8`. Enforcing `d1_close_ts = d1_bar.timestamp + timedelta(days=1) <= or_bar.timestamp` with an explicit runtime `assert` removed 100% of look-ahead across all DST boundaries (true causal `V8` dropped from fake `PF 5.06` to `PF 1.09`).

### 3. Strictly Causal 5-Minute ORB Study (`scripts/us_equities_orb_study.py`)

8 pre-declared variants, time-interleaved M5 replay sharing one 3,400 NZD balance, D-010 `KillSwitch` (10%/15%), real `1:5` leverage, whole-share floor sizing, pessimistic intrabar stop resolution, live two-pass DSR (`n_trials=8`), and D-070 `5.07%/yr` hurdle (`docs/analysis/d071-us-equities-orb-study.txt`):

| Variant (3,400 NZD, 0.50% risk, 50% margin) | Suite 1 (`+$0.00` slip): net / PF / E[R] / DD / DSR | Suite 2 (`+$0.04/sh` RT): net / PF / E[R] / DD / DSR | Suite 3 (`+$0.10/sh` RT): net / PF |
|---|---|---|---|
| **V1: Control UNFILTERED** (`stop=OR`) | −174 / 0.93 / −0.023R / 11.1% / 0.117 | −168 / 0.92 / −0.028R / 11.2% / 0.126 | −197 / 0.85 |
| **V2: Top-5 RVOL≥1.5** (`stop=OR, →15:55`) | **+916** / **1.29** / **+0.099R** / 14.1% / 0.561 | **+581** / **1.19** / **+0.065R** / 13.3% / 0.427 | −219 / 0.72 *(KS halted)* |
| **V3: Top-5 RVOL≥1.5** (`stop=10%ATR`) | −61 / 0.89 / −0.368R / 11.3% / nan | −80 / 0.86 / −0.399R / 11.1% / nan | −59 / 0.89 |
| **V4: Top-5 GAP+RVOL** (`stop=OR`) | +345 / 1.10 / +0.042R / 11.9% / 0.377 | +24 / 1.01 / +0.008R / 11.8% / 0.163 | −206 / 0.91 |
| **V5: Top-5 GAP+RVOL** (`stop=10%ATR`) | −218 / 0.47 / −0.812R / 10.6% / nan | −229 / 0.45 / −0.861R / 10.7% / nan | −262 / 0.41 |
| **V6: Top-5 REL_RANGE≥1.5** (`price-only`) | +135 / 1.04 / +0.029R / 7.7% / 0.205 | −96 / 0.97 / −0.001R / 8.2% / 0.084 | −269 / 0.70 |
| **V7: Top-5 RVOL≥1.5** (`TP=3R or EOD`) | +815 / 1.27 / +0.093R / 13.4% / 0.543 | +539 / 1.18 / +0.063R / 12.7% / 0.428 | −262 / 0.66 |
| **V8: Top-5 GAP+RVOL LONG-ONLY** (`stop=OR`) | +199 / 1.09 / +0.065R / 7.9% / 0.294 | +1 / 1.00 / +0.030R / 8.4% / 0.134 | −309 / 0.84 |

- **Strict D-014 25% margin cap (Suite 4, `+$0.04/sh` slip):** `V2` still earns **`+568.63 NZD (+16.7%)`**, `PF = 1.19`, `E[R] = +0.068R` (Long `+316.5`, Short `+252.1`), only 7 margin vetoes.
- **V2 re-test at `0.35%` risk (`0.70×`, as `scoring.py`'s worst-case gate requested):** brings drawdown strictly inside the 10% halt (`DD = 7.2–7.8%` fixed-base, `6.7–7.6%` intraday MTM worst, `0` KillSwitch vetoes) across the full slippage curve:
  - `+$0.00/sh`: **`+511.1 NZD (+15.0%)`**, `PF 1.26`, `mo+ 7/11`, `daily SR +1.74 (t=+1.64)`, `mo DSR 0.481`
  - `+$0.02/sh`: **`+399.7 NZD (+11.8%)`**, `PF 1.21`, `mo+ 7/11`, `daily SR +1.43 (t=+1.34)`, `mo DSR 0.410`
  - `+$0.04/sh`: **`+313.3 NZD (+9.2%)`**, `PF 1.16`, `mo+ 6/11`, `daily SR +1.13 (t=+1.07)`, `mo DSR 0.339` (measured-spread symbols alone: `307t / +178.6 NZD`; defaulted-`$0.05` symbols: `147t / +134.7 NZD`; profitable across `30/64` traded symbols, `+53.2 NZD` excluding top-3)
  - `+$0.06/sh`: **`+216.1 NZD (+6.4%)`**, `PF 1.11`, `mo+ 6/11`, `daily SR +0.80` — **economics-hurdle (5.07%/yr) break-even ceiling**
  - `+$0.08/sh` / `+$0.10/sh`: `+114.9 (+3.4%)` / `+84.2 (+2.5%)` — positive but below the 5.07%/yr hurdle.

### Four Structural Findings & Why Verdict Is "Promising, Not Yet Deployable"

1. **RVOL-filtered 5m ORB (`V2`) is the first strategy in the project with genuine, two-sided, cost-surviving edge at 3,400 NZD on BlackBull.** It beats the unfiltered control (`V1`) by `+0.13R` gross (`+0.149R` vs `+0.020R`), works on **both Longs (`+514`) and Shorts (`+403`)**, keeps total cost to **`0.050R`** (`swap = 0.0`), and beats `REL_RANGE` price-only (`V6`), confirming BlackBull's tick-volume RVOL carries real signal.
2. **Tight `10% D1 ATR` stops (`V3`, `V5`) fail catastrophically** (`win = 3.7–9.1%`, `cost = 0.29–0.57R`); the natural 5m opening-bar range (`stop = OR`) is required.
3. **Why `0 of 8` passed all 5 gates:** (a) at `0.50%` risk, `V2` hit `14.1%` fixed-base DD (solved at `0.35%` risk → `7.2–7.8%` DD); (b) over only **11 calendar months** (BlackBull's M5 retention cap), even a `+1.74` daily-Sharpe strategy cannot clear `monthly DSR >= 0.95` under 8-trial deflation (`mo DSR = 0.481`).
4. **Two mandatory gates before any demo/live deployment:**
   - **Gate A (Live 09:30–09:40 NY spread/slippage measurement on BlackBull):** Must verify real opening-bell spreads + slippage stay within the `+$0.06/sh` RT extra-slippage budget (Friday-close snapshots are not opening-bell quotes).
   - **Gate B (Multi-year out-of-sample 5m verification + wider BlackBull universe):** Need 3–5+ years of US equity M5 bars (including 2022 bear market) and expansion from 82 stocks toward BlackBull's full 1,074 regular US equity CFDs so `RVOL` selects genuine high-catalyst Stocks in Play (`RVOL >= 3–5×`).

---

## D-072 — Path A Gate A Sampler Built & Gate B1 Broad-Universe (178-Stock) Out-of-Sample Breadth Test

**Date:** 2026-11-21
**Status:** Recorded — **Gate A & Gate B2 tooling complete; Gate B1 exposed two structural filters required on wider CFD universes (`0/8` pass all 5 gates)**.

### 1. Gate A — Live Weekday Opening-Bell Spread Sampler (`scripts/sample_us_equities_open.py`)

Built and unit-tested (`tests/test_us_equities_open.py`, 8 tests) a strictly read-only BlackBull spot spread sampler targeting `09:29–09:45 America/New_York` (`03:29–03:45 NZDT`). It records append-only ticks to `reports/us_equities_open_spreads.jsonl` (gitignored), buckets quotes into `pre_open` / `or_bar` (`09:30–09:34`) / `entry_window` (`09:35–09:44`), and scores the entry-window median spread delta against D-071's **`+$0.06/sh` RT extra-slippage budget**. Live BlackBull read-only smoke test verified exact decoding against Friday-close baselines (`0.000` delta across 6 tickers).

### 2. Gate B1 — 178-Stock Broad BlackBull Breadth Test (`docs/analysis/d072-us-equities-broad-orb-study.txt`)

Expanded `scripts/fetch_us_equities_m5.py` with `--universe broad` (pre-declared 250 cross-sector S&P 500 / Nasdaq 100 / liquid US equities; 178 fetched before BlackBull's Saturday weekend maintenance restart, with 142 measured spreads — 2.17× D-071's 82-stock core) and ran the **exact same 8 pre-declared variants** (zero parameter changes) at `0.35%` risk on the common window `2026-01-08 .. 2026-11-20` (`205` days, `131–174` active stocks/day):

| Variant (`3,400 NZD`, `0.35%` risk) | **82 Core** (`+$0.00` slip) | **178 Broad** (`+$0.00` slip) | **82 Core** (`+$0.04/sh` RT) | **178 Broad** (`+$0.04/sh` RT) |
|---|---|---|---|---|
| **V1: Control UNFILTERED** | −174 *(0.5%)* / PF 0.93 | −278 / PF 0.72 / E[R] −0.145 | −168 / PF 0.92 | −274 / PF 0.71 |
| **V2: Top-5 RVOL≥1.5** | **+511 (+15.0%)** / PF 1.26 / DD 7.2% | +207 (+6.1%) / PF 1.08 / DD 5.6% | **+313 (+9.2%)** / PF 1.16 | **−134 (−3.9%)** / PF 0.94 *(254 sizing vetoes)* |
| **V8: Top-5 GAP+RVOL LONG-ONLY** | +199 (+5.9%) / PF 1.09 / DD 7.9% | **+441 (+15.1%/yr)** / **PF 1.21** / **DD 4.5%** | +1 / PF 1.00 | **+182 (+6.2%/yr)** / **PF 1.09** / **DD 6.4%** |

**Two structural lessons from the breadth test (NOT curve-fitting):**
1. **Unfiltered breadth hurt `V2` for two measurable CFD microstructure reasons:**
   - **Unaffordable high-price stocks stole Top-5 slots:** At `3,400 NZD × 0.35% = 11.90 NZD (~$6.50 USD)` risk/trade, stocks with `$7–$21` 5m opening ranges (`MPWR $1,318 / OR $20.77`, `STX $14.92`, `URI $10.69`, `BLK $8.81`, `PH $8.44`) triggered **`203–254 sizing_refused` vetoes** (`shares < 1`).
   - **Broker tick-volume noise & wide spreads on quieter S&P industrials:** The 96 extended stocks had **2.3× lower 09:30 tick counts** (`median 126` vs `292` in core) and wide spreads (`URI $1.67`, `MPWR $1.39`, `PH $0.70`, `TT $0.35`, `ROK $0.34`, `NSC $0.28`). Noisy low-tick spikes crowded out liquid Stocks in Play.
2. **Price-based `GAP >= 0.5 ATR` (`V8`) strengthened with breadth** (`+199 → +441` at `$0` slip, `+1 → +182` at `+$0.04/sh`, `+202 / +6.9%/yr` under 25% margin) because an overnight gap is immune to broker tick-count noise.
3. **Rule for any future BlackBull equity ranker:** Filter out unaffordable (`OR$ > risk_usd`) and wide-spread/low-tick (`spread > $0.10` or low trailing tick count) symbols *before* taking Top-5, and keep the live universe focused on genuinely liquid, narrow-spread tickers.

### 3. Gate B2 — Multi-Year (2021–2026) Out-of-Sample Pipeline (`scripts/fetch_alpaca_us_m5.py`)

Built and unit-tested (`tests/test_alpaca_fetch.py`, 4 tests, zero third-party dependencies) an Alpaca Market Data v2 (`5Min` + `1Day`, `feed=iex`, `adjustment=split`) loader writing to `data/cache/us_equities_alpaca.sqlite` (gitignored), wired into `scripts/us_equities_orb_study.py --cache ...`. Once a free `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` is added to `.env`, one command evaluates all 8 variants across 5 full years (`60+` calendar months, including the 2022 bear market) under BlackBull's measured cost card to settle `monthly DSR >= 0.95`.

---

## D-073 — Gate B2 Decisive Verdict: 5.9-Year (2021–2026) Multi-Regime US Equity 5m ORB Kills Path A on BlackBull CFDs (`0/8` Pass; True Gross Edge `+0.08R` Consumed by `0.09–0.14R` CFD Friction)

**Date:** 2026-11-21
**Status:** Rejected / Closed — **Path A (5-minute ORB on BlackBull US Equity CFDs) is NOT deployable.** Do not deploy; Gate B2 worked exactly as designed and prevented live deployment of a 1-year regime artifact.

### Data & Execution

Upgraded `scripts/fetch_alpaca_us_m5.py` to persistent HTTP Keep-Alive + gzip + 4-worker concurrency and downloaded **83/83 core US equities** (`~9.5M` split-adjusted M5 bars + `1,476–1,479` D1 bars per stock, common window **`2021-02-16 .. 2026-11-20`**, `1,446` trading days, `73–83` active stocks/day — spanning the 2021 bull, 2022 bear market, 2023 recovery, 2024 AI trend, and 2025–2026 regimes) into `data/cache/us_equities_alpaca.sqlite` (gitignored). Replayed all 8 pre-declared ORB variants under BlackBull's measured cost card (`$0.04` median spread + `$0.01/sh/side` commission, `$0` swap, `1:5` leverage). Raw outputs: `docs/analysis/d073-us-equities-5y-orb-study.txt` and `docs/analysis/d073-us-equities-5y-yearly-breakdown.txt`.

### 1. Full 5.9-Year Replay (`0.35%` risk & `0.15%` low-risk continuous)

- **At `0.35%` risk across all 4 suites (`$0.00`, `+$0.04/sh`, `+$0.10/sh`, 25% margin cap):** **`0 of 8` pass.** Every variant breached the 10% halt within Years 1–2 (`3,131–5,910 kill_switch` vetoes), freezing for the rest of the 5.9-year window (`DSR = 0.000`).
- **At `0.15%` low risk (61 months continuous, `+$0.00` extra slip / `+$0.04/sh` RT slip):**

| Variant (83 stocks, 2021–2026, `0.15%` risk) | `+$0.00` slip: trades / gross / net / PF / E[R]g / E[R]n / DSR | `+$0.04/sh` RT: trades / net / PF / E[R]n / DSR |
|---|---|---|
| `V1_Control` (unfiltered) | 1,214 / +302 / −142 / 0.96 / +0.052 / −0.035 / 0.126 | 665 / −175 / 0.90 / −0.065 / 0.101 |
| `V2_RVOL1.5` (`stop=OR`) | 1,788 / +593 / −181 / 0.96 / +0.075 / −0.029 / 0.065 | 1,284 / −270 / 0.91 / −0.047 / 0.010 |
| `V4_GAP_RVOL` (`stop=OR`) | 3,148 / +983 / −193 / 0.97 / +0.079 / −0.012 / 0.035 | 1,016 / −258 / 0.88 / −0.054 / 0.008 |
| `V6_RELRNG` (price-only) | 3,585 / **+1,066** / +184 / 1.03 / **+0.078** / +0.013 / 0.130 *(0 KS)* | 1,466 / −211 / 0.92 / −0.044 / 0.027 |
| `V8_GAP_LONG` (long-only) | 871 / +11 / −305 / 0.83 / +0.021 / −0.082 / 0.008 | 590 / −311 / 0.76 / −0.138 / 0.000 |

### 2. Year-by-Year Causal Signal Decomposition (`0.25%` risk, reset each year, `$0` extra slip)

| Year | `V2_RVOL1.5` Gross E[R] / Net E[R] / Net NZD | `V6_RELRNG` Gross E[R] / Net E[R] / Net NZD | `V8_GAP_LONG` Gross E[R] / Net NZD |
|---|---|---|---|
| **2021** | +0.133 / +0.038 / +147 | +0.104 / +0.041 / +277 | +0.037 / −163 |
| **2022** *(bear)* | +0.055 / −0.037 / −210 | +0.042 / −0.017 / −15 | +0.004 / −266 |
| **2023** | +0.071 / −0.042 / −265 | +0.108 / +0.039 / +263 | −0.076 / −212 |
| **2024** *(AI bull)* | **+0.253** / **+0.163** / **+1,014** | +0.087 / +0.033 / +109 | +0.072 / −70 |
| **2025** | +0.075 / −0.001 / −55 | +0.067 / +0.021 / +77 | −0.042 / −248 |
| **2026** | +0.051 / −0.016 / −106 | +0.088 / +0.044 / +210 | +0.065 / −24 |

### Why Path A Failed Multi-Year Verification

1. **The 5m ORB effect is real *gross* — and too thin for retail CFD friction.** Both `V2_RVOL1.5` and `V6_RELRNG` were **gross-positive in 6 of 6 calendar years (`+0.075R` to `+0.10R` average gross expectancy)**, confirming Zarattini et al.'s directional phenomenon exists. However, BlackBull's minimum retail CFD friction (`$0.04` spread + `$0.02/sh` RT commission = `0.06–0.09R`, rising to `0.10–0.14R` with `+$0.04/sh` opening-bell slippage) eats 100% of that gross edge in normal years (only 2024's trend regime cleared it on `V2`).
2. **D-071's 2026 `V2` win (`+511`) and D-072's 2026 `V8` win (`+441`) did not survive 6-year multi-regime testing:** `V8_GAP_LONG` was net-negative in **6 of 6 years** (`2021..2026`), and `V2_RVOL1.5` was net-negative in **4 of 6 years** (`2022, 2023, 2025, 2026`).
3. **Structural synthesis across D-001…D-073:** On BlackBull retail CFDs at 3,400 NZD, intraday 5m/15m strategies are killed by **spread + commission per bar** (`0.09–0.31R`), while multi-week H4/D1 strategies are killed by **retail overnight financing** (`−6.45%/yr` indices, `−6.31 pips/night` gold) and **minimum lot floors**. Any viable strategy for this account must break BOTH constraints simultaneously (either low-turnover multi-day holds with negligible swap/no leverage drag on a `$0`-commission fractional-share API like Alpaca cash ETFs/equities, or short 2–5 day equity/ETF mean-reversion where the gross move is `3–5%` vs `~0.08%` swap).

---

## D-074 — Head-to-Head Venue Study (Alpaca Cash vs BlackBull CFDs, 2021–2026): `A4` Weekly 5-Macro Risk-Parity Trend on Alpaca Delivers `+7.58%/yr`, `5.39%` MTM DD, `6/6` Positive Years, `DSR 0.909`; Equity Mean-Reversion Fails on Both Venues

**Date:** 2026-11-21
**Status:** Recorded — **Strongest candidate in project history (`A4` on Alpaca Cash clears 4 of 5 gates, missing `DSR >= 0.95` only by 0.041 at inflated 10 bps RT spread); Option 2 (BlackBull 2–5d equity CFD mean-reversion) rejected.**

### Data & Exact Head-to-Head Setup

Fetched **6.3 years (`2020-07-27 .. 2026-11-20`)** of dividend+split total-return (`adjustment=all`) D1 bars from Alpaca for 12 cross-asset macro ETFs + 83 core US equities into `data/cache/us_d1_total_return.sqlite` (`scripts/fetch_alpaca_d1_total_return.py`). Common evaluation window after 252-day warmup: **`2021-08-02 .. 2026-11-20` (5.3 years, 64 calendar months, covering the 2022 stocks+bonds bear market)**. All signals use strictly prior-day closes (`<= t`), executed at next-day open (`t+1`), with turnover-only ETF rebalancing (never fake-churning unchanged holdings), true daily MTM equity tracking, D-010 `KillSwitch` (10%/15%) on daily MTM equity, live two-pass DSR (`n_trials = 8`), and D-070's `5.07%/yr` hurdle (`scripts/swing_head_to_head_study.py`, raw output: `docs/analysis/d074-swing-head-to-head.txt`).

### Results (`3,400 NZD`, Suite 1 realistic costs vs Suite 2 2× cost stress)

*Reference passive benchmarks (not in `n_trials`, no KillSwitch): `SPY` = `+10.31%/yr`, `MTM_DD 24.5%`, `MTM_SR +0.67` (`2022: −18.2%`); `SHY` (1–3y T-Bills) = `+1.82%/yr`, `MTM_DD 5.7%`, `MTM_SR +0.94` (`2022: −3.8%`).*

| Strategy (`3,400 NZD`, 2021-08..2026-11) | Suite 1 (Base): CAGR / MTM_DD / MTM_SR / Calmar / DSR | Suite 2 (2× Cost): CAGR / MTM_DD / MTM_SR / DSR | Notes |
|---|---|---|---|
| **A1 [Alpaca]** Antonacci GEM (`SPY/EFA/IEF/SHY`) | −0.65% / 11.5% / −0.06 / −0.06 / 0.002 | −0.67% / 11.6% / −0.07 / 0.002 | Halted in 2022 (`kill_switch: 55`) |
| **A2 [Alpaca]** 10-ETF Vol-Target Trend (`7%v+SHY`) | −0.78% / 10.8% / −0.12 / −0.07 / 0.004 | −0.84% / 10.8% / −0.13 / 0.005 | Touched 10.8% in 2022–23 (`kill_switch: 37`) |
| **A3 [Alpaca]** 10-ETF Top-3 6m Mom (`8%v+SHY`) | −1.74% / 10.8% / −0.37 / −0.16 / 0.000 | −1.82% / 10.9% / −0.38 / 0.000 | Halted in 2022 (`kill_switch: 51`) |
| **A4 [Alpaca] Weekly 5-Macro Risk-Parity Trend** (`SPY/TLT/GLD/DBC/UUP + SHY`) | **+7.58%** / **5.39%** / **+1.25** / **+1.41** / **0.909** | **+6.76%** / **5.58%** / **+1.13** / **0.860** | **6/6 years positive** (`2022: +3.5%`), `39/61` mo+, `0` KS vetoes, **4/5 gates PASS** |
| **B1 [Alpaca]** Connors `RSI(2)<10` (83 eq) | +0.10% / 13.9% / +0.09 / +0.01 / 0.185 | −0.61% / 11.1% / −0.02 / 0.190 | Halted in 2022 (`kill_switch: 3133`) |
| **B2 [BlackBull]** Connors `RSI(2)<10` (83 eq) | +0.59% / 12.4% / +0.15 / +0.05 / 0.187 | +0.34% / 12.4% / +0.12 / 0.268 | Halted in 2022 (`swap: −101`, `ks: 3021`) |
| **B3 [Alpaca]** Connors `RSI(2)<5` (50% cap) | +1.57% / 11.3% / +0.25 / +0.14 / 0.020 | −0.05% / 10.8% / +0.04 / 0.048 | Negative in 2022, 2025, 2026 |
| **B4 [BlackBull]** Connors `RSI(2)<5` (50% cap) | +0.87% / 10.3% / +0.18 / +0.09 / 0.013 | +0.41% / 10.6% / +0.10 / 0.057 | **`403 sizing_refused`**, **`swap: −157.6`**, `comm: 69.7` |

### Key Findings

1. **`A4` (Alpaca Cash 5-Macro Risk-Parity Trend) is by far the best risk-adjusted result across 74 decisions:**
   - Year-by-year (Suite 1, conservative `10 bps RT` spread): `2021 +0.8%`, **`2022 +3.5%` (vs `SPY −18.2%` & `TLT −31%`)**, `2023 +8.4%`, `2024 +11.5%`, `2025 +12.9%`, `2026 +3.5%` — **6 of 6 calendar years positive**, `Calmar +1.41`, `MTM_SR +1.25` (nearly **2× SPY's Sharpe** at **4.5× lower drawdown**), `0` KillSwitch triggers, and still **`+6.76%/yr` (`MTM_DD 5.58%`)** under 2× cost stress (`20 bps RT`).
   - Why it worked where every BlackBull CFD failed: (a) **genuinely orthogonal 5-pillar macro diversification** (`DBC` commodities and `UUP` US Dollar trended up in 2022 while equities/bonds fell), (b) **zero overnight swap** and **`$0` commission** on 1× cash ETFs, (c) **fractional shares** let 3,400 NZD allocate exact risk-parity weights across all 5 sleeves without minimum-lot refusals, and (d) **24/7 native Linux REST API** (no GUI/weekly 2FA).
   - Missed `DSR >= 0.95` only marginally (`0.909` vs `0.95`) under an artificially wide `10 bps RT` spread assumption (`161 NZD` drag) and using duration-exposed `SHY` (`−3.8%` in 2022) instead of 0–3m T-bills (`BIL`/`SGOV`).
2. **Option 2 (2–5 day Connors `RSI(2)` equity mean-reversion) fails on BOTH venues** (`CAGR <= 1.57%/yr`, `DSR <= 0.19`, breaching 10% DD), and BlackBull CFD execution degraded it further via **`403` 1-share refusals** and **`−157.6 NZD` overnight swap**.
3. **Mandatory Next Verification Gate (D-075) before deploying `A4`:** Test `A4` over **18+ years (`2008–2026`, including the 2008 GFC −55% crash, 2011, 2015, 2018 Q4, and 2020 COVID −34% crash)** using `BIL` (0–3m T-bills) vs `SHY`, realistic ETF NBBO spreads (`2–3 bps/side`) + 2× stress, and monthly/bi-weekly/weekly cadence sensitivity to verify D-062 crash survival and `DSR >= 0.95`.

---

## D-075 — FIRST 5-GATE PASS IN PROJECT HISTORY: 18.9-Year (`2008–2026`) Crash-Test Confirms 5-Macro Risk-Parity Trend (`M1`/`M3`/`M4`) on Alpaca Cash Survives GFC, COVID, 2022 Bear Market, and 5× Cost Stress

**Date:** 2026-11-22
**Status:** **ACCEPTED FOR PAPER-TRADING BUILD** — First strategy family across 75 decisions to clear **all 5 acceptance gates (`validation/scoring.py`) + 18.9-year daily MTM max DD `< 10%`** across both realistic ETF costs (`2 bps/side`) and conservative stress (`5–10 bps/side`), with zero parameter re-tuning on `M1` (exact D-074 `A4` replica).

### Data Integrity & Out-of-Sample Scope

Cached 19-year dividend+split total-return daily OHLC bars (`2007-01-03 .. 2026-11-20`, `4,903–5,004` trading days/ETF) for `SPY`, `TLT`, `GLD`, `DBC`, `UUP`, `SHY`, and `BIL` in `data/cache/macro_etfs_19y.sqlite` (gitignored, `scripts/macro_rp_18y_crash_study.py`). Cross-checking `2022-01-03 .. 2026-11-20` total returns against our local Alpaca `adjustment=all` cache confirmed **`0.02%–0.19%` agreement across all 6 overlapping ETFs** (`SHY −0.02%`, `TLT +0.03%`, `GLD −0.07%`, `UUP −0.07%`, `DBC −0.09%`, `SPY −0.19%`). Evaluation spans **`2008-01-02 .. 2026-11-20` (18.9 years, 227 months)** — `13.5` years completely out-of-sample prior to D-074's `2021-08..2026-11` sample. Raw output: `docs/analysis/d075-macro-rp-19y-crash-study.txt`.

### Results Across All 3 Cost Suites (`3,400 NZD`, 1× Alpaca Cash, `$0` comm, `$0` swap)

*Passive benchmarks (`18.9y`, not in `n_trials`): `SPY` = `+10.53%/yr`, `MTM_DD 52.4%`, `MTM_SR +0.61`; `BIL` = `+1.32%/yr`, `MTM_DD 0.8%`.*

| Variant (`SPY/TLT/GLD/DBC/UUP` + Cash) | Suite 1 (`2 bps/s`): 18.9y CAGR / MTM_DD / SR · 5y CAGR / MTM_DD / SR · Pass? | Suite 2 (`5 bps/s`, 2.5×): Pass? | Suite 3 (`10 bps/s`, 5×): Pass? | D-074 Cross-Family DSR (`N=8, v=0.030`) |
|---|---|---|---|---|
| **M1: A4 Exact Replica** (`Weekly, SHY, 7%v, 0%db`) | **+5.76%** / **7.55%** / +0.96 · **+8.57%** / **4.78%** / +1.37 · **PASS** | **PASS** (`+8.10%` / `7.92%`) | **PASS** (`+7.33%` / `8.54%`) | **`0.963` (PASS)** |
| **M2: A4 + BIL Cash** (`Weekly, BIL, 7%v, 0%db`) | **+5.29%** / **8.66%** / +0.92 · **+8.73%** / **4.78%** / +1.44 · **PASS** | **PASS** (`+8.28%` / `9.13%`) | fail (`10.34%` DD) | — |
| **M3: A4 + BIL + 2%db** (`Weekly, BIL, 7%v, 2%db`) | **+5.20%** / **8.64%** / +0.91 · **+8.79%** / **4.77%** / +1.45 · **PASS** | **PASS** (`+8.35%` / `9.26%`) | fail (`10.44%` DD) | **`0.985` (PASS)** |
| **M4: A4 Bi-Weekly + BIL + 2%db** (`7%v`) | **+4.86%** / **8.31%** / +0.84 · **+8.11%** / **5.41%** / +1.34 · **PASS** | **PASS** (`+7.82%` / `8.64%`) | **PASS** (`+7.33%` / `9.56%`) | **`0.956` (PASS)** |
| **M5: A4 Monthly + BIL + 2%db** (`7%v`) | +4.37% / 13.61% / +0.80 · +6.80% / 5.41% · fail (`DD > 10%`) | fail (`11.69%` DD) | fail (`11.40%` DD) | — |
| **M6: A4 Weekly + BIL + 2%db** (`9%v`) | +5.60% / 9.2% · +9.1% / 5.5% · **PASS** (Suite 1 & 2) | **PASS** (`+8.70%` / `9.43%`) | fail (`10.48%` DD) | — |

### Crisis Episode Stress Table (Suite 1 — `2 bps/side`: Period Return / Intrawindow MTM DD)

| Strategy | 2008–09 GFC | 2011 Euro/US | 2015–16 Oil/CN | 2018 Q4 Taper | 2020 COVID | 2022 Bear Mkt | Positive Years |
|---|---|---|---|---|---|---|---|
| **SPY** *(ref)* | −51.9% / 51.9% | −18.5% / 18.5% | −11.8% / 13.0% | −19.3% / 19.3% | −33.7% / 33.7% | −24.5% / 24.5% | 16/19 |
| **M1 (`Weekly, SHY`)** | **+6.8% / 5.4%** | **+4.8% / 4.6%** | −3.1% / 7.0% | **−0.4% / 3.7%** | **+0.8% / 4.5%** | **+6.5% / 4.4%** | **16/19** |
| **M3 (`Weekly, BIL, 2%db`)** | **+6.0% / 5.6%** | **+4.2% / 5.3%** | −4.4% / 7.9% | **−1.6% / 3.7%** | **−2.0% / 3.8%** | **+9.4% / 3.9%** | **16/19** |
| **M4 (`Bi-Weekly, BIL, 2%db`)** | **+5.9% / 6.0%** | **+2.4% / 5.7%** | −2.6% / 4.5% | **−2.7% / 3.3%** | **−3.2% / 5.8%** | **+8.8% / 4.2%** | **15/19** |

### Selection & Disclosures

- **Primary candidate for paper trading:** **`M1` (Weekly, `SHY`, `7%` target vol)** or **`M3` (Weekly, `BIL`, `7%` target vol, `2%` deadband)** — `M1` has the lowest 18.9-year drawdown (`7.55%`, worst episode `2015-03..2015-12`, zero KillSwitch triggers across 19 years, passes even at **5×** cost stress `20 bps RT`), while `M3` delivers stronger 2022–2026 performance (`+8.79%/yr`, `MTM_SR +1.45`, `DSR 0.985` under D-074 variance) by removing `SHY`'s 1–3y rate duration. `M4` (Bi-Weekly, `BIL`, `2%` deadband) also passes all 3 cost suites at 30% lower turnover (`5.05×/yr`).
- **Disclosures:** (1) Returns are USD-denominated on Alpaca; an NZD-funded investor carries unhedged `USD/NZD` FX translation variance (historically counter-cyclical during global equity crashes). (2) Before funding live capital, verify Alpaca live brokerage eligibility/tax treatment (NZ FIF rules) and run **paper trading on Alpaca's paper REST API** (`paper-api.alpaca.markets`) to confirm live fractional-share fills, NBBO slippage `<= 2 bps/side`, and unattended 24/7 Linux execution.

---

## D-076 — Production Alpaca Paper-Trading Runner Built & Live-Verified (`M3` Default, Zero Dependencies, 24/7 Linux `systemd` Ready)

**Date:** 2026-11-22
**Status:** Accepted — **Built, unit-tested (22 new tests, 1,048 total), and live dry-run verified against `paper-api.alpaca.markets`.**

### What Was Built

1. **Zero-dependency Alpaca REST v2 Client (`broker/alpaca_client.py`):**
   - Pure stdlib `http.client.HTTPSConnection` with Keep-Alive, gzip, transient 429/5xx retries, nanosecond RFC-3339 timestamp parsing, and zero credential leaks.
   - **Hard paper-only safety lock:** defaults to `paper-api.alpaca.markets` and refuses `api.alpaca.markets` unless BOTH `allow_live=True` AND `ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND` are explicitly set.
   - Live probe verified all 7 ETFs (`SPY`, `TLT`, `GLD`, `DBC`, `UUP`, `SHY`, `BIL`) are `active`, `tradable = True`, and `fractionable = True` on Alpaca Paper API.
2. **Pure Causal Signal Engine & Rebalance Planner (`strategies/macro_risk_parity.py`):**
   - Implements exact D-075 presets (`m3` default: `Weekly, BIL, 7%v, 2% deadband`; `m1`: `Weekly, SHY, 7%v`; `m4`: `Bi-Weekly, BIL, 7%v, 2% deadband`), verified to `1e-12` parity against D-075's backtest indicator math.
   - Refuses stale (`> 6d`) or short (`< 127` bar) series loudly; enforces `25 bps` live spread guard on buys/trims without ever blocking a KillSwitch defensive exit; uses exact `qty` on full exits (zero dust shares) and `notional_usd` with a `0.5%` buy cash buffer; generates deterministic idempotent `client_order_id` (`mrp-<preset>-YYYYMMDD-SYM-SIDE-v1`).
3. **Persistent State & Slippage Telemetry (`risk/alpaca_state.py`):**
   - SQLite ledger at `state/alpaca_macro_rp.sqlite` (gitignored) persisting all-time equity high-water mark across VPS reboots for D-010 `KillSwitch` (`10%` soft halt rotates 100% into `BIL`/`SHY`), weekly/biweekly period idempotency (`YYYY-Www` / `YYYY-BWnn`), daily MTM equity snapshots, and signed per-fill execution slippage (bps vs pre-trade quote mid) to audit live fills against D-075's `2 bps/side` assumption.
4. **CLI & 24/7 Linux VPS Deployment (`scripts/alpaca_macro_runner.py`, `deploy/alpaca-macro-rp.service`, `deploy/README.md`):**
   - Modes: `--dry-run` (default safe preview), `--execute` (sells first, waits for fills, refreshes post-sell cash, scales buys if needed, records fills), `--snapshot` (daily 16:05 NY MTM check), `--status`, and `--daemon` (24/7 loop: daily 16:05 NY snapshot + weekly Monday 09:35 NY rebalance after 5-minute opening-auction settle).
   - Supports `--capital-cap-usd` (e.g., `1860` ≈ `3,400 NZD`) so exact target fractional sizing can be paper-tested inside a `$100k` paper account without resetting the account.

### Live Paper API Verification (`--dry-run --preset m3 --capital-cap-usd 1860`)

- Verified read-only against `paper-api.alpaca.markets` on `2026-11-21`: fetched live account (`ACTIVE`), clock (`next_open=2026-11-23 09:30 EST`), all 6 `M3` asset specs, and 180+ trading days of total-return D1 bars.
- Computed exact defensive target allocation for Monday `2026-11-23` open (`SPY −9.3%`, `GLD −24.3%`, `DBC −5.2%`, `TLT −0.2%` all inactive; **`UUP +5.9%/+6.7%` → `35.0%` (`$647.75`)** and **`BIL` → `65.0%` (`$1,202.96`)**, total `$1,850.71` with exact 0.5% cash buffer).

---

## D-077 — NZD-Translated FX Audit & Pre-Open Runner Hardening (Sleeve Cash Ledger, Spread-Guard Retry, Webhook Alerts)

**Date:** 2026-11-22
**Status:** Accepted — Empirical FX disclosure recorded (`docs/analysis/d077_macro_rp_nzd_study.txt`); runner hardened & verified (1,055 unit tests passing).

### 1. NZD-Translated 18.9-Year Audit (`scripts/research/macro_rp_nzd_study.py`)

Measured what a New Zealand retail investor funding Alpaca with `3,400 NZD` actually experiences in **NZD terms** when translating D-075 daily USD equity through daily `NZD/USD` spot (`2008-01-02 .. 2026-11-20`, `NZD/USD` moved `0.7754 -> 0.5481`, `−1.82%/yr` drift, **`12.10%` ann. vol**):

| Strategy (`2 bps/s` Alpaca NBBO) | 18.9y USD CAGR / DD / SR | 18.9y NZD CAGR / DD / SR | 5y USD CAGR / DD / SR | 5y NZD CAGR / DD / SR | 2008 GFC (NZD) | 2020 COVID (NZD) | 2022 Bear (NZD) |
|---|---|---|---|---|---|---|---|
| **M3 (`Weekly BIL, 2%db`, Default)** | +5.16% / **8.64%** / +0.91 | **+7.11%** / 36.84% / +0.59 | +8.79% / **4.77%** / +1.45 | **+14.22%** / 15.06% / +1.26 | **+66.0%** | **+11.4%** | **+33.4%** |
| **M1 (`Weekly SHY`)** | +5.72% / **7.55%** / +0.96 | **+7.68%** / 33.80% / +0.62 | +8.57% / **4.78%** / +1.37 | **+13.99%** / 14.87% / +1.24 | **+67.3%** | **+14.6%** | **+29.8%** |
| *BM: `BIL` Only (100% USD T-Bills)* | +1.32% / 0.78% / +2.81 | +3.20% / 44.27% / +0.32 | +3.78% / 0.04% / +14.65 | +8.96% / 13.51% / +0.89 | +59.4% | +14.0% | +22.7% |
| *BM: `SPY` Buy & Hold* | +10.60% / 51.87% / +0.61 | +12.65% / 27.49% / +0.70 | +9.56% / 24.50% / +0.61 | +15.03% / 20.52% / +0.84 | −24.6% | −24.7% | −8.0% |

**Key empirical takeaways:**
1. **Massive NZD crisis protection:** Because NZD falls sharply during global risk-off events (`−36.2%` in 2008 GFC, `−12.0%` in 2020 COVID, `−18.0%` in 2022), unhedged `M3` delivered `+66.0%` (GFC), `+11.4%` (COVID), and `+33.4%` (2022) in NZD, beating USD T-bills (`BIL`) by `+3.91%/yr` over 18.9y and `+5.26%/yr` over the recent 5y (`6/6` positive NZD years `2021–2026`).
2. **FX volatility dominates NZD drawdowns:** `NZD/USD` (`12.10%` ann. vol) is `> 2×` more volatile than `M3` itself (`5.73%` USD vol). During post-crash NZD surges (2009–2011), even risk-free USD T-bills suffered a `44.3%` NZD drawdown (`M3`: `36.8%` NZD vs `8.64%` USD).
3. **Operational rule:** Keep D-010 KillSwitch anchored in **USD** (measuring strategy health cleanly without FX false halts), and treat Alpaca USD capital as long-horizon USD allocation — not short-term NZD cash needed during an NZD rebound.

### 2. Pre-Open Production Runner Hardening

1. **Fixed `--capital-cap-usd` KillSwitch blindness (`risk/alpaca_state.py`, `scripts/alpaca_macro_runner.py`):** Replaced `max(managed_val, capital_cap_usd)` with a persistent virtual sleeve cash ledger (`kv_state.sleeve_cash_usd`, debited on BUY fills, credited on SELL fills) so sleeve drawdowns inside a `$100k` paper account trigger D-010 KillSwitch accurately, gains compound naturally, and `--status` displays true sleeve weights.
2. **Bounded spread-guard retry:** When an order is skipped by the `25 bps` live NBBO spread guard, the run finishes as `deferred_spread` (`rc=6`) instead of marking the week complete, and the daemon retries after a 15-minute cooldown (capped at `MAX_SPREAD_RETRIES = 3`, finalizing as `completed_partial_spread`).
3. **Zero-dependency webhook alerts (`core/alerts.py`):** Optional `ALERT_WEBHOOK_URL` in `.env` (Discord, Slack, or `ntfy.sh` via stdlib `urllib`, zero pip deps, URL/token redacted on errors) notifies on weekly fills + slippage, KillSwitch transitions, and rate-limited daemon errors (`./start_paper_daemon.sh --test-alert`).

---

## D-078 — Post-Audit Paper Runner Remediation (Dividends, KillSwitch Persistence, `order_tag` Retries, Daemon Error Backoff)

**Date:** 2026-11-27
**Status:** Accepted — All 4 audit bugs fixed, unit-tested (5 new regression tests, 1,062 total passing), live `/v2/account/activities/DIV` endpoint verified, zero third-party runner deps preserved.

### Fixes Implemented

1. **Virtual Sleeve Cash Dividend Reconciliation (Bug 1 — `broker/alpaca_client.py`, `risk/alpaca_state.py`, `scripts/alpaca_macro_runner.py`):**
   - Added `AlpacaClient.list_dividend_activities(after_date=...)` (`GET /v2/account/activities/DIV`, paginated, verified live against `paper-api.alpaca.markets`).
   - Added idempotent `applied_sleeve_dividends` table + `apply_sleeve_dividend()` + `sleeve_start_date()` in `AlpacaStateStore` so monthly ETF cash dividends (`BIL`, `SHY`, `SPY`, `TLT`, `DBC`) credit `sleeve_cash_usd` exactly once and survive `--repair-state`, preventing `~3.5–4.5%/yr` phantom understatement and false ex-dividend drawdowns when `--capital-cap-usd` is active.
   - Reconciled automatically before every rebalance, daily EOD snapshot, `--repair-state`, and hourly in daemon heartbeats.
2. **Persisted KillSwitch Hysteresis & Weekly Cooldown (Bug 2 — `risk/alpaca_state.py`, `scripts/alpaca_macro_runner.py`):**
   - Persisted `ks_halted_at_drawdown` (`>= 15%` hard halt), `ks_reduced_at_drawdown` (`>= 10%` soft halt), and `ks_periods_since_halt` in `kv_state`.
   - Configured `ALPACA_KILLSWITCH_CONFIG = KillSwitchConfig(cooldown_trades=4)` (4 weekly rebalance periods ≈ 1 month cooldown on hard halt; `2%` recovery margin on both soft and hard halts).
   - `advance_period=True` is passed **only** on scheduled rebalance cycles (never on 15m heartbeats or `--status` reads), eliminating `10.05% -> 9.95%` boundary oscillation across restarts.
3. **Dynamic `order_tag` Across Two-Pass Spread Retries & Forced Runs (Bug 3 — `risk/alpaca_state.py`, `scripts/alpaca_macro_runner.py`):**
   - Added `AlpacaStateStore.next_order_tag(period_key, preset)` returning `v{1 + prior_deferred_or_completed}` and passed it into `build_rebalance_plan(order_tag=...)`.
   - Follow-up legs after a `deferred_spread` pass or `--force` run get fresh `-v2`/`-v3` `client_order_id`s instead of colliding on `-v1`, while `partial_failure` timeout retries intentionally retain the same tag so `_submit_idempotent` still prevents double-ordering.
4. **Daemon Error Backoff & Persisted Retry Cap for `rc=3` / `rc=5` (Bug 4 — `risk/alpaca_state.py`, `scripts/alpaca_macro_runner.py`):**
   - Applied 15-minute backoff (`ERROR_RETRY_COOLDOWN_S`) and persisted per-period cap (`MAX_ERROR_RETRIES = 3`, tracking `partial_failure` rows + `safety_block_count`) to `rc in (3, 5)` so failures never tight-loop every 60 seconds during market hours.
   - Emits a single high-priority webhook alert once the retry cap is exhausted and pauses automatic retries for that period until next week or manual `--force`.

### Open Live-Readiness Items Tracked (Before Any Real Capital)
- Confirm Alpaca's live policy for NZ non-US accounts holding **PTP ETFs** (`DBC`, `UUP`, IRS Section 1446(f) 10% gross withholding) and benchmark corporate alternatives (`PDBC`) if restricted.
- Monitor IEX vs. SIP spread-deferral rate on `DBC`/`UUP` and verify T+1 cash-account settlement rules during the 2–3 month paper run.











