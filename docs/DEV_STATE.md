# DEV_STATE — Forex Trading Bot

**Purpose:** the resumable state of this project. Load this file first at the start of any
development session — human or agent — before touching code. It records where we are, what
is decided, what is blocked, and what happens next.

**Last updated:** 2026-10-04
**Current phase:** Phase 0 (Spec lock) — **blocked awaiting user review**
**Repo:** `D:\github\Forex-Trading-Bot` · branch `main` · **no commits yet**

---

## 1. Read this first

| Document | Role |
|---|---|
| `docs/SPECIFICATIONS.md` | **What to build and why.** Requirements (R-x.y), gates (G-x), open decisions (OD-x). |
| `docs/DECISIONS.md` | Locked decisions with rationale. Append-only. |
| `docs/research/01`…`06` | Evidence library (~22,300 words, ~240 citations). Answers "why is this a requirement?" |
| `docs/DEV_STATE.md` | This file. Where we are right now. |

**Rule:** if the spec and the research disagree, the research wins and the spec is a bug.
If the spec and `DECISIONS.md` disagree, `DECISIONS.md` wins and the spec is stale.

---

## 2. Snapshot

**What exists today:**

- An empty git repo (`main`, zero commits).
- Repo scaffolding: `.gitignore`, `docs/`.
- Six completed research documents (verified present, spot-checked).
- A draft specifications document (v0.1, awaiting review).
- This state file.

**What does not exist:** any code, any config, any tests, any broker connection.

**Why we are here and not further:** the deliberate sequence is research → spec → review →
build. The user asked for the spec and the state file *before* development so the build
starts from a reviewed foundation rather than from an agent's assumptions.

---

## 3. Locked decisions

| # | Decision | Date |
|---|---|---|
| **D-001** | `Forex-Trading-Bot` is a **fresh build**, not a migration. `Trading_Bot` is reference material only. Six carried-forward lessons recorded in `DECISIONS.md`. | 2026-10-04 |

No other decisions are locked. Everything in §5 is genuinely open.

---

## 4. Phase tracker

Gates are defined in `SPECIFICATIONS.md` §6/§7. **Do not start a phase before the previous
gate passes.**

- [ ] **Phase 0 — Spec lock**
  - [x] Research complete (6 docs verified, spot-checks passed)
  - [x] Draft spec written (v0.1)
  - [x] Spec reviewed by user
  - [ ] OD-1…OD-8 resolved and recorded as D-002+
  - **Gate G-0:** every open decision closed; `DECISIONS.md` updated.
- [ ] **Phase 1 — Foundations**: `BrokerAdapter` ABC + first adapter; data layer with
  incremental cache; core data contracts; instrument correlation matrix measured.
  - **Gate G-1:** live + historical data pulled reliably; universe correlation measured.
- [ ] **Phase 2 — Strategy + signals**: `Strategy` ABC, registry, 2 reference strategies,
  signal logging only (no execution).
  - **Gate G-2:** zero signals emitted without SL/TP.
- [ ] **Phase 3 — Cost model + backtester**: same `Strategy` classes; spread/commission/
  swap modelled.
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
    seeing results.

---

## 5. Blocked on: open decisions

All of these block **Phase 0 sign-off**. Full detail and reasoning in
`SPECIFICATIONS.md` §8.

| # | Question | Recommendation (spec §8) | Status |
|---|---|---|---|
| **OD-1** | Which broker first? IB vs FMA-licensed NZ vs Pepperstone | IB first, **unless** OD-3 disqualifies it via the 20k-unit minimum order → then Pepperstone, then NZ broker | ⏳ open |
| **OD-2** | Validation posture: strict gates vs pragmatic | Strict, time-boxed 3 months | ⏳ open |
| **OD-3** | Initial capital / account size | Needs a figure; < ~USD 10k likely rules out IB | ⏳ open |
| **OD-4** | Instrument universe + timeframe | 6–8 majors/crosses, H4 + D1, pruned by measured correlation | ⏳ open |
| **OD-5** | NZ tax classification confirmation | Accountant's written view during Phase 6 | ⏳ open |
| **OD-6** | Stay on Oracle Always Free or pay? | Stay free for Phases 1–5; revisit before Phase 6 | ⏳ open |
| **OD-7** | Dashboard in v1? | Defer; design state store to bolt on | ⏳ open |
| **OD-8** | Containerised vs bare-metal? | Bare-metal systemd for v1 | ⏳ open |

**OD-1 and OD-3 are coupled** and are the real gate: OD-3's answer determines OD-1's
answer. Resolve OD-3 first.

---

## 6. Environment facts

- **Host:** Windows 11, git-bash/MSYS shell. Paths use `/d/github/...` in bash,
  `D:/github/...` for native tools. MSYS path conversion is disabled for native programs.
- **VPS:** Oracle Cloud ARM64, 2 vCPU / 12GB RAM. **At the exact Always-Free ceiling**
  (Oracle halved it from 4/24 on 15 Jun 2026, enforced 18 Aug 2026). Idle instances may be
  reclaimed — see R-14.2.
- **Brokers held:** Interactive Brokers (paper applied), MetaTrader 5 demo (MetaQuotes-Demo).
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

---

## 8. Planned repo layout

Not yet created. Locked in Principle only; exact modules follow the spec's §4 architecture.

```
Forex-Trading-Bot/
├── docs/                 # SPECIFICATIONS, DECISIONS, DEV_STATE, research/
├── broker/               # base_adapter.py (ABC) + per-broker adapters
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

Immediate, in order:

1. **User reviews `SPECIFICATIONS.md`.** Flag anything wrong, over-specified, or missing.
2. **Resolve OD-3 (capital) → then OD-1 (broker).** These two unlock everything.
3. **Resolve OD-2 (validation posture)** — determines how Phase 4's gates are tuned.
4. **Record resolutions as D-002+ in `DECISIONS.md`.** Then update §4/§5 of this file and
   flip Phase 0 to complete.
5. **Initialise the repo:** first commit of the scaffold (`docs/`, `.gitignore`), then
   Phase 1 scaffolding begins.

---

## 10. Session log

| Date | Actor | Change |
|---|---|---|
| 2026-10-04 | User | Directed: fresh repo, research specs + requirements for a profit-making forex bot, produce spec + dev-state files. |
| 2026-10-04 | User | Confirmed `Forex-Trading-Bot` is a **fresh, cleaner start** (D-001). |
| 2026-10-04 | Agent | Dispatched 6 parallel research passes → `docs/research/01`…`06`. |
| 2026-10-04 | Agent | Verified all 6 files exist (22,300 words, ~240 citations); spot-checked 4 high-stakes claims against primary sources — all corroborated. |
| 2026-10-04 | Agent | Wrote `docs/SPECIFICATIONS.md` v0.1 (draft) and this file. Phase 0 blocked pending review. |

---

## 11. Review checklist (for the user)

When reviewing the draft spec, these are the places I'd push back on myself:

- [ ] **§3 expectations** — is the honest "Sharpe 0.3–0.5, 5–8%" acceptable, or does it
      change the project's premise? Everything downstream is calibrated to this.
- [ ] **OD-1** — the IB recommendation has a real flaw (minimum order size). Sanity-check
      against OD-3 before accepting.
- [ ] **§8 OD-2** — the strict gates may reject everything. Confirm that is acceptable.
- [ ] **R-10.4/R-10.6** — heat tightened 5% → 3%/2%, correlation guard promoted to v1.
      These are *changed from the prior project's defaults*; confirm the change.
- [ ] **§5.5 compliance** — R-15.* is research, not advice. OD-5 needs a real accountant.
- [ ] **Anything in the spec that reads as over-specified** for a solo project — call it out
      and I'll cut it.
