# DEV_STATE — Forex Trading Bot

> **STALE — do not trust the phase structure below.** This file was last updated at
> **D-049**; the project is now at **D-065**. The phase/gate framing here predates the
> strategy search entirely. **`docs/DECISIONS.md` is the authoritative record**, and
> `handoff.md` at the repo root is the short version. This file is kept only because its
> earlier sections document Phases 0–5 accurately.

**Purpose:** the resumable state of this project. Load this file first at the start of any
development session — human or agent — before touching code. It records where we are, what
is decided, what is blocked, and what happens next.

**Last updated:** 2026-10-18
**Current phase:** **Phase 6 — Paper trading** *(HARD BLOCKED)*. Phases 0–5 closed
(**G-0 through G-5 all passed**); the order path is fixed and verified live (D-042).

**The blocker is WALL-CLOCK TIME, not capability.** G-6 requires **≥ 100 executed paper
trades AND ≥ 3 months**, which cannot be compressed. A VPS deployment would also need
access to the Oracle Cloud host.

**V23 was never the blocker.** It was assumed for months and never tested; a real 0.01-lot
demo order was **accepted** (D-041), so the token can trade. The first live order instead
exposed **three scaling bugs and a broken state machine**, all fixed and verified against
the broker (D-042): `submit_order` treated ORDER_ACCEPTED as a fill and *raised* from a path
that believed it had succeeded; response prices are `double`, not scaled integers (positions
read back as `1e-05`); request prices are decimal, not `×10^digits` (a stop was sent at
109,000); and `ORDER_ERROR_EVENT` was never read, so rejections looked like timeouts.

**No strategy has earned the right to trade.** Phase 4's harness rejects every configuration
tried, including the first net-positive one (D-043) — the carry filter turns swap from a
272.65 cost into a 129.43 credit and moves net to +118.90, but with DSR 0.5041 the result is
still indistinguishable from chance. Phase 3's headline finding stands: **gross +1,181.40 NZD
but net NEGATIVE under every preset**, because costs were 115–132% of gross and swap was
40–46% of those costs.

**OD-5 stays open: both account presets are reported, no headline figure.**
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
| **D-003** | ~~Broker: Pepperstone~~ — **VOID, superseded by D-017.** Pepperstone does not accept NZ retail clients. | 2026-10-04 |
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
| **D-016** | **Universe pruned to 6 pairs** (EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD, EURJPY) — NZDUSD and GBPJPY dropped by measured correlation. **User-confirmed.** | 2026-10-04 |
| **D-017** | ✅ **Broker: BlackBull Markets** (FMA FSP403326, ACTIVE) — NZ-based, $0 min deposit. **Supersedes D-003** (Pepperstone refuses NZ). | 2026-10-04 |
| **D-018** | **Verification discipline:** broker availability/licence claims need the regulator's register or the broker's own restricted-country page — never an aggregator or SEO snippet. | 2026-10-04 |
| **D-019** | ✅ **Interface: FIX 4.4** (V8 answered) — `demo.cfixapi.com:5211` QUOTE / `:5212` TRADE, library `simplefix` (quickfix fails to build). Supersedes the cTrader Open API plan. | 2026-10-04 |
| **D-020** | ✅ **FIX session layer built; first live probe run.** Protocol/TLS/`CSERVER`/username derivation all verified against the live engine. Blocked on `RET_ACCOUNT_DISABLED` (64) — most likely the password is the *account* password, not the separate *FIX API* password (**V15**). | 2026-10-04 |
| **D-021** | ✅ **Spotware's own sample confirms our wire format** (logon body, `CSERVER`, ports, heartbeat semantics, TLS). Revealed symbol ids are broker-specific (**V17**). Probe still `RET_ACCOUNT_DISABLED`; **`.env` verified unchanged on disk**, so the corrected credential has not landed. Fixed a `setdefault` bug that let a stale ambient var beat `.env`. | 2026-10-04 |
| **D-022** | ✅ **Error narrowed to a credential verdict** (`RET_INVALID_DATA`). cTrader docs confirm **price and trade have SEPARATE credential sets** (**V18**) — config now supports per-session password/username/SenderCompID overrides. | 2026-10-04 |
| **D-023** | ✅ **Differential: the password is likely CORRECT and the ACCOUNT is disabled.** Two different secrets produced two different errors, so auth succeeds and the account-state layer rejects. Reframes the blocker as broker-side (**V16**). | 2026-10-04 |
| **D-024** | ✅ **Session order is prescribed: TRADE (5212) first, held active, then QUOTE (5211).** We were doing the reverse, one at a time — now fixed. **Ruled out as the cause**: TRADE-first returns the same `RET_ACCOUNT_DISABLED`, corroborating D-023. Requirement still binding on the adapter. | 2026-10-04 |
| **D-025** | ✅ **DEFINITIVE: Spotware's own `ctrader-fix` library fails identically** (`RET_ACCOUNT_DISABLED`, both sessions, both casings). The client is **exonerated**; the account is the fault. Kept as a diagnostic oracle (`scripts/fix_reference_probe.py`), not adopted — Twisted-based, stale, undeclared `pyOpenSSL`. | 2026-10-04 |
| **D-026** | ✅ **BROKER CONFIRMED: FIX API is a retail exclusion at BlackBull** ("not available to retail clients, including demo accounts"); account is active. **Policy, not a toggle.** Pivot: **(A) cTrader Open API** — a *user-authorized OAuth* model, documented as available to anyone with a cTID — verify first; **(B) change broker (IG)** has a documented retail REST API. | 2026-10-04 |
| **D-027** | ✅ **Transport: hand-rolled JSON over TLS (port 5036), NOT Spotware's OpenApiPy SDK.** The SDK hard-pins five deps and broke `service_identity`; our H4/D1 volume gains nothing from protobuf. `broker/openapi_protocol.py` built, **framing-agnostic** because JSON-over-TCP framing is undocumented. SDK retained as a message-definition oracle. | 2026-10-04 |
| **D-028** | ✅ **V20/V21 ANSWERED — cTrader Open API WORKS on the BlackBull demo.** Account list returned; TLS 1.3. **Pivot approved.** Framing settled empirically as **`raw`** (concatenated JSON, no delimiter) — *neither* documented candidate was right. `permissionScope: 1` is view-only → **V23** needed before orders. | 2026-10-04 |
| **D-029** | ✅ **V7 ANSWERED: minimum lot is 0.01** — the D-013 capital plan stands unchanged. **Scope is demo-only (no live money):** tax ruling and the clone/FSP check are **deferred**, not dropped. Open question: Phase 6 as broker-demo trading vs simulated fills. | 2026-10-04 |
| **D-030** | ✅ **Phase 6 = trade the broker's demo account** (option B). Redirect URI `http://127.0.0.1:8080/callback` registered and matches `.env`. Trading-scope token now required (V23). Demo P&L **does not** demonstrate profitability — idealised fills. | 2026-10-04 |
| **D-031** | ✅ **Open API client layer built; G-1's live-data requirement MET.** 199 real H4 candles from the broker. **V7 machine-confirmed** via `minVolume/lotSize` = 0.01; **V17** ids resolved; **V25** balance NZD 1,996.06 @ 1:20. Found and fixed a **serious framing bug** (char-vs-byte offsets left 3 stray bytes and killed every later request). Opened **V27** (H4 bar alignment differs from our Yahoo resampling). | 2026-10-04 |
| **D-032** | ✅ **`OpenApiAdapter` built — G-1 CLOSED.** Full `BrokerAdapter` contract verified live: account, 6/6 symbols with min_lot 0.01, H4+D1 candles, clean reconciliation. Fixed a **15s-per-request latency bug** (socket timeout consumed the whole budget after data had arrived). **V23 (trading scope) is the gate** before the order path can be proven live. | 2026-10-04 |
| **D-033** | ✅ **Phase 2 complete — G-2 PASSED.** `Strategy` ABC + module-path registry (R-8.3) + 3 reference strategies (trend, mean reversion, ML stub) + JSON-lines signal log + a no-execution runner. **6,229 signals over 6 symbols × 999 live bars, 0 missing SL/TP.** G-2 is enforced *structurally* — the `Signal` contract refuses to build a directional signal without stops, so the prior project's silent never-trades bug is unreachable. Found 2 bugs (log `read_back` on a closed handle; ML stub emitting nothing). **395 tests passing.** | 2026-10-04 |
| **D-034** | ✅ **Canonical bar grid = 17:00 America/New_York.** Resolves **V27**. Our H4 resampling matched the broker on **0 of 999** bars; now **788/999**. The broker anchors to the 5pm NY rollover, so the UTC offset moves twice a year on US DST dates — a fixed offset could never work. `core/bar_grid.py` declares it once; `resample_ohlcv` buckets onto it. **Rule: resample only from finer granularity, onto an explicitly anchored grid.** | 2026-10-04 |
| **D-035** | ✅ **FIXED: silent 100× price error on every JPY pair.** `trendbars_to_candles` divided by `10 ** digits`; cTrader scales trendbar prices by a **fixed 100000**. Right for all 5-digit pairs by coincidence, wrong by 100× for JPY. Caught by D-034's parity check (USDJPY diff showed `15762.77`). **15762.771 → 0.00300** after the fix. An existing test had *encoded* the bug. **Lesson: a self-consistent system cannot detect its own scale errors.** | 2026-10-04 |
| **D-036** | ✅ **Cost model built — V10 answered by measurement.** No swap table needed: the symbol record carries commission rate/type, `swapLong`/`swapShort`, `swapCalculationType` (PIPS), `swapRollover3Days` (**3 = Wednesday**) and `swapTime`. Also carries `scheduleTimeZone = America/New_York` with `startSecond = 61200` (17:00) — **independent confirmation of D-034**. Found the demo's commission config matches **no published account** (EURUSD $2.50/lot, other five $0) → **no default account preset**; OD-5 needs a decision. Caught a base-vs-quote currency bug in my own new code. 489 tests. | 2026-10-04 |
| **D-038** | ✅ **Phase 3 complete — G-3 PASSED.** Bar-replay engine + hand-computed reconciliation (`|net - (gross - costs)|` = **0.00e+00** across 4,742 trades). Spreads **measured** from the live spot feed — spot prices use the same fixed ×100000 scale (D-035 again). FX conversion **derived** from broker quotes, not invented. Found a **swap sign bug** via the hand computation. **Headline: gross +1,181.40 NZD but net NEGATIVE under all three presets** — costs 115–132% of gross, swap 40–46% of costs. 531 tests. | 2026-10-04 |
| **D-039** | ✅ **Phase 4 complete — G-4 PASSED.** Deflated Sharpe, trial ledger, purged walk-forward + CPCV, PBO via CSCV, Monte Carlo, 3 controls. The noise control is **rejected** (DSR 0.234, PBO 0.262) — and **so is every real configuration**: ma_crossover DSR 0.071 / PBO 0.726, bollinger DSR 0.055 / PBO 0.238 / OOS −0.077. Selection made ma_crossover *worse* than random in 73% of splits. Found a **false-pass in the gate itself** (control rejected for having no trades) and a **1801% drawdown artefact**. | 2026-10-04 |
| **D-040** | ✅ **Phase 5 complete — G-5 PASSED.** Sizing from a risk budget (`risk/sizing.py`), correlation-adjusted heat with visible gaps (`risk/manager.py`), graduated kill-switch with hysteresis and a cooldown (`risk/killswitch.py`), ruin tables (`risk/ruin.py`). **Every `VetoCode` has a test and the enum is checked against the tested set** — a veto without a guarantee fails the suite. Ruin reproduces the hand-computed compounding result. No strategy has earned the right to be sized by it. | 2026-10-04 |
| **D-041** | ⛔ **Phase 6 attempted — HARD BLOCKED on wall-clock time.** G-6 needs **≥ 100 paper trades AND ≥ 3 months**. **V23 was never the blocker**: a real 0.01-lot demo order was **accepted** (`executionType=2`, orderId returned, position opened) — assumed broken for months and never tested. The first live order exposed **two adapter bugs**: `submit_order` treats ORDER_ACCEPTED as a fill then *raises* instead of returning a failure, and position prices parse as `1e-05`. Probe positions were closed and verified by re-reading. | 2026-10-04 |
| **D-042** | ✅ **Order execution fixed and verified live.** `submit_order` is a real state machine; `OrderResult` gained `OrderStatus` (the contract could not express accepted-but-not-filled, which is why it raised from a succeeding path). Going live exposed **three scaling bugs**: response prices are `double` (→ `1e-05`), request prices are decimal (a stop was sent at 109000 → `TRADING_BAD_STOPS`), and `ORDER_ERROR_EVENT` (2132) was never read so rejections looked like timeouts. `price_to_int`/`int_to_price` deleted. Live: fill_price 1.12319, broker agrees, 0 positions left open. 660 tests. | 2026-10-04 |
| **D-043** | 🔬 **Strategy search — first net-positive configuration, still rejected.** Hypothesis-driven, not a sweep (a sweep raises the DSR bar for every other trial). The **carry filter** flips the sign: swap goes from a 272.65 cost to a **129.43 credit**, net −101.40 → **+118.90**. Honest negatives: the minimum-opportunity filter is a **no-op at 8× cost**, and the time stop **hurt**. Found a **methodology bug** — duplicate columns in CSCV corrupted the DSR (0.0284 → 0.5041 once excluded). Verdict still FAIL: DSR 0.5041 (coin flip), PBO 0.556. | 2026-10-04 |
| **D-037** | ✅ **OD-5 decided (report both presets, no default); B done; cache provenance fixed.** Broker history now feeds the cache: **H4 8,492–8,508 bars/pair back to 2021-04-16, D1 ~6,050 back to 2005-01-01, off-grid 0** — so grid parity is **structural**, no resampling in the loop. Found the cache was **mixing two bar grids** (1,265 stale Yahoo D1 bars merged with the broker's) → added a `source` column with quarantine migration. Found **two kinds of gap**: market holidays (checker limitation, V31) and a genuine symbol-independent **13-day H4 archive hole** in Apr 2023 (V30). 502 tests. | 2026-10-04 |
| **D-044** | ✅ **Accumulating session spread profile built and scheduled.** `costs/spread_profile.py` stores samples bucketed by hour-of-day UTC and **reports its own coverage gaps**. Two cron jobs fill it. Fixed the flush firing only on message arrival (325 samples sat unwritten in a 600s run), and found the spot feed **stalls after ~1 minute** — so every run yields ~1 min of data. **Rollover bucket still empty.** | 2026-10-04 |
| **D-045** | ❌ **SUPERSEDED by D-046 — conclusion incorrect.** Claimed "the rollover is not the expensive hour" from hours 07:00–20:00. It sampled hour **20**; the rollover is hour **21**. Kept unaltered for the reasoning. | 2026-10-18 |
| **D-046** | ⚠️ **CORRECTION — D-045's conclusion was WRONG.** Hour 21 UTC is **8–11× wider** across all six pairs (EURUSD 1.10 → 11.90). **R-4.4 confirmed on our own data.** Onset visible after the store merge: EURJPY 1.60 → 4.25 → 14.80 across hrs 19/20/21, so the widening **begins before** 21:00. **Consequence: the flat spread is a floor — Phase 3's cost figures are optimistic for any trade held at the rollover.** | 2026-10-20 |
| **D-047** | ⚠️ **R-4.4's filter implemented, and it HURTS.** `core/trading_windows.py` — the windows defined ONCE, used by both the risk manager and the engine. Net **+117.16 → +14.15** with the filter on. Two reasons: it **cancels** where R-4.4 says **defer**, and it never touched the cost it was meant to address — the model was flat, so the 9× was never charged. D-046's "do 3b first" withdrawn. | 2026-10-20 |
| **D-048** | ✅ **Deferral works; the flat model hid 53% of the edge.** Spread now charged **at each fill's moment** (`costs/measured_spread.py`). True spread cost **185.56 not 123.81 — 50% higher**, net **117.16 → 55.41**. Attribution exact: **all 61.75 of the discrepancy is the 132 of 742 round trips (18%) filling at 21:00/22:00 UTC**. Deferral recovers **+43.03** (net **98.44**), and 87% of that comes through the spread — the mechanism it claims. The 240-minute variant posts 127.10 and is **refused**: 95% of its gain is gross, not cost. Holding through the rollover costs nothing in spread; the rule correctly targets the ORDER. | 2026-10-20 |
| **D-049** | ⛔ **The wide window is fitted (confirmed) and the strategy fails on drawdown.** 6-fold test: 240min's lead is **79% carried by one fold** → fitted, as D-048 predicted. **defer 10min improves in 4/6 folds** — consistent. But **fold 1 loses 338–358 NZD under every policy** = ~**20%** of 1,700, against the **10%/15%** halts — the kill switch would have fired. Negative in **2 of 6 folds** whichever rule applies. **No window policy rescues Sharpe 0.011.** **The lever is strategy selection, not the rollover.** | 2026-10-20 |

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
- [ ] **Phase 1 — Foundations** *(in progress — protocol + OAuth layers done; adapter pending)*
  - [x] Repo scaffold, `pyproject.toml`, `.venv` on **Python 3.11.15**
  - [x] Core data contracts (`core/contracts.py`: Candle, Tick, Signal, OrderIntent,
        OrderResult, Position, AccountState, SymbolInfo, BrokerHealth)
  - [x] `BrokerAdapter` ABC (`broker/base_adapter.py`) with reconciliation helper
  - [x] Data layer: incremental SQLite cache, integrity checks, feed abstraction
        (Yahoo + synthetic), H4 resampling
  - [x] Universe correlation matrix measured → D-016; **pruned to 6 pairs** (user-confirmed)
  - [x] Broker chosen: **BlackBull Markets** (D-017); **FIX ruled out for retail** (D-026)
  - [x] **Open API protocol layer** (`broker/openapi_protocol.py`); framing settled
        empirically as `raw` (D-028)
  - [x] **Open API OAuth layer** (`broker/openapi_auth.py`) — GET token endpoint
  - [x] **Live Open API access CONFIRMED** on the demo (D-028): app auth + account list, TLS 1.3
  - [x] **Open API session/client layer** (`broker/openapi_client.py`): session, account auth,
        symbol list, trendbars (delta-decoded), spot subscription — **verified live**
  - [x] **Historical data pulled from the REAL broker** — 199 H4 candles (D-031)
  - [x] **`OpenApiAdapter`** implementing `BrokerAdapter` — **verified live** (D-032)
  - [x] **Adapter contract smoke test** (`scripts/adapter_smoke.py`), broker-agnostic
  - **Gate G-1:** live + historical data pulled reliably; universe correlation measured.
    *Historical ✅, correlation ✅, live broker pull through the adapter ✅ — **G-1 CLOSED**.*
  - **Test suite: 305 passing.**
  - *Not yet exercised live:* order placement (needs the `trading` scope — **V23**).
  - *Superseded FIX work, retained but unused for live:* `broker/fix_protocol.py`,
    `broker/fix_session.py`, `scripts/fix_probe.py`, `scripts/fix_reference_probe.py`,
    `scripts/dump_logon.py`.
- [x] **Phase 2 — Strategy + signals**: `Strategy` ABC, registry, 3 reference strategies
  (trend, mean reversion, ML stub), signal logging only (no execution).
  - **Gate G-2 ✅ PASSED** — 6 symbols × 999 live bars, **6,229 signals, 0 without SL/TP.**
  - The gate is enforced *structurally*: the `Signal` contract refuses to construct a
    directional signal lacking SL/TP, so a strategy cannot emit one at all.
  - **Test suite: 395 passing.** Recorded **D-033**.
- [x] **Phase 3 — Cost model + backtester**: spread/commission/swap modelled from the
  broker's own symbol records; bars replayed from the broker's own H4 history.
  - **Gate G-3 ✅ PASSED** — a hand-computed trade reconciles line by line, and across
    **4,742 real trades** `|net - (gross - spread - commission - swap)|` is **0.00e+00**.
  - Triple-swap Wednesday exercised on real held-over trades.
  - **Finding: gross +1,181.40 NZD, net NEGATIVE on every preset** (costs 115–132% of
    gross; swap 40–46% of all costs). **531 tests.** Recorded **D-038**.
- [x] **Phase 4 — Validation harness**: deflated Sharpe, trial ledger, purged walk-forward
  and CPCV, PBO via CSCV, Monte Carlo, and three controls.
  - **Gate G-4 ✅ PASSED** — the noise control is rejected on deflation (DSR 0.234) and
    PBO (0.262). Controls run FIRST: a filter that cannot reject is not a filter.
  - **Finding: every real configuration fails too** — ma_crossover DSR 0.071 / PBO 0.726,
    bollinger DSR 0.055 / PBO 0.238 / OOS -0.077. Picking the best configuration made
    ma_crossover *worse* than random in 73% of splits. Recorded **D-039**.
- [x] **Phase 5 — Risk manager**: sizing from a risk budget, correlation-adjusted heat,
  graduated kill-switch with hysteresis, ruin tables.
  - **Gate G-5 ✅ PASSED** — every `VetoCode` has a test and the enum is checked against
    the tested set, so a veto without a guarantee fails the suite. Ruin reproduces the
    hand-computed compounding result (`ceil(ln(0.85)/ln(0.98)) = 9` consecutive losses).
  - **Finding: no strategy has earned the right to be sized by it** — Phase 4 rejected
    every configuration. Recorded **D-040**.
- [ ] **Phase 6 — Paper trading** on the VPS. *(HARD BLOCKED — wall-clock time.)*
  - **Gate G-6:** ≥ 100 executed paper trades AND ≥ 3 months; health verdict correct across
    a weekend. The 3-month term cannot be compressed.
  - **V23 ✅ CLOSED as a non-issue (D-041)** — the token can trade; a demo order was
    accepted. It was assumed broken for months and never tested.
  - **Adapter bugs ✅ FIXED (D-042)** — `submit_order` is now a real state machine
    (`OrderStatus` with accepted/partial/timeout), and **three scaling bugs** were found
    by going live: response prices are `double` not scaled ints, request prices are
    decimal not `x10^digits`, and `ORDER_ERROR_EVENT` (2132) was never read. Verified
    live: fill_price 1.12319, broker state agrees, book left clean.
  - **New:** VPS deployment needs access to the Oracle Cloud host.
- [ ] **Phase 7 — Live, minimal size**, phased 10% → 25% → 50% → 100%.
  - **Gate G-7:** ramp completed with predetermined checks; **no re-optimisation** after
    seeing results. **Cannot start at 500 NZD — blocked by D-002.**

---

## 5. Blocked on: nothing

**No blockers.** The broker-access saga is resolved: FIX is a retail exclusion (D-026), the
cTrader Open API works (D-028), and live access is **confirmed**.

**Outstanding but non-blocking:** the NZ tax ruling (D-012.1) is needed before live money, and
`trading`-scope access (V23) is needed before order placement. Neither blocks the adapter or
Phase 2.

---

## 5b. Phase 1 preconditions

Phase 1a (credential-free) is **complete**, and live Open API access is **confirmed**.

- [x] Python interpreter settled — **3.11.15** via uv-managed CPython, `.venv` at repo root.
- [x] Data layer working against free Yahoo data (10,005 bars cached, 8 pairs × 5y).
- [x] Broker: **BlackBull Markets** (D-017; FMA FSP403326, ACTIVE).
- [x] Interface: **cTrader Open API**, JSON over port 5036 (D-027/D-028).
- [x] Open API credentials in `.env` (playground tokens) — **values never shown or committed**.
- [ ] **`trading`-scope token** (V23) — only needed before order placement, not before the adapter.

### ⚠️ Still to verify — do NOT assume (D-018)

| # | Item | Why it matters |
|---|---|---|
| **V7** | ✅ **ANSWERED (D-029)** — minimum lot is **0.01**. The D-013 capital plan (NZD 1,700 / 3,400) stands unchanged. | — |
| **V9** | Which entity holds the account | FMA FSP403326 vs the Seychelles FSA arm — different protections. The account list said `brokerTitleShort: BlackBull Markets`, which is consistent but not definitive. |
| **V10** | ✅ **ANSWERED (D-036)** — no swap table needed. The symbol record carries `swapLong`/`swapShort`/`swapCalculationType`/`swapRollover3Days`/`swapTime`, plus the commission rate. **`swapRollover3Days=3` = Wednesday** on every pair, so the triple-swap Wednesday is measured, not assumed. | — |
| **V11** | Confirm `blackbull.com` + **FSP403326** | **DEFERRED** until a deposit is contemplated — but do NOT skip it when money is about to move. |
| **V13** | Does the demo grant extend to live? | **Deferred** (demo-only scope). Re-check when a live account is opened. |
| **V17** | ✅ **ANSWERED (D-031)** — ids resolved via Security List Request (EURUSD=1, EURJPY=3, USDJPY=4, …). Names carry no suffix on BlackBull, but ids are non-sequential, so always look up. | — |
| **V19** | ~~Is TRADE-before-QUOTE a hard requirement?~~ | **Moot** — that was a FIX-specific requirement; the Open API has no such ordering. |
| **V22** | If pivoting to IG: does IG Australia open accounts for NZ residents? | **Not needed** (D-028). Kept in reserve. |
| **V23** | **Obtain a `trading`-scope token** ← **now higher priority** | `permissionScope: 1` = view-only. Required to trade the demo (D-029). Playground → select `trading`. |
| **V24** | Is the demo enabled for **trading**, not just viewing? | Confirm once the scope is upgraded. |
| **V25** | ✅ **ANSWERED (D-031)** — balance 199606 with `moneyDigits=2` → **NZD 1,996.06**; leverage **1:20**. Close enough to the D-013 basis to exercise realistic sizing. | — |
| **V26** | **Does the demo model slippage or requotes?** | Demo fills are typically idealised, so results **overstate live performance**. Any demo P&L needs that discount stated. |
| **V27** | ✅ **ANSWERED (D-034)** — the grid is anchored at **17:00 America/New_York** (the 5pm FX rollover); the UTC hours move twice a year on **US DST dates**. Measured agreement: **0/999 → 788/999**. `core/bar_grid.py` is now the single anchor. | — |
| **V28** | **Is the ORDER-price scale (``10 ** digits``) actually right?** | The same class of assumption just proved **wrong** for trendbars (D-035: fixed 100000, not ``10 ** digits``). Order prices cannot be checked until a `trading` token exists (V23). **Verify against a real fill**, do not assume the docs — the failure mode is silent and looks plausible. |
| **V29** | ✅ **ANSWERED, and extended (D-038 → D-046)** — spreads are now a **14/24-hour profile**, not a spot reading. Calm hours 1.1–1.6 pips; **hour 21 UTC is ~9× wider**, confirming R-4.4. The flat spread in `CostModel` is therefore **a floor, not an estimate** (D-046). ECN Prime's raw spreads remain assumed. | — |
| **V30** | **Enumerate the broker's H4 archive gaps.** | An identical 13-day hole on **all six pairs** (2023-04-04 → 2023-04-18, 79 bars), plus a second on GBPUSD (2023-04-25 → 2023-05-08). Symbol-independent, so it is an archive property, not market closure. **No position may span one and no walk-forward split may cross one.** |
| **V31** | **Market-holiday calendar for the integrity checker.** | D1's "unexpected" gaps cluster on 25–26 Dec, 1 Jan and Thanksgiving — real holidays the checker has no calendar for. Counting them as faults trains the reader to ignore the number. |

**Answered:** V7, V8, V12, V14, V15, V16, V18, V20, V21 — see §3.

**Deferred (demo-only scope, D-029):** the NZ tax ruling (D-012.1), V11, V13, V22, V24.
**Not dropped** — they come back the moment a funded account is contemplated.

**Current state: the pivot is APPROVED and working.** Next is the Open API session/client layer
and adapter. See **D-028**.

---

## 5c. Spread profiling campaign (V29)

The cost model's spreads came from a **150s spot reading at 05:32 UTC** — the Asian session,
the calmest of the day, with a p10/median/p90 band only 0.1 pip wide. That is a **floor on
cost, not an average**, and the hour it most needed to describe was missing.

`costs/spread_profile.py` is a store that **accumulates** samples across repeated short runs,
bucketed by hour-of-day UTC, and reports its own coverage gaps rather than averaging over
them. It now holds **14 of 24 hours**.

### The campaign runs on the NAS

Sampling moved off this machine, which is **no longer a sampler**:

| | |
|---|---|
| **NAS store (live)** | `$HERMES_HOME/home/Forex-Trading-Bot/reports/spread_profile.sqlite` |
| **This machine** | jobs `enabled=False`; store frozen at the 2026-10-16 weekend close |
| **Jobs** | `9bc86cde5f7f` rollover (`55 9 * * *` local = ~20:55 UTC), `b293986e18ab` quiet (`10 */2 * * *`, `no_agent`) |
| **Model** | `cron.model = deepseek/deepseek-v4.1-flash` — a fleet default, so changing the chat model no longer moves the schedule |
| **Portability** | `scripts/spread_tick.py` resolves the repo from `__file__` and finds `Scripts/python.exe` or `bin/python` per platform. The sampler path needs **zero third-party packages**. |
| **Runbook** | `docs/ops/nas-migration.md` |

Only one live sampler: the two machines hold **different** stores, and they never overlapped
in time (verified — 0 shared timestamps), so there was never a double-fire. They were merged
once with `scripts/spread_transfer.py` (idempotent, file-based — no lasting link).

### The finding: R-4.4 is confirmed (D-046)

```
pair     calm median   hour-21 median   worst    ratio
EURUSD       1.10         11.90         14.60    10.8x
GBPUSD       1.20         11.30         15.00     9.4x
USDJPY       1.20          9.20         17.00     7.7x
AUDUSD       1.21         10.05         15.00     8.3x
USDCAD       1.20         13.70         13.70    11.4x
EURJPY       1.60         14.80         20.00     9.3x
```

Hour 21 UTC is **~9× wider** than any calm hour. And it is not a cliff — the widening starts
earlier, visible only after the merge:

```
EURJPY  hr19  1.60  ->  hr20  4.25  ->  hr21  14.80
```

**D-045's opposite conclusion was wrong** and is superseded by D-046. It sampled hour 20 and
generalised to hour 21.

### Still unsampled

- **21:50–22:10 GMT** — the exact window R-4.4 names. We have 21:00–21:59, and the two are
  nearly an hour apart (the D-040 tension between the spec's window and our `swapTime`)
- **Even hours** 0, 2, 4, 6, 8, 12, 14, 16, 18, 22 — the quiet tick fires on odd hours by
  design of its 2-hourly schedule
- **Live account** — demo spreads need not match live

### Consequence for the cost model

`CostModel` applies a **flat** spread. A trade held across 21:00 UTC pays ~9× the modelled
spread, at the same instant swap is charged. **Phase 3's "costs are 115–132% of gross" is
therefore a floor, not an estimate.** Two fixes are recorded in D-046: implement R-4.4's
filter (cheap, already specified, leaves G-3 intact) or model a time-varying spread
(generalises, but breaks the single-spread identity G-3 proves).

---

## 5d. The cost model was wrong by 50%, and the strategy is not tradeable

### What the flat spread was hiding

`CostModel` charged **one spread per symbol**, whenever a trade happened to be filled. The
measured profile (D-046) says 21:00 UTC is **~9× wider**. So every backtest to date charged
calm-hour spreads to trades that opened at the rollover.

Charged per fill instead — a round trip crosses the spread once, split across entry and exit,
each side paying what applied **then**:

| | spread | net |
|---|---|---|
| flat model | 123.81 | **+117.16** |
| measured model | **185.56** | **+55.41** |

**The true spread cost is 50% higher and the net is 53% lower.** Attribution is exact: of the
61.75 NZD discrepancy, **63.14 comes from the 132 of 742 round trips (18%) that fill at
21:00 or 22:00 UTC**; everything else nets to −1.38. D-046 predicted this from a spread table;
this is the same finding in money.

Two deliberate choices in `costs/measured_spread.py`, both to avoid inventing numbers:
**unmeasured hours fall back to flat rather than interpolating** (hour 22 is adjacent to the
rollover and unmeasured — borrowing hour 21's value would be D-045's error again), and
**buckets below `min_samples` are treated as absent** (a median of two is not a measurement).
With **no lookup attached** nothing moves at all, asserted directly rather than assumed.

### The window policy, settled

| policy | net | verdict |
|---|---|---|
| measured, no filter | +55.41 | baseline |
| measured + **cancel** | −8.01 | D-047 — loses the trade |
| measured + **defer** | **+98.44** | ✅ adopted |
| measured defer 240min | +127.10 | ❌ refused — fitted |

R-4.4 says *"MUST NOT send market orders during 21:50–22:10"* — don't send the **order**, not
abandon the trade. **Cancelling** made a crossover wait days for the next signal, which cost
107 of 112 gross. **Deferring** — hold the signal, enter on the first bar outside — recovers
**+43.03**, and **87% of that arrives through the spread**, the mechanism it claims.

The 240-minute variant scores higher and is refused: between it and the 10-minute version,
spread improves by **1.89** while gross improves by **37.88**. A fold test (**D-049**) then
confirmed it — **79% of its lead comes from one fold**. It is a timing parameter fitted to the
sample. It is one config line from looking attractive.

### The verdict on the strategy

```
fold     bars     no filter   defer 10min  defer 240min
0        1333         84.94         90.01         76.67
1        1333       -358.16       -338.70       -313.39
2        1333         41.73         44.73         75.53
3        1333        -69.83        -81.94        -71.01
4        1333        229.14        241.55        220.12
5        1333         83.54         96.81        103.76
```

**Fold 1 loses 338–358 NZD under every policy** — ~**20%** of the 1,700 paper account in one
~11-month stretch, against halts at 10% soft / 15% hard. **The kill switch would have fired.**
The strategy is negative in **2 of 6 folds** whichever window rule is applied.

*Caveat:* folds are scored independently, each re-warming up inside its own slice, so these do
**not** compose into one equity curve. Fold 1 is "that regime, traded alone at this size, lost
358", not "the account lost 358 en route". The drawdown conclusion survives; the arithmetic
must not be shown as a continuous curve.

**Best corrected figure: 98.44 NZD on 1,700 over 5.5 years ≈ 1%/yr at Sharpe 0.011.**

The rollover work was still worth doing — the cost model was 53% wrong and now is not, and
R-4.4 lives in one shared place. But **no window policy rescues a Sharpe of 0.011.** The next
piece of work is a strategy search scored on **fold robustness and drawdown**, not whole-sample
net — whole-sample net is the number that was 53% fiction one commit ago.

---

## 6. Environment facts

- **Host:** Windows 11, git-bash/MSYS shell. Paths use `/d/github/...` in bash,
  `D:/github/...` for native tools. MSYS path conversion is disabled for native programs.
- **VPS:** Oracle Cloud ARM64, 2 vCPU / 12GB RAM. **At the exact Always-Free ceiling**
  (Oracle halved it from 4/24 on 15 Jun 2026, enforced 18 Aug 2026). Idle instances may be
  reclaimed — see R-14.2.
- **Broker:** **BlackBull Markets** (D-017; FMA FSP403326, ACTIVE). Demo active; **Open API
  access confirmed** (D-028). Not yet funded.
- **Capital:** paper **NZD 1,700**, live target **NZD 3,400** (D-013). NZD/USD ≈ 0.5842.
- **Other accounts held:** Interactive Brokers (paper applied), MetaTrader 5 demo.
- **Locale:** New Zealand. OANDA unavailable. NZD is the reporting currency.
- **Scope: DEMO ONLY — no live money at this point** (D-029). The tax ruling and the clone/FSP
  check are deferred until a funded account is contemplated. D-013's figures remain the sizing
  basis so the demo mirrors the eventual live size.
- **Python:** **settled — 3.11.15** via uv-managed CPython, `.venv` at repo root. (`python3` is
  not on PATH and `python` resolves to 3.14.x, so always invoke `.venv/Scripts/python.exe`.)
- **Tests:** `.venv/Scripts/python.exe -m pytest` from repo root.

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
├── broker/               # base_adapter.py (ABC) + fix_protocol.py + fix_adapter.py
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

1. ~~Build the Open API session/client layer~~ — **done** (`broker/openapi_client.py`, D-031).
2. ~~Then `OpenApiAdapter` and a live-data pull to close G-1~~ — **done** (D-032).
3. ~~Phase 2~~ — **done**, **G-2 PASSED** (D-033). The signal layer runs over live candles.
4. **Phase 3 — cost model + backtester** is next: spread, commission and swap modelled, then
   a bar-replay backtester. **V10 (swap tables)** and **V27 (H4 bar alignment)** both land
   here — the backtester is worthless if its H4 grid differs from the broker's.
5. **V23 (`trading`-scope token)** — needed to place any order at all (D-029, D-030). Not
   urgent until Phase 6; nothing before the risk manager should be placing orders anyway.
6. **V25 / V26** — demo balance read (done, D-031) and whether demo fills model slippage.
   The demo must mirror the D-013 sizing basis to be worth anything.
7. **Phase 6 shape** — already decided: broker demo (D-030), keeping `PaperBrokerAdapter`
   for offline work.
8. **Deferred until a funded account exists:** the NZ tax ruling (D-012.1), V11 (clone/FSP check),
   V13, V22, V24. **Not dropped** — see D-029.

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
| 2026-10-04 | User | Confirmed the D-016 prune. **Reported that Pepperstone refuses NZ clients** — D-003 was wrong. |
| 2026-10-04 | Agent | Verified Pepperstone's NZ exclusion; recorded **D-017** (broker → **BlackBull Markets**, FMA **FSP403326** ACTIVE, NZ-based, cTrader Open API, $0 min deposit — a *better* fit than Pepperstone: NZ-regulated with FSCL recourse). Recorded **D-018** (verification discipline: broker claims need the regulator's register, not an aggregator). Opened verification items **V7–V11**, deliberately unasserted. |

> **Root cause of D-003's error:** the availability claim was sourced from a broker-review
> aggregator instead of the FMA register or Pepperstone's own restricted-country page. The spec's
> own task **V2** existed to catch exactly this; it was listed but not executed before the
> decision was recorded as verified. D-018 makes that a rule.
| 2026-10-04 | User | Supplied **BlackBull FIX API credentials** (demo) — answers **V8**, and not in the direction planned: FIX, not cTrader Open API. |
| 2026-10-04 | Agent | Verified all four FIX endpoints reachable (DNS → 132.145.69.205); confirmed FIX 4.4 from the cTrader spec. **Library test was decisive:** `simplefix` installs (pure Python), `quickfix` **fails to build** here and would need a C++ toolchain on ARM64. Recorded **D-019**. Built `broker/fix_protocol.py` (header, Logon/Logout/Heartbeat/TestRequest, config-from-env, independent checksum) + 34 tests. Added `.env.example` and `config/config.example.yaml` with **no secrets**; generalised `.gitignore` to `config/*.yaml` except the example. Opened **V12–V14**. Suite now **130 passing**. |
| 2026-10-04 | User | Placed the FIX password in `.env` (values never shown). |
| 2026-10-04 | Agent | Built the **FIX session layer** (`broker/fix_session.py`) + 26 tests. Found and fixed two real bugs while testing: `simplefix.pairs` yields **bytes** tags so a redaction fallback was dead code (a sensitive tag could have printed unredacted), and heartbeats were absorbed unconditionally so a rejection during logon surfaced as a misleading timeout. Ran the **live probe**: TLS works, `CSERVER` accepted (**V12** answered), **V14** answered, and BlackBull **requires** tag 553 (username, derived from `SenderCompID`). Blocker isolated to `RET_ACCOUNT_DISABLED` — most likely the account password rather than the separate FIX API password (**V15**). Recorded **D-020**. Suite now **156 passing**. |
| 2026-10-04 | Agent | Caught and fixed my own leak: the real account login had been used as a **test fixture** in six places and pushed. Replaced with a synthetic value; verified absent from the tree (**D-018 discipline applied to my own output**). |
| 2026-10-04 | User | Reported the password sorted; supplied Spotware's official `FIX-API-Sample`. |
| 2026-10-04 | Agent | Compared our construction against Spotware's own sample — **exact match** (logon body, `CSERVER`, ports, heartbeat semantics, TLS). Re-ran the probe: byte-identical `RET_ACCOUNT_DISABLED`. **Checked the file rather than assuming**: `.env` mtime and size unchanged, so the corrected credential had not landed. Fixed a `setdefault` bug that let a stale ambient variable silently beat `.env`. Opened **V17** (broker-specific symbol ids). Recorded **D-021**. |
| 2026-10-04 | Agent | Probe advanced to `RET_INVALID_DATA`; cTrader docs revealed **price and trade have separate credential sets**, so `from_env` now resolves per-session password/username/SenderCompID overrides (**V18**, +6 tests). Recorded **D-022**. Suite **162 passing**. |
| 2026-10-04 | Agent | Password reverted to the original value and the error reverted to `RET_ACCOUNT_DISABLED` — **reproducibly**. Two different secrets producing two different errors means the password is evaluated *and accepted* before the account state is checked. Conclusion: the credential is likely correct and **the account is disabled** — a broker-side action, not an `.env` fix. Recorded **D-023**; **V16** is the current lead. |
| 2026-10-04 | User | Supplied the broker's connection instruction: **TRADE (5212) first, then QUOTE (5211)** once the trade session is active. |
| 2026-10-04 | Agent | Checked rather than assumed: we were doing the **reverse order, one session at a time** — a real deviation. Rewrote `scripts/fix_probe.py` to the prescribed order and to **hold TRADE open** while QUOTE comes up; teardown in reverse. Re-ran: **error unchanged** (`RET_ACCOUNT_DISABLED` on both, including TRADE-first in isolation), so ordering is **ruled out as the cause** and D-023 is corroborated. Requirement recorded as binding on the adapter. Recorded **D-024**, opened **V19**. |
| 2026-10-04 | User | Asked whether we should switch the implementation to Spotware's `cTraderFixPy`. |
| 2026-10-04 | Agent | Installed `ctrader-fix` and ran it against the same credentials. **It reproduces `RET_ACCOUNT_DISABLED` identically** on both sessions and both `TargetCompID` casings — the client is **exonerated**. Also found `ctrader-fix` fails out of the box on TLS (undeclared `pyOpenSSL`). Kept it as a **diagnostic oracle** (`scripts/fix_reference_probe.py`) rather than adopting it — Twisted-based, last release 2023, poor fit with our orchestrator. Recorded **D-025**; the escalation package is now complete. |
| 2026-10-04 | User | Sent the escalation; supplied a ready-to-send draft for review first. |
| 2026-10-04 | Agent | Wrote `docs/support-escalation.md` — evidence-first phrasing (observation, not assertion), including the two facts that are hard to deflect, and asking whether FIX is available at all rather than assuming a toggle. |
| 2026-10-04 | Broker | **Replied: FIX API is not available to retail clients, including demo accounts.** Account <login> confirmed active. |
| 2026-10-04 | Agent | Recorded **D-026**: FIX is a **policy exclusion, not a toggle**. Assessed pivot options — **(A) cTrader Open API** is a *user-authorized OAuth* model documented as available to anyone with a cTID, so it may not be gated the same way; **(B) IG** publishes a retail REST API as fallback; (C) MT5 rejected (Windows-only, breaks D-007). Opened **V20–V22**. Note: the `BrokerAdapter` ABC keeps the pivot to one adapter — but the FIX layers are real, contained sunk cost, stated plainly. |
| 2026-10-04 | User | Chose **option B** — hand-rolled JSON transport for the Open API. |
| 2026-10-04 | Agent | Measured the official SDK rather than assuming: `ctrader-open-api` 0.9.2 hard-pins five deps (`protobuf==3.20.1`, `pyOpenSSL==24.1.0`, `Twisted==24.3.0`, …); installing it downgraded protobuf and **broke `service_identity`**, degrading TLS verification. Repaired the venv. Built `broker/openapi_protocol.py` — **framing-agnostic** (JSON-over-TCP framing is undocumented, so both candidates are supported and tested), a buffering `MessageFramer`, payload types read from the SDK's generated classes, and recursive secret redaction. 40 new tests; suite **202 passing**. Rewrote `scripts/openapi_probe.py` onto the shared protocol layer. Recorded **D-027**. |
| 2026-10-04 | User | Pointed at the account-authentication docs section. |
| 2026-10-04 | Agent | Read the docs rather than inferring from the OAuth standard: the token endpoint is **GET with query params**, not POST with a body — both scripts were wrong. URL confirmed. Also found that a refusal can return **HTTP 200 with `errorCode`**. Centralised into `broker/openapi_auth.py` with a GET/POST fallback (the docs contradict themselves between the code exchange and the refresh). 19 tests; 221 passing. Surfaced the **Playground**, which issues a token for your own cTID with no redirect URI or OAuth dance. |
| 2026-10-04 | User | Added the Playground access + refresh tokens to `.env`. |
| 2026-10-04 | Agent | First live run: `length` framing decoded an absurd size (2,065,854,561; first byte `0x7B` = `{`) and `newline` found no delimiter in a 73-byte reply. Inspected the raw bytes: **raw concatenated JSON, no delimiter at all**. Implemented `Framing.RAW`. Found and fixed a real bug where a non-object JSON value stalled the parser and silently delayed every message behind it. **THE DECISIVE RUN SUCCEEDED**: application authenticated, account list returned, BlackBull demo identified, TLS 1.3. **V20/V21 ANSWERED.** Noted `permissionScope: 1` = view-only → **V23**. Recorded **D-028**. Suite **234 passing**. |
| 2026-10-04 | User | Confirmed the minimum lot is 0.01, and that the scope is demo-only (no live money). |
| 2026-10-04 | Agent | Recorded **D-029**: V7 answered so the D-013 capital plan stands. Demo-only scope **defers** (does not drop) the tax ruling, the clone/FSP check and the live-account items; D-013 stays the sizing basis; V23 rises. Opened V25/V26. |
| 2026-10-04 | User | Registered the redirect URI and chose **option B** for Phase 6 (trade the broker demo). |
| 2026-10-04 | Agent | Verified the redirect URI matches `.env` exactly. Recorded **D-030**. Built **`broker/openapi_client.py`** (session, account auth, symbols, delta-decoded trendbars, spots) + 26 tests. The tests exposed a **real bug**: `await_message` returned on the first match and discarded the rest of the batch, so a reply arriving in the same TCP read as another was thrown away. Fixed. Then **ran live**: session OK, **199 real H4 candles**, symbol ids resolved, balance read. |
| 2026-10-04 | Agent | Live run exposed a **second, subtler bug**: a 2714-symbol response left **exactly 3 stray bytes** and killed every later request. Cause: `_take_raw` used a **character** offset from `raw_decode` but deleted **bytes**, so multi-byte UTF-8 characters made them diverge. Proved on the same message — old formula consumed **65** vs **68** bytes. Fixed with byte-offset conversion + 3 regression tests (one guarding the guard, since `ensure_ascii=True` would have made the test vacuous). Also found `fromTimestamp: 0` is unserved and that trendbar requests are **paged** via `hasMore`. **G-1's live-data requirement met.** Recorded **D-031**; opened **V27** (H4 alignment). Suite **262 passing**. |
| 2026-10-04 | User | Approved building the `OpenApiAdapter`. |
| 2026-10-04 | Agent | Built **`broker/openapi_adapter.py`** (full `BrokerAdapter` contract: account, symbol info, OHLCV, positions, orders, amend, close) + `scripts/adapter_smoke.py`, a **broker-agnostic** contract test reusable for any adapter. 43 new tests. |
| 2026-10-04 | Agent | The smoke test hung. Timing each step showed **every request taking exactly 15.02s** (authenticate 45s): `receive()` was given the whole remaining budget as the socket timeout, and a real socket **blocks** when idle — so it waited out the full timeout *after* the data had arrived. Fixed with a short idle period once data starts: 0.5–1.9s per call. The unit tests missed it because the fake socket raised instantly when empty; the fake now models real blocking behaviour, with a test asserting a response does not wait out the timeout. Also fixed a design flaw (connect fetched full records for all 2714 symbols = 28 round trips; now lazy). |
| 2026-10-04 | Agent | **ADAPTER SMOKE PASSES FULLY against the live broker — G-1 CLOSED.** balance 1996.06 NZD, 6/6 symbols with `min_lot` 0.01, digits/pip correct per pair (EURJPY max_lot 100 vs 150 — read, not assumed), H4 + D1 candles ordered and coherent, clean reconciliation. Recorded **D-032**. Suite **305 passing**. Order placement remains unexercised pending **V23**. |
| 2026-10-04 | User | Approved starting Phase 2. |
| 2026-10-04 | Agent | Built the **strategy layer**: `strategies/indicators.py` (SMA/EMA/ATR/Bollinger/RSI, pure functions returning `None` through warm-up), `strategies/base.py` (`Strategy` ABC + minimal `StrategyContext`), `strategies/registry.py` (module-path discovery — R-8.3), three reference strategies (**trend**, **mean reversion**, **ML stub**) each carrying ATR-scaled SL/TP, `strategies/signal_log.py`, and `scripts/run_strategies.py` (signal generation only, **no execution**). |
| 2026-10-04 | Agent | **G-2 PASSED against live broker candles.** 6 symbols × 999 bars, 18 strategy instances, **6,229 signals, 0 missing SL/TP**. Split: ma_crossover 226, bollinger_meanrev 711, ml_stub 5,292; long 3,111 / short 3,118. |
| 2026-10-04 | Agent | Wrote the tests expecting to *check* G-2 and found it is **enforced structurally instead**: the `Signal` contract refuses to construct a directional signal without SL/TP, so the prior project's silent never-trades bug is unreachable rather than merely detected. The test for the log's own (now redundant) check has to *forge* a signal by bypassing the frozen dataclass to reach it at all. |
| 2026-10-04 | Agent | Two bugs found by the tests. (1) `SignalLog.read_back()` called `flush()` on a **closed** handle — and the runner closes the log and then verifies its own output, which is precisely the sequence a self-checking run uses. (2) The **ML stub's default model emitted nothing**: it returned a raw return difference (~0.001) that almost always fell under `min_confidence` (0.1). A stub that never fires proves nothing about the interface it exists to exercise; the score is now scaled. Also corrected one of my own tests (an EMA does not exceed an SMA across a *multi-bar* step change — the window drops old values wholesale while the EMA still converges). Recorded **D-033**. Suite **395 passing**. |
| 2026-10-04 | User | Asked how to address the backtester/broker grid mismatch. |
| 2026-10-04 | Agent | Measured both grids instead of assuming. Broker D1 opens at 21:00 UTC or 22:00 UTC depending on the month, and the changeovers are **US DST dates** (2023-03-12, 2023-11-05, 2024-03-10, …) — so the anchor is the **5pm New York FX rollover**, not a UTC offset. H4 hours are 01/05/09/13/17/21 UTC in summer and 02/06/10/14/18/22 in winter, exactly matching that. Built `core/bar_grid.py` (anchor declared once, resolved through `zoneinfo`) and pointed `resample_ohlcv` at it. |
| 2026-10-04 | Agent | Parity measured against the broker's own bars: **UTC floor 0/999 (0.0%) → NY 17:00 anchor 788/999 (78.9%)**. Rewrote `check_bar_alignment.py` from a diagnostic into a pass/fail check that also reports how many of the broker's own bars sit **off** our grid — currently **0** for every symbol, H4 and D1. Recorded **D-034**. |
| 2026-10-04 | Agent | **The parity check immediately found a far more serious bug.** USDJPY showed a close difference of **15762.77** — a number no JPY price can produce. `trendbars_to_candles` was dividing trendbar prices by `10 ** digits`; cTrader uses a **fixed 100000** for every symbol. Correct for all five 5-digit pairs *by coincidence* (`digits == 5`), wrong by exactly **100×** for both JPY pairs. A 100× price error corrupts every stop distance, pip value and P&L on those pairs. Fixed via `TRENDBAR_PRICE_SCALE`; **15762.771 → 0.00300**. |
| 2026-10-04 | Agent | Found that an **existing test had encoded the bug** (`test_a_different_digit_count_scales_differently` asserted 3 digits → /1000), so the suite was green while the code was wrong. Rewrote it as an invariant test and added `tests/test_trendbar_scaling.py` pinning the exact wire values from the live demo. Noted that the adapter's own docstring had *already warned* about this exact failure mode — a docstring is not a check. Recorded **D-035**; opened **V28** (the order-price scale is the same class of unverified assumption and cannot be checked until V23). Suite **442 passing**. |
| 2026-10-04 | User | Approved starting Phase 3. |
| 2026-10-04 | Agent | Started the cost model by **measuring rather than finding a swap table**. The broker's symbol record carries the whole cost schedule: commission rate and type, `swapLong`/`swapShort`, `swapCalculationType`, `swapRollover3Days`, `swapTime`, `swapPeriod`. Pulled the field semantics from the **cTrader Open API model-messages reference** instead of inferring them — which gave `ProtoOADayOfWeek WEDNESDAY = 3`, so `swapRollover3Days = 3` on all six pairs is R-4.1's **triple-swap Wednesday, measured**. **V10 answered.** |
| 2026-10-04 | Agent | The same record independently **confirms D-034**: `scheduleTimeZone = America/New_York` with `startSecond = 61200` (17:00). Two independent sources agreeing on the anchor the grid was derived from. |
| 2026-10-04 | Agent | Built `costs/` — `SymbolCosts` (per-symbol, from the record) and `CostModel` (spread, commission per side twice, swap-as-cash with the triple multiplier, all converted to the account currency). 47 tests with **hand-computed** expectations. |
| 2026-10-04 | Agent | **Caught a currency bug in my own new code before it ran**: I read `measurementUnits` as the quote currency, but it is the **base** (EUR for EURUSD, USD for USDJPY), so every EURUSD cost would have been denominated in EUR. The rule already existed in the adapter and my new code duplicated it *and got it wrong*. Extracted `core/pairs.split_pair`, used it in both, and added a cross-check that refuses to guess when the pair name and `measurementUnits` disagree. |
| 2026-10-04 | Agent | Found the demo's commission config **matches no published BlackBull account** — EURUSD at $2.50/lot/side and the other five pairs at **zero**, while the published schedules are "no commission" (ECN Standard) or "$3.00/side" (ECN Prime). Five zero-commission FX pairs is not a product anyone sells, so the demo record looks **partially configured**. Therefore `CostModel` has **no default preset**; one of four must be named explicitly. Raised as **OD-5**. |
| 2026-10-04 | Agent | Re-quantified R-4.2 with our own rates: a 5-night EURUSD long incl. a tripled Wednesday costs **≈7.1×** its spread+commission (cited as ~8×). Direction confirmed, magnitude close — but recorded as broker- and account-specific rather than universal. Opened **V29** (spreads are modelled assumptions, calibratable from the broker's live spot feed). Recorded **D-036**. Suite **489 passing**. |
| 2026-10-20 | User | Provided a **read-only mount** of the NAS cron output and repo reports (`Y:\Ben\hermes\data\...`) instead of granting SSH — the same information, without handing over a shell. |
| 2026-10-20 | Agent | **The mount overturned my own conclusion.** Hour 21 UTC is **8–11× wider** than calm hours across all six pairs. D-045 had said the rollover was *not* expensive — it had sampled hour **20** and generalised to hour **21**. D-045 even flagged `❌ 21:00 UTC is not sampled`, then led with the negative claim anyway. Recorded as **D-046**; D-045 kept unaltered and marked superseded, because the log's value is showing the reasoning that produced the error. |
| 2026-10-20 | Agent | Merging the frozen local store recovered the **onset**: EURJPY 1.60 → 4.25 → 14.80 across hrs 19/20/21, so the widening **begins before 21:00**. A dry run against a copy of the NAS store first — which corrected my own claim that it would recover '147 rows, hour 20 only'. In fact **0 of 1,335 rows overlapped**: the samplers never sampled the same instant. |
| 2026-10-20 | Agent | Recorded the **cost-model consequence**: `CostModel` uses a flat spread, so Phase 3's "costs are 115–132% of gross" is a **floor, not an estimate** for any trade held at the rollover. Two fixes recorded (R-4.4's filter, or a time-varying spread that breaks the G-3 identity). |
| 2026-10-20 | Agent | Implemented R-4.4 as a filter and **measured it**: net +117.16 → +14.15. Reported it as a loss rather than shipping it, which is when the real cause appeared — the filter **cancelled** where the rule says **defer**. |
| 2026-10-20 | Agent | Made the spread time-aware. The flat model had hidden **50%** of the spread cost; net fell **53%**. Attribution pinned it to **132 round trips** filling at 21:00/22:00 UTC, not to a general cost rise. |
| 2026-10-20 | Agent | **Deferral worked** (+43.03 vs the honest baseline, 87% of it through the spread) — the first claim this week where the mechanism and the gain matched. Refused the better-scoring 240-minute variant on suspicion, then **tested the suspicion** and confirmed it: 79% of its lead from one fold. |
| 2026-10-20 | Agent | The fold test answered a bigger question than it was asked. **Fold 1 loses ~20% under every policy** — the 15% hard halt would have fired — and the strategy is negative in 2 of 6 folds whichever rule is applied. **The rollover was never the problem.** Recorded as the honest end of this line: 98.44 NZD over 5.5 years at Sharpe 0.011. |
| 2026-10-04 | User | Chose: build the backtester **and** measure the spreads in the same pass, rather than one or the other. |
| 2026-10-04 | Agent | Built **`scripts/measure_spread.py`** against the broker's live spot feed. Probed before coding: **spot prices use the same fixed ×100000 scale as trendbars** (D-035), so USDJPY bid reads `15788000` = 157.88 — `10 ** digits` would have repeated the identical 100× error. Measured medians: EURUSD 1.10, GBPUSD 1.20, USDJPY 1.20, AUDUSD 1.20, USDCAD 1.30, EURJPY 1.60. My `ecn_standard` guesses were within 0.1 pip; my `demo_measured` guesses were **4× wrong** (0.2–0.7 vs 1.1–1.6). Recorded as a *spot reading*, not a session profile. **V29 answered.** |
| 2026-10-04 | Agent | Built **`backtest/`** — bar replay, bid/ask fills, spread + commission + swap, trade record. Two conventions chosen to be pessimistic: intrabar ambiguity **resolves to the stop**, and a round trip crosses the spread **once**. Sizing is an explicit placeholder for Phase 5. |
| 2026-10-04 | Agent | **G-3 PASSED.** A hand-computed EURUSD trade reconciles line by line, and across **4,742 real trades** `|net - (gross - spread - commission - swap)|` is **0.00e+00** on every preset. The hand computation earned its keep by exposing a **sign bug**: `swap_cost` returns a signed cashflow, and subtracting it *added* the cost, turning a losing trade into `+134.85`. Fixed by making all three cost lines read uniformly (positive = money out), so a swap credit cannot flip sign and inflate results. |
| 2026-10-04 | Agent | **Ran it over 5.5 years of the broker's own bars.** Gross **+1,181.40 NZD** but **net NEGATIVE under every preset**: −306.78 (ecn_standard), −174.94 (ecn_prime), −379.21 (demo_measured). **Costs exceed gross by 115–132%, and swap is 40–46% of all costs** on 3,656 of 4,742 trades held overnight — R-4.2's warning borne out across a whole book rather than one trade. FX conversion **derived** from the broker's own quotes (NZDUSD as a never-traded reference), refusing to substitute an assumed rate. Recorded **D-038**. Suite **531 passing**. |
| 2026-10-04 | User | OD-5 answered: **"Run both, no headline default — report the two side by side."** The live account type is currently undecided. |
| 2026-10-04 | Agent | Built **B** (`scripts/fetch_broker_history.py`): the broker's own trendbars into the local cache. **H4 8,492–8,508 bars per pair back to 2021-04-16** (server cap, ~5.5y) and **D1 ~6,050 back to 2005-01-01** — with the D1 archive actually reaching 1989, floored because pre-1999 "EURUSD" cannot be a real rate. **Off-grid 0 on every series**, so D-034's grid parity is now **structural**: there is no resampling step in the loop at all. |
| 2026-10-04 | Agent | **The first B run exposed cache contamination.** `written 6061, cached 7326` for EURUSD D1 — the extra **1,265 bars were stale Yahoo D1 bars at 23:00 UTC** coexisting with the broker's at 21:00/22:00, because the key `(symbol, timeframe, ts)` treats them as different rows and `read()` merged them into one series carrying **two different bar grids**. The off-grid count confirmed it exactly: 1,265. Added a `source` column keyed into the primary key, defaulted reads to `broker`, and wrote a migration that preserves old rows as `legacy-unattributed` — visible to `sources()` but **never returned by a default read**. Without that, a backtest would have silently replayed two grids as one. |
| 2026-10-04 | Agent | Separated the "unexpected gaps" into two kinds. D1's cluster on Christmas/New Year/Thanksgiving — **market holidays**, which the integrity checker has no calendar for, so it misreports expected closures as faults (**V31**). And a genuine hole that is **identical on all six pairs**: `2023-04-04 21:00 -> 2023-04-18 05:00` (79 bars), plus a second on GBPUSD. Six pairs do not stop trading for 13 days at the same instant, so this is a **server-side archive gap**, not market closure. Phase 4 must treat such windows as hard boundaries (**V30**). Recorded **D-037**. Suite **502 passing**. |

---

## 11. Review checklist (for the user)

Phase 1a + the FIX protocol and session layers are built and tested. The logon is well-formed
against the live engine; the remaining gate is account-side.

- [ ] **V15 — regenerate the FIX API password** in cTrader (Settings → FIX API) and put *that* in
      `.env`. The account trading password does not work. **Never paste it into chat.**
- [ ] **V16** — confirm FIX API is enabled for the demo account.
- [ ] **Escalate to BlackBull** using the ready-to-send message in
      **`docs/support-escalation.md`** — it leads with the two facts that are hard to deflect
      (Spotware's own library reproduces the error; a wrong password returns a *different* error)
      and asks whether FIX is available on retail demos rather than assuming a toggle is off.
- [ ] **V7 — minimum lot size.** Still the one item that can invalidate D-013's capital plan.
- [ ] **V11** — confirm `blackbull.com` + **FSP403326**; the FMA lists `BlackBull FX` among fake
      platforms.
- [ ] **Tax ruling (D-012.1)** — needed before live money only.
- [ ] **Anything over-specified** for a solo project — call it out and I'll cut it.
