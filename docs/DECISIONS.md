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
