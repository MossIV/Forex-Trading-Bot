# DEV_STATE — Forex Trading Bot

**Purpose:** the resumable state of this project. Load this file first at the start of any
development session — human or agent — before touching code. It records where we are, what
is decided, what is blocked, and what happens next.

**Last updated:** 2026-10-04
**Current phase:** Phase 0 (Spec lock) — **decisions recorded; ONE blocker outstanding**
**Repo:** `D:\github\Forex-Trading-Bot` · branch `main` · 3 commits pushed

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

---

## 4. Phase tracker

Gates are defined in `SPECIFICATIONS.md` §6/§7. **Do not start a phase before the previous
gate passes.**

- [ ] **Phase 0 — Spec lock**
  - [x] Research complete (6 docs verified, spot-checks passed)
  - [x] Draft spec written (v0.1)
  - [x] Spec reviewed by user
  - [x] All 18 onboarding questions answered
  - [x] Answers recorded as D-002…D-012
  - [ ] **Q19 resolved (capital)** ← the only item left
  - **Gate G-0:** Q19 resolved; spec amended to fold in D-002…D-012; Phase 0 closed.
- [ ] **Phase 1 — Foundations**: cTrader Open API adapter + `BrokerAdapter` ABC; data layer
  with incremental cache; core data contracts; instrument correlation matrix measured.
  - **Gate G-1:** live + historical data pulled reliably; universe correlation measured.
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

## 5. Blocked on: capital

The OD-1…OD-8 table is now **resolved** — see §3 and `DECISIONS.md` D-002…D-012. Exactly one
new blocker replaced it.

**Q19 — how do we resolve the 500 NZD / minimum-lot conflict?** Full arithmetic in
`DECISIONS.md` D-002. Summary: at Pepperstone's 0.01-lot minimum, the smallest legal position
risks **1.5%–4.6%** per trade (H4–D1) against an intended **0.5%** — a 3×–9× oversize — because
the required stop distance (1.5 × ATR) is far wider than a 0.5% risk budget can fund.
Minimum capital for the model to work: **~NZD 1,700 (H4)** or **~NZD 3,400 (incl. D1)**.

| Path | What it means | Cost |
|---|---|---|
| **A. Increase capital** to ~NZD 1,700–3,400 | The 0.5% rule becomes expressible at 0.01 lots | Needs the money |
| **B. Paper-only at 500 NZD** until capital grows | Full pipeline validated for free; no live money | Delays Phase 7 |
| **C. Nano-lot broker** (0.001 lots) accepting NZ | Risk model works at 500 NZD | Loses Pepperstone regulation/execution; new broker search |

**Recommendation: A + B.** Run Phases 1–6 at 500 NZD in paper mode (capital is irrelevant to
paper validation and it costs nothing), and set the live-capital target at ~NZD 3,400 so
Phase 7 is actually viable. Revisit C only if funding is off the table long-term.

**Q20 — leverage semantics.** "No leverage" is not literally achievable: a 0.01-lot EURUSD
position is ~USD 1,080 notional, i.e. **~3.7:1** against a USD 292 account. Confirm the intent
is "keep leverage conservative, well inside 30:1".

Neither blocks Phases 1–6.

---

## 6. Environment facts

- **Host:** Windows 11, git-bash/MSYS shell. Paths use `/d/github/...` in bash,
  `D:/github/...` for native tools. MSYS path conversion is disabled for native programs.
- **VPS:** Oracle Cloud ARM64, 2 vCPU / 12GB RAM. **At the exact Always-Free ceiling**
  (Oracle halved it from 4/24 on 15 Jun 2026, enforced 18 Aug 2026). Idle instances may be
  reclaimed — see R-14.2.
- **Broker:** Pepperstone (chosen per D-003). Not yet opened.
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

1. **User answers Q19** (capital) — the only Phase 0 blocker. Q20 too if quick.
2. **Amend `SPECIFICATIONS.md`** to fold in D-002…D-012: R-10.8 halts → 10%/15%; broker
   section → Pepperstone + cTrader; leverage ceiling; universe; scope constraints.
3. **Close Phase 0** (G-0) once Q19 is resolved.
4. **Begin Phase 1**: scaffold, verify the Python interpreter, `BrokerAdapter` ABC +
   cTrader adapter, data layer.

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

---

## 11. Review checklist (for the user)

- [ ] **Q19 (capital)** — the one real blocker. Path A+B recommended.
- [ ] **D-002 honesty check** — is 500 NZD a deliberate "test with real money" stake, or the
      whole intended bankroll? That distinction changes whether Phase 7 happens at all.
- [ ] **D-010** — halts tightened to 10%/15% on a stated 15% tolerance. Confirm.
- [ ] **D-003** — accepting no NZ ombudsman recourse in exchange for the cTrader API. Confirm.
- [ ] **Spec §5.8 compliance** — research, not advice. The tax ruling (D-012.1) is still
      outstanding and needed before live.
- [ ] **Anything that reads as over-specified** for a solo project — call it out and I'll cut it.
