# DEV_STATE — Forex Trading Bot

**Purpose:** the resumable state of this project. Load this file first at the start of any
development session — human or agent — before touching code. It records where we are, what
is decided, what is blocked, and what happens next.

**Last updated:** 2026-10-04
**Current phase:** **Phase 1 — Foundations, in progress.** Core built and tested (96 passing);
cTrader adapter outstanding (needs a Pepperstone demo account).
**Repo:** `D:\github\Forex-Trading-Bot` · branch `main` · commits pushed

---

## 1. Read this first

| Document | Role |
|---|---|
| `docs/SPECIFICATIONS.md` | **What to build and why.** Requirements (R-x.y), gates (G-x), open decisions (OD-x). |
| `docs/DECISIONS.md` | Locked decisions with rationale. Append-only. |
| `docs/research/01`…`06` | Evidence library (~22,300 words, ~240 citations). Answers "why is this a requirement?" |
| `docs/QUESTIONS.md` | Answered. Q19 and Q20 newly opened. |
| `docs/DEV_STATE.md` | This file. Where we are right now. |

**Rule:** if the spec and the research disagree, the research wins and the spec is a bug.
If the spec and `DECISIONS.md` disagree, `DECISIONS.md` wins and the spec is stale.

---

## 2. Snapshot

**What exists today:**

- Git repo, 3 commits on `main`, pushed to `github.com/MossIV/Forex-Trading-Bot` (private).
- Repo scaffolding: `.gitignore`, `docs/`.
- Six completed research documents (verified present, spot-checked).
- Specifications v0.1 (draft) and a decision log carrying **D-001…D-012**.
- All 18 onboarding questions answered and recorded as decisions.

**What does not exist:** any code, any config, any tests, any broker connection.

**The one blocker:** D-002. The stated capital (500 NZD ≈ USD 292) **cannot express the
specified 0.5% risk-per-trade rule** at Pepperstone's 0.01-lot minimum. See §5.

---

## 3. Locked decisions

| # | Decision | Date |
|---|---|---|
| **D-001** | `Forex-Trading-Bot` is a **fresh build**, not a migration. `Trading_Bot` is reference material only. | 2026-10-04 |
| **D-002** | Capital **500 NZD** — ⚠️ **accepted as stated, but flagged unworkable for the risk model.** | 2026-10-04 |
| **D-003** | Broker: **Pepperstone (ASIC)** — accepts NZ, no minimum deposit, cTrader Open API, cross-platform. | 2026-10-04 |
| **D-004** | Validation posture: **strict** (all gates), time-boxed 3 months. | 2026-10-04 |
| **D-005** | Universe: 6–8 majors/crosses, **H4 + D1**, pruned by measured correlation. No metals/oil/indices. | 2026-10-04 |
| **D-006** | Scope: **forex only**, **own account only**, **personal** structure. | 2026-10-04 |
| **D-007** | Hosting: stay on **Oracle Always Free**; **free data only**; **$0/month** cost ceiling. | 2026-10-04 |
| **D-008** | Deployment: **bare-metal `systemd`** + venv (not containerised). | 2026-10-04 |
| **D-009** | Deferred: **dashboard** and the **Value (PPP/REER) leg**. | 2026-10-04 |
| **D-010** | Drawdown tolerance **15%** → halts tightened to **10% soft / 15% hard**. | 2026-10-04 |
| **D-011** | Session policy: **conservative first** — London/NY overlap, avoid rollover and weekly open. | 2026-10-04 |
| **D-012** | Open items: tax ruling outstanding; leverage semantics; IBKR margin answer now moot. | 2026-10-04 |
| **D-013** | ✅ **Capital plan: paper at NZD 1,700, live at NZD 3,400** — resolves the D-002 blocker. | 2026-10-04 |
| **D-014** | Leverage: **conservative, never assuming above 30:1**; margin ≤ 25% of equity. | 2026-10-04 |
| **D-015** | **Free-data quality:** ~6–14 missing weekdays/pair/year; Yen pairs ~2× worse. Backtester must define an explicit missing-bar policy. (Also fixed a DST gap-classification bug in our own checker.) | 2026-10-04 |
| **D-016** | **Universe correlation measured:** 8 candidates → ~5 independent units. Recommended prune to 6 (drop NZDUSD, GBPJPY). *Awaiting user confirmation.* | 2026-10-04 |

---

## 4. Phase tracker

Gates are defined in `SPECIFICATIONS.md` §6/§7. **Do not start a phase before the previous
gate passes.**

- [x] **Phase 0 — Spec lock** ✅ **G-0 PASSED**
  - [x] Research complete (6 docs verified, spot-checks passed)
  - [x] Draft spec written (v0.1)
  - [x] Spec reviewed by user
  - [x] All 18 onboarding questions answered
  - [x] Answers recorded as D-002…D-012
  - [x] Q19 resolved (capital) → D-013
  - [x] Q20 resolved (leverage) → D-014
  - [x] `SPECIFICATIONS.md` amended to v0.2 with D-001…D-014
- [ ] **Phase 1 — Foundations** *(in progress — Phase 1a done, 1b pending)*
  - [x] Repo scaffold, `pyproject.toml`, `.venv` on **Python 3.11.15**
  - [x] Core data contracts (`core/contracts.py`: Candle, Tick, Signal, OrderIntent,
        OrderResult, Position, AccountState, SymbolInfo, BrokerHealth)
  - [x] `BrokerAdapter` ABC (`broker/base_adapter.py`) with reconciliation helper
  - [x] Data layer: incremental SQLite cache, integrity checks, feed abstraction
        (Yahoo + synthetic), H4 resampling
  - [x] Test suite — **96 tests passing**
  - [x] Universe correlation matrix measured (G-1 partial) → D-016
  - [ ] cTrader Open API adapter *(needs a Pepperstone demo account)*
  - [ ] Live-data pull from the broker, end-to-end *(G-1 blocker)*
  - **Gate G-1:** live + historical data pulled reliably; universe correlation measured.
    *Historical + correlation: ✅ done. Live broker pull: ⬜ pending.*
- [ ] **Phase 2 — Strategy + signals**: `Strategy` ABC, registry, 2 reference strategies,
  signal logging only (no execution).
  - **Gate G-2:** zero signals emitted without SL/TP.
- [ ] **Phase 3 — Cost model + backtester**: spread/commission/swap modelled.
  - **Gate G-3:** backtest P&L reconciles against a hand-computed trade; triple-swap
    Wednesday modelled.
- [ ] **Phase 4 — Validation harness**: purged walk-forward, CPCV, PBO, DSR, SPA, Monte
  Carlo, trial ledger.
  - **Gate G-4:** harness **fails** a deliberately overfit control strategy.
- [ ] **Phase 5 — Risk manager**: sizing, correlated-book heat, graduated kill-switch.
  - **Gate G-5:** every veto condition fires in a unit test; ruin tables reproduce.
- [ ] **Phase 6 — Paper trading** on the VPS.
  - **Gate G-6:** ≥ 100 executed paper trades AND ≥ 3 months; health verdict correct across
    a weekend.
- [ ] **Phase 7 — Live, minimal size**, phased 10% → 25% → 50% → 100%.
  - **Gate G-7:** ramp completed with predetermined checks; **no re-optimisation** after
    seeing results. **Cannot start at 500 NZD — blocked by D-002.**

---

## 5. Blocked on: nothing

**No blockers.** Phase 0 closed; Phase 1 can begin.

**Resolved:** Q19 (capital) → **D-013**; Q20 (leverage) → **D-014**.

- **Paper at NZD 1,700** — verified to support **H4 strategies only** (0.50–0.60% risk per
  trade at the 0.01-lot minimum). A D1 signal at this size needs 1.06% risk, so the risk
  manager must **refuse it** (new rule **R-10.15**) rather than oversize.
- **Live at NZD 3,400** — supports **both H4 and D1**.

**Outstanding but non-blocking:** the NZ tax ruling (D-012.1) is needed before live money,
and Pepperstone onboarding (V2) is needed before Phase 1's broker adapter can be tested
against a real account. Phase 1's data layer uses free Yahoo data and needs neither.

---

## 5b. Phase 1 preconditions

Phase 1a (credential-free) is **complete**. Remaining preconditions are for Phase 1b only:

- [x] Python interpreter settled — **3.11.15** via uv-managed CPython, `.venv` at repo root.
- [x] Data layer working against free Yahoo data (10,005 bars cached, 8 pairs × 5y).
- [ ] A **Pepperstone cTrader demo account** — required to integration-test the adapter (G-1).
      Free, needs no funding.
- [ ] cTrader Open API **app credentials** (client id/secret) registered.

Everything except the broker adapter is done and tested.

---

## 6. Environment facts

- **Host:** Windows 11, git-bash/MSYS shell. Paths use `/d/github/...` in bash,
  `D:/github/...` for native tools. MSYS path conversion is disabled for native programs.
- **VPS:** Oracle Cloud ARM64, 2 vCPU / 12GB RAM. **At the exact Always-Free ceiling**
  (Oracle halved it from 4/24 on 15 Jun 2026, enforced 18 Aug 2026). Idle instances may be
  reclaimed — see R-14.2.
- **Broker:** Pepperstone (chosen per D-003). Not yet opened.
- **Capital:** paper **NZD 1,700**, live target **NZD 3,400** (D-013). NZD/USD ≈ 0.5842.
- **Other accounts held:** Interactive Brokers (paper applied), MetaTrader 5 demo.
- **Locale:** New Zealand. OANDA unavailable. NZD is the reporting currency.
- **Python:** 3.11+ intended. `python3` is not on PATH; `python` → 3.14.7. **Confirm the
  interpreter before Phase 1.** A `.venv` at repo root is the intended pattern.
- **Tests:** `python -m pytest tests/ -v` from repo root.

---

## 7. Carried-forward pitfalls (do not re-learn these)

From `Trading_Bot`, recorded in `DECISIONS.md` D-001:

1. **Adapter inheritance** — `MT5Adapter` must inherit `BrokerAdapter`. A standalone class
   silently breaks the orchestrator factory. Verify with an `issubclass` assertion.
2. **SL/TP mandatory** — strategies emitting signals without `suggested_sl`/`suggested_tp`
   produce **zero trades** (risk manager rejects them silently).
3. **O(n²) backtest slicing** — `df.iloc[:i+1]` in a loop is quadratic. Use a rolling
   window; precompute indicators over the full frame.
4. **Double-divided percentage** — config `0.5` (meaning 0.5%) was divided by 100 twice.
5. **Free data limits** — Yahoo: ~60d of 15m, ~2y H1, 5y+ D1; no bid/ask, no swap data.
6. **Return vs Sharpe trade-off** — ~22% return @ Sharpe 0.70 vs ~1.6 Sharpe @ ~0% return.
   This is the overfitting signature that motivates Phase 4.

**New:** 7. **The risk manager must hard-fail, never silently oversize**, when the required
stop distance cannot be expressed at the broker's minimum lot size — directly relevant to D-002.

---

## 8. Planned repo layout

Not yet created. Locked in Principle only; exact modules follow the spec's §4 architecture.

```
Forex-Trading-Bot/
├── docs/                 # SPECIFICATIONS, DECISIONS, DEV_STATE, research/
├── broker/               # base_adapter.py (ABC) + ctrader_adapter.py
├── data/                 # feed, incremental historical cache, integrity checks
├── strategies/           # Strategy ABC, registry, reference strategies
├── risk/                 # sizing, correlated heat, kill-switch
├── execution/            # order submission, retries, idempotency, reconciliation
├── state/                # SQLite store; trial ledger (trials.jsonl)
├── backtest/             # cost model + replay engine
├── validation/           # purged WF, CPCV, PBO, DSR, SPA, Monte Carlo
├── monitoring/           # structured logs, metrics, alerting, health verdict
├── core/                 # orchestrator, data contracts
├── config/               # config.example.yaml (config.yaml gitignored)
└── tests/
```

---

## 9. Next actions

1. **Begin Phase 1 (Foundations).** Credential-free work can start immediately:
   repo scaffold, core data contracts (`Candle`, `Tick`, `Signal`, `OrderIntent`,
   `OrderResult`, `Position`, `AccountState`), the `BrokerAdapter` ABC, and the data layer
   with an incremental cache + integrity checks.
2. **Open a Pepperstone cTrader demo** (free, unfunded) and register cTrader Open API app
   credentials — needed before the adapter can be integration-tested against G-1.
3. **Confirm the Python interpreter** and create the `.venv`.
4. **Measure the instrument correlation matrix** (G-1) to prune the 6–8 pair universe.
5. **Book the NZ tax ruling** (D-012.1) — needed before live money, not before the build.

---

## 10. Session log

| Date | Actor | Change |
|---|---|---|
| 2026-10-04 | User | Directed: fresh repo, research specs + requirements for a profit-making forex bot; produce spec + dev-state files. |
| 2026-10-04 | User | Confirmed `Forex-Trading-Bot` is a **fresh, cleaner start** (D-001). |
| 2026-10-04 | Agent | Dispatched 6 parallel research passes → `docs/research/01`…`06`. |
| 2026-10-04 | Agent | Verified all 6 files (22,300 words, ~240 citations); spot-checked 4 high-stakes claims against primary sources — all corroborated. |
| 2026-10-04 | Agent | Wrote `docs/SPECIFICATIONS.md` v0.1 and this file; wrote `docs/QUESTIONS.md`. |
| 2026-10-04 | Agent | Committed in 3 logical commits; set repo-local noreply git identity; pushed to `origin/main`; verified the remote ref. |
| 2026-10-04 | User | Answered all 18 onboarding questions. |
| 2026-10-04 | Agent | Recorded D-002…D-012. Verified Pepperstone facts (no minimum deposit, 0.01-lot minimum, cTrader Open API, NZ accepted). Discovered and documented the capital/minimum-lot conflict. Opened Q19 (capital) and Q20 (leverage semantics). |
| 2026-10-04 | User | Answered Q19 (capital → 3,400 live / 1,700 paper) and Q20 (conservative leverage). |
| 2026-10-04 | Agent | Recorded D-013, D-014. Verified which timeframes each account size actually supports. Amended `SPECIFICATIONS.md` to **v0.2** (resolution table, halts 10%/15%, new rules R-10.14/R-10.15, leverage clause). **Phase 0 closed — G-0 passed.** No blockers remain. |
| 2026-10-04 | User | Confirmed "paper at 1,700" means the paper account is *sized* at 1,700, not already funded. Approved starting Phase 1. |
| 2026-10-04 | Agent | **Phase 1a built:** repo scaffold on Python 3.11.15; `core/contracts.py` (9 contracts); `broker/base_adapter.py` ABC; data layer (SQLite cache, integrity checks, Yahoo/synthetic feeds, H4 resampling); **96 tests passing**. |
| 2026-10-04 | Agent | Pulled 8 pairs × 5y of real D1 (10,005 bars), cached, validated. Found and fixed a **DST gap-classification bug** in the integrity checker (5 false faults per pair per 5y). Recorded **D-015** (free-data quality: 31–71 missing weekdays per pair; Yen pairs ~2× worse) and **D-016** (correlation: 8 candidates → ~5 independent units; recommend pruning to 6). |

---

## 11. Review checklist (for the user)

Phase 0 is closed, so this is now a **Phase 1 kickoff** checklist rather than a spec review.

- [ ] **Skim the v0.2 spec** for anything that now reads wrong after the decisions landed —
      especially §8 (the prose under the resolution table is retained as rationale and may
      still argue for options you rejected) and §5.3 (risk manager).
- [ ] **D-013 interpretation** — confirm "paper at 1,700" means the *paper account is sized at
      NZD 1,700* (so H4-only validation), not that you have already funded 1,700.
- [ ] **Phase 1 go/no-go** — see §9.
- [ ] **Open the Pepperstone cTrader demo** — free and unfunded; unblocks the adapter's G-1
      integration test.
- [ ] **Tax ruling (D-012.1)** — needed before live money only.
- [ ] **Anything over-specified** for a solo project — call it out and I'll cut it.
