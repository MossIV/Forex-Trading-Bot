# Handoff for the next model

Read this before editing. `DECISIONS.md` is the authoritative record; this file is the short
version — the decisions not to reopen, and the traps that have already caught someone.

**Current state:** `main`, 1,062 tests passing, 78 decisions (D-001…D-078). The merged feature
branches are **deleted and archived as tags** — `archive/chore-alignment-guard`,
`archive/feat-risk-gate`, `archive/feat-cross-sectional`, `archive/feat-strategy-improvements`,
`archive/feat-alpaca-macro-runner`, `archive/chore-repo-organise-and-launcher`,
`archive/feat-oracle-linux-10-aarch64`, `archive/feat-sleeve-ledger-alerts-nzd`,
`archive/fix-reconcile-pending-fills-and-peak`, `archive/fix-d078-audit-remediation` — each annotated with what it did and
where it merged. `git branch <name> archive/<name>` restores one exactly, though the commits are
already in `main`'s history, so there is nothing to recover.
`docs/DEV_STATE.md` is **stale** (last updated at D-049) and describes a phase structure the
project has since moved past. Trust `DECISIONS.md` and this file over it.

## What this is

A forex trading bot for one New Zealand retail account, on **six majors and crosses, H4 and D1**.
Python 3.11 in `.venv`. Broker access is **cTrader Open API over hand-rolled JSON** — no SDK
(D-027). Everything runs from a cache; a backtest needs no broker connection at all.

```
start_paper_daemon.sh   one-click 24/7 Alpaca paper daemon launcher (15m verbose heartbeat, 25 MB rotating log)
core/                   contracts, bar grid, session windows, higher-timeframe alignment, env loader (`env.py`)
broker/                 Alpaca REST v2 client (paper-locked), cTrader Open API client/adapter, legacy FIX layer
costs/                  spread, commission, swap — measured from the broker's own symbol records
strategies/             indicators, base, registry, schedule.py, `macro_risk_parity.py` (D-075 PASS), FX/CFD families
backtest/               the engine: replay, fills, costs, exits — and the optional risk-gate seat
risk/                   sizing, kill switch, correlated heat, gate.py, persistent `alpaca_state.py` ledger
validation/             metrics, splits, PBO, monte carlo, and scoring.py (the gates)
scripts/                active runner (`alpaca_macro_runner.py`), data fetchers, shared helpers;
                        historical studies in `scripts/research/`, archived probes in `scripts/legacy_probes/`
```

Run the tests with `.venv/Scripts/python.exe -m pytest`. **Never pipe pytest through `tail`** —
the pipe returns 0 and the exit code is lost, which has already let a red suite be committed.

## Decisions that have been made — do not reopen these

- **The account halts are 10% soft / 15% hard** (D-010). They were questioned when carry showed
  50–86% drawdowns and kept, because risk-based sizing brings the drawdown *inside* them rather
  than needing a family-specific rule. Do not introduce per-family halt levels.
- **0.01 lots is a hard floor, and so is the step.** The broker's minimum and step are both
  0.01 lots. "Scale the position down" is therefore **not available** — a strategy that needs
  less risk needs a **bigger account**, not a smaller lot.
- **Raising the lot size does not improve the return on capital** (D-065). Return and drawdown
  are the same dial; every size tested breaches the halt, and the drawdown grows faster than the
  return. Do not propose "just trade bigger".
- **The spread profile is keyed on New York local time**, not UTC (D-052/D-054). The rollover
  follows the broker's 17:00-New-York anchor and moves with US DST, so a UTC key splits one
  phenomenon across two buckets. Do not revert to UTC hours.
- **The deciding window is the recent one, and it is not sufficient on its own** (D-058/D-062).
  A whole-sample figure has misled twice. But a recent-window pass is also blind to crash risk,
  so the worst-case gate exists alongside it. Both must be satisfied.
- **The worst-case gate is binary on the size tested** (D-062). "Scale to 0.2× and it passes" is
  explicitly *not* a pass: a strategy at 0.2× is a different configuration and must be measured.
  The scaling is reported as the next step, never used as an excuse.
- **`FixedLotSizing` ignores equity**, so re-running at a smaller lot is a *rescaling*, not new
  evidence — the trades come out identical. Risk-based sizing changes the trades and is the only
  sizing worth testing (D-063).
- **R-4.4 windows defer rather than cancel** (D-047/D-048). R-4.4 forbids sending an *order* in
  the rollover window, not taking the trade. Cancelling made a crossover wait days for the next
  signal and cost more than it saved.
- **No credentials in any output, ever.** Not the FIX password, not the client secret, not the
  access or refresh token, not an account identifier. Raw protocol dumps go to gitignored files
  only. The `.env` is gitignored and its values must never be echoed — not even a prefix.
- **The risk layer is wired in through `risk/gate.py`, and it is inert unless a run asks for it**
  (D-066). `run_backtest(..., gate=...)` is opt-in, and `scripts/risk_gate_impact.py` is the
  measurement. Published drawdowns before D-066 were produced with **no halt in force** — 79.2%
  became 42.0% on the same family once the layer ran. Do not read a pre-D-066 drawdown as
  something an account could have travelled.
- **The engine replays one symbol at a time**, so every risk number is per symbol. Correlated
  heat and the cross-symbol position count **cannot bind** until the replay is time-interleaved;
  do not report them as enforced. Any comparison that changes **two** things at once — sizing
  *and* the vetoes, say — attributes nothing; D-066 keeps one such comparison as the worked
  example of that trap.
- **A declared trial count deflates nothing without `variance_of_sharpe`** (D-067). `E[max SR]` is
  proportional to `sqrt(Var(SR_trials))`, so `n_trials` is decoration at variance 0 — measured:
  DSR identical at *n* = 1/7/50/500. Every search script was in that state, so the DSRs in
  D-061/D-064 came from a path that corrected for nothing. `score_candidate` now reports the
  inert case in its own output; `variance_of_trial_sharpes(scores)` is the fix.
- **`--gate` with a D1 execution is refused** (D-067). Every D1 bar is stamped at the rollover, so
  R-4.4 refuses nearly every entry — and because the window is fixed in UTC while the stamp moves,
  it refuses them only while New York is on EDT. That seasons the sample rather than measuring
  anything. Signals on D1, fills on H4.
- **The rebalance schedule has two anchors, in `strategies/schedule.py`** (D-067). `calendar` is
  anchored to the trading day and is what `cross_sectional` uses; `bars` counts from the series
  start, which makes the schedule a property of the DATA WINDOW — re-fetching history moves every
  rebalance date. `carry`/`tsmom` still pass `bars` because their published numbers were produced
  under it. Unifying them is a results-changing change with its own decision.
- **An account requirement is per pair and per risk fraction — never a single headline** (D-068).
  `min equity = min_lots x loss_per_lot / risk_fraction`, so it follows the family's stop distances:
  ~10,900 for carry's 300-pip stops, **18,523 for xsmom's 808-pip EURJPY stop**, and every one of
  those halves at 1.0%. D-063's flat "~9,000–12,000" and D-067's "~25,000" were both loose (the
  first used 266–300 pips at an NZD/USD of 1.6; the second was the balance a run was launched at).
  `xsmom_search.py` prints the requirement beside the implied sizes on every run.

## The traps

**`except ...: return default` is the single most expensive pattern in this repo.** It has
produced a cost model that read as empty and silently used the wrong spreads for three runs, and
a sampler that reported "market closed?" for three days of authentication failure. A failure that
is absorbed and replaced with a plausible default is worse than a crash, because the output then
names a cause that was never checked. When writing an `except`, ask what the caller will *conclude*
from the default.

**Verify against the thing that settles it, not against the code.** The swap sign was wrong and
the test that guarded it asserted the same wrong reading, so it passed. It was only caught by
checking against the engine's own P&L arithmetic. A test written from the same premise as the
code cannot find the code's error.

**A check that cannot fail is worse than no check.** A gate was written as
`scaling > 0 and scaled_net > 0`, which is vacuously true whenever the deciding window passes —
it would have changed no verdict while looking like protection. Before trusting any assertion,
ask **what input would make it fail**, and if there is none, delete it or fix it.

**A limit that runs only in a unit test is a description, not a limit.** The whole risk layer —
halts, margin ceiling, spread rule, R-4.4 windows — had a test per veto and **no caller**: the
engine took a `sizing` callable and one script injected one. So every published drawdown had been
produced with no halt in force until D-066 wired it in (`risk/gate.py`, opt-in). Wiring it moved
one family from a 79.2% drawdown to 42.0% on identical bars. **Before quoting a number, check the
thing that would have bounded it was actually running.**

**A parameter that feeds a correction must be exercised with a non-default value.** `n_trials` was
declared by every search script while its sibling `variance_of_sharpe` defaulted to 0 — and the
benchmark is proportional to `sqrt(variance)`, so the trial count corrected for nothing at all
(D-067). It read as a working multiple-testing correction for the whole project's life.

**`SPECIFICATIONS.md` is stale on the interface, and it is nominally the source of truth for
*what*.** **R-7.5 still mandates FIX 4.4** (and the Phase-1 row with it) while D-026/D-027/D-028
settled the FIX refusal and the cTrader Open API pivot. Read requirements there, but take the
interface from `DECISIONS.md`.

**The D1 bar close *is* the rollover — and its open date is `D-1`.** Every cTrader D1 bar is stamped at NY 17:00 (`21:00/22:00 UTC`) on calendar day `D-1` and closes 24 hours later at NY 17:00 on day `D` (carrying day `D`'s close). This creates two traps: (1) a system trading the daily close trades at the widest spread of the day and R-4.4 admits entries **only while New York is on EDT** (D-067); (2) aligning intraday M5 bars on day `D` to D1 bars by `d1.timestamp.astimezone(NY).date() < D` leaks **today's own closing price** into 09:30 NY (D-071, which turned a `PF 1.09` filter into a fake `PF 5.06`). Always require `d1.timestamp + timedelta(days=1) <= bar.timestamp` with a runtime `assert`.

**Timing is the wrong instrument for a correctness property.** A performance guard based on
wall-clock time failed intermittently under load, then failed alone but passed in the suite,
then the reverse. It now counts the elements the strategy actually reads, which is deterministic.

**A test's own harness can be what it measures.** Two versions of the performance guard measured
the harness's `bars[:i+1]` slicing rather than the strategy. When a measurement surprises you,
check what else it could be measuring.

**A check can be right about the file and wrong about the question.** A grep for `^\*\*Answer:\*\*$`
reported QUESTIONS.md as 18 unanswered while all 20 were answered — the answers sit on the line
*after* the marker. The file was correct and the check was written from the wrong premise, which
is this repo's most repeated defect. When a check reports a problem, confirm the premise before
acting on the finding.

## Where things are

- **Every recorded result has its raw output in `docs/analysis/`**, named for its decision. If a
  number in `DECISIONS.md` looks wrong, the log that produced it is there.
- **`validation/scoring.py` holds the gates** — fold/period consistency, two windows with the
  recent one deciding, worst case at the size tested, deflated Sharpe with the trials *and their
  variance* declared, and economics. `score_candidate()` is the entry point; `CandidateScore.passes`
  requires every one and `report()` names which refused, plus a **NOTE when the deflation is inert**
  (variance 0 — see D-067).
- **`scripts/`** — each search writes to stdout; redirect to a file and append to `docs/analysis/`.
  `xsmom_search.py` and `carry_search.py` also print the **account requirement** per pair and
  **duplicate configurations**, so neither a misleading headline nor a lever that did nothing can
  pass unnoticed.
- **`reports/`** is gitignored and holds data, not source: the bar cache, the symbol-record
  cache, the spread profile. Deleting it is safe but means re-fetching.
- **`docs/QUESTIONS.md` is CLOSED** — all 20 answered, banner at the top naming where four of the
  answers were later superseded (D-013, D-017, D-014). Do not go answering it again.
- **Deleted branches live on as tags**: `git tag` lists `archive/<branch>`, each annotated with
  what it did and which merge commit it landed in.

## The honest summary

**Seven strategy families tested across FX, macro cash CFDs (D-070), and BlackBull US Equity CFDs
(D-071) under time-interleaved risk gating, live-deflated DSR, and the D-070 DD-matched hurdle
(5.07%/yr at 10% DD): 0 strategies currently pass all 5 gates.** On H4/D1 FX and macro CFDs,
high minimum-lot capital (`XAUUSD` 25.5k, `NAS100` 14.6k) and retail overnight financing (`−6.45%/yr`
on indices, `−6.31 pips/night` on Gold) consume multi-week alpha. **FIRST 5-GATE PASS IN PROJECT HISTORY (D-075):** After 74 zero-pass studies on BlackBull CFDs,
**5-Macro Risk-Parity Trend (`SPY/TLT/GLD/DBC/UUP` + `SHY`/`BIL`) on Alpaca 1× Cash (`$0` comm,
`$0` overnight swap, fractional shares at 3,400 NZD, 24/7 native Linux REST API)** passed **all 5
acceptance gates + 18.9-year daily MTM max DD `< 10%`** (`2008-01..2026-11`, `227` months, `13.5y`
out-of-sample prior to D-074). Exact D-074 replica **`M1` (`Weekly, SHY, 7%v`)** delivered
**`+5.76%/yr` over 18.9y (`7.55%` MTM DD, `MTM_SR +0.96`, `16/19` years+, `0` halts)**,
**`+8.57%/yr` recent 5y (`4.78%` MTM DD, `MTM_SR +1.37`, `DSR 0.963` even under D-074 cross-family
variance)**, **earned `+6.8%` in 2008 GFC, `+0.8%` in 2020 COVID, `+6.5%` in 2022 bear market**,
and passed even at **5× cost stress (`20 bps RT`)**. **`M3` (`Weekly, BIL, 7%v, 2%db`)** delivered
`+8.79%/yr` recent 5y (`MTM_SR +1.45`, `DSR 0.985`, `+9.4%` in 2022). **Production Alpaca Paper
Trading runner is built & live dry-run verified (D-076):** `broker/alpaca_client.py`,
`strategies/macro_risk_parity.py`, `risk/alpaca_state.py`, `scripts/alpaca_macro_runner.py`, and
`deploy/alpaca-macro-rp.service` (hard paper-only lock, persistent D-010 KillSwitch high-water
mark, sell-before-buy execution, weekly idempotency, live slippage telemetry).
