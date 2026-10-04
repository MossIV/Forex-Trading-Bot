# 04 — Validation Methodology and Anti-Overfitting Gates

**Question this document answers:** How do we prove a strategy has a *real* edge and is not curve-fit?

**Status:** Research (proposed defaults — numeric gates are labelled as tunable defaults, not invariants).
**Author note:** Every substantive claim carries a source URL. Where the evidence is weak or contested, it is said so.

---

## Executive summary

The prior project (`D:\github\Trading_Bot`) found empirically that D1 forex trend strategies face a hard return/Sharpe tradeoff (~22% return at Sharpe ≈ 0.70 vs. ≈1.58 Sharpe at near-zero return), and that parameter optimisation only moves a strategy *along* that frontier rather than outside it. That is the classic signature of overfitting: the optimiser is fitting noise, so the more you search, the more you can inflate in-sample metrics without improving — and often while *degrading* — out-of-sample (OOS) performance.

The single most important consequence for this build is a change of process, not of parameters: **validation is the product, not an afterthought.** A backtest number is a *lower bound on optimism* until it has survived (a) temporally separated, purged and embargoed out-of-sample evaluation, (b) a correction for the number of trials attempted, and (c) cost/robustness stress tests. Bailey and López de Prado proved that a modest search — as few as **7 independent configurations over a 2-year history** — is enough to manufacture an annualised in-sample Sharpe of 1.0 when the *true* OOS Sharpe is zero ([Pseudo-Mathematics, Notices of the AMS 2014](https://www.davidhbailey.com/dhbpapers/backtest-pseudo.pdf)). Any process that does not report *how many trials it ran* cannot assess its own overfitting risk (same source). Off-the-shelf backtesting software almost never controls for this ([Bailey, "How to Spot Backtest Overfitting"](https://www.davidhbailey.com/dhbtalks/battle-quants.pdf)).

This document specifies the validation harness and the concrete acceptance gates the backtest engine and CI must enforce so that no strategy reaches live capital without real, corrected, out-of-sample evidence.

---

## 1. Why in-sample optimisation on FX data fails live

Four distinct failure modes compound, and they get worse in forex specifically:

**Data snooping / multiple testing.** If you try *N* strategy configurations, the best backtest is the luckiest one — the maximum of *N* noisy draws, not the one with the most skill. Bailey & López de Prado show the expected maximum in-sample Sharpe under zero true skill grows roughly as `E[max SR] ≲ √(2·ln N)` scaled by sample variance; trying 10 configurations is expected to yield an in-sample Sharpe of **1.57 with a true OOS Sharpe of zero** ([Pseudo-Mathematics](https://www.davidhbailey.com/dhbpapers/backtest-pseudo.pdf)). The optimum is, by construction, the most overfit point in the grid.

**Backtest overfitting.** Even a single "best" strategy, chosen by any search over parameters or rules, is biased upward. "If the researcher tries a large enough number of strategy configurations, a backtest can always be fit to any desired performance for a fixed sample length" ([What to Look For in a Backtest, SSRN 2308682](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2308682)). This inflates in-sample metrics and, under serial-correlation ("memory") effects, actually produces **negative** expected OOS returns rather than merely zero ([Pseudo-Mathematics, SSRN 2308659](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2308659)) — which matches the prior project's observed Sharpe collapse.

**Small effective sample in FX.** Only ~250 daily bars/year. A 10-year D1 history is ~2,500 bars but far fewer *independent* observations because of serial correlation and overlapping holding periods — a 20-day trend trade occupies ~20 bars of information, so 10 years may contain on the order of a few hundred independent trades. Effective sample size is smaller than the raw count suggests; trades clustered in one trend are not independent bets ([How Many Trades Are Enough](https://medium.com/@trading.dude/how-many-trades-are-enough-a-guide-to-statistical-significance-in-backtesting-093c2eac6f05)).

**Regime change / non-stationarity.** FX regimes (carry regimes, rate-differential regimes, vol regimes, central-bank policy) rotate on multi-year timescales, so any single holdout period is a sample of one regime. A strategy validated on 2015–2020 has effectively not been tested on 2021–2024 conditions. This is why cross-sectional-style random k-fold is invalid here — adjacent observations share information ([CPCV guide](https://thequanthackers.com/methodology/cpcv)).

---

## 2. Walk-forward analysis

Walk-forward (WF) refits parameters on a training window and evaluates **only** the subsequent, unseen test window, rolling through history ([AFML ch. 12](https://github.com/nutdnuy/afml-book-skill/blob/main/.github/skills/lopez-de-prado-financial-ml/chapters/ch12-backtesting-through-cross-validation.md)).

- **Anchored (expanding) windows:** training always starts at t₀ and grows; test window rolls forward. Preserves all history, tests parameter stability as data accumulates. Good when you believe older data still carries signal.
- **Rolling (fixed-length) windows:** training window slides, discarding ancient data. Better under regime change; more responsive but noisier and more prone to whipsaw parameter drift.

**Sizing.** Common practice: train ~2 years, test ~3–6 months, step = test length ([Forward Testing guide](https://digitalninjasystems.wpcomstaging.com/2026/05/16/how-to-validate-backtest-results-with-forward-testing)). For D1 FX, a defensible default is **train ≥ 3 years (≈750 bars), test 6–12 months (≈125–250 bars), step = test length**, giving several non-overlapping OOS folds across a 10–15 year history.

**Purging and embargo (mandatory).** Raw WF leaks when the label of a training sample overlaps the test period (e.g. a training bar whose forward-looking trade resolves inside the test window). *Purging* removes any training observation whose information interval overlaps the test set; *embargo* additionally drops a buffer *after* each test fold to absorb serial correlation ([Purged K-Fold with Embargo](https://github.com/Furkan-rgb/PurgeEmbargoKFoldCV/blob/main/README.md); [AFML ch. 7 & 12](https://toc.uni.li/FLMF049641.pdf)). Embargo is typically 1–2% of the sample length ([CPCV guide](https://thequanthackers.com/methodology/cpcv)). **No fold is out-of-sample without purging and embargo** — averaging more folds redistributes leakage, it does not remove it.

**How many folds?** A single split cannot support a conclusion. Require **≥ 6 non-overlapping OOS folds**; below that, the OOS estimate is itself a small sample of one path. WF gives *N* sequential paths; CPCV (§3) gives many more and is preferred for the headline verdict.

**Watch the WF efficiency ratio** (OOS Sharpe ÷ IS Sharpe). Sustained > 0.7 signals robustness; < 0.4 signals fragility ([5-Step Validation](https://digitalninjasystems.wpcomstaging.com/2026/05/14/from-backtest-to-live-trading-a-5-step-validation-process)). Low efficiency plus high IS Sharpe = the prior project's exact failure mode.

---

## 3. Cross-validation for time series: CPCV and PBO

Standard k-fold shuffles observations and leaks the future. **Combinatorial Purged Cross-Validation (CPCV)** partitions history into *N* contiguous groups, chooses *k* as the test set, and evaluates **all C(N,k) train/test combinations**, producing a *distribution* of backtest paths rather than one number ([CPCV guide](https://thequanthackers.com/methodology/cpcv); [AFML ch. 12](https://toc.uni.li/FLMF049641.pdf)). Each split is purged and embargoed. Example sizes: N=6,k=2 → 15 paths; N=8,k=2 → 28; N=10,k=3 → 120 ([ml4t CPCV](https://github.com/horatioh/ml4t_diagnostic/blob/main/docs/methods/cpcv.md)).

**Probability of Backtest Overfitting (PBO)** (Bailey, Borwein, López de Prado & Zhu, *Journal of Computational Finance* 20(4), [SSRN 2326253](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253)): across all combinatorial paths, rank the *S* candidate configurations in-sample, then check where the IS winner lands out-of-sample. PBO is the fraction of paths where the **IS-best configuration underperforms the OOS median** ([PBO/CSCV guide](https://algodrill.app/combinatorial-purged-cross-validation)). Interpretation:

| PBO | Meaning | Action |
|---|---|---|
| < 0.05 | Strong evidence of genuine edge | Proceed |
| 0.05–0.25 | Some evidence, uncertain | Increase data / simplify |
| 0.25–0.50 | High overfit risk | Reject or redesign |
| > 0.50 | IS winner is a coin flip OOS | Reject — do not deploy |

**Why CPCV beats a single split:** it stress-tests the *selection rule itself* across many regimes, not just one fitted model on one path, and yields the distribution PBO requires. Within CPCV, a positive **IS↔OOS rank correlation (> 0.7)** is direct evidence of generalisation; near-zero or negative correlation means the optimisation is fitting noise ([CPCV guide](https://arithmion.com/learn/en/validation-and-debunking/combinatorial-purged-cv)).

---

## 4. Multiple-testing corrections and an honest Sharpe

**Deflated Sharpe Ratio (DSR)** — Bailey & López de Prado, [SSRN 2460551](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551), [PDF](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf). DSR = Probabilistic Sharpe Ratio evaluated against a *haircut* benchmark `SR*` = the expected maximum Sharpe achievable from *N* independent trials with zero true skill:

- `SR* = √V[SR] · [(1−γ)·Z⁻¹(1 − 1/N) + γ·Z⁻¹(1 − 1/(N·e))]`, with γ ≈ 0.5772 (Euler–Mascheroni).
- `DSR = Z[ (SR − SR*)·√(n−1) / √(1 + ½SR² − γ₃·SR + ((γ₄−3)/4)·SR²) ]`.

**Inputs it needs:** observed per-observation Sharpe; number of independent trials *N*; variance of the trial Sharpes *V[SR]*; sample length *n*; return **skewness γ₃** and **kurtosis γ₄** (corrects for non-normal returns); a benchmark SR (0 for "did it beat nothing?", buy-and-hold for "did it beat the market?"). Worked example: a Sharpe that appears 99%-significant (PSR 0.99) can drop to a **DSR of 0.82** once many trials are declared ([Quantdare DSR](https://quantdare.com/deflated-sharpe-ratio-how-to-avoid-been-fooled-by-randomness/)). **Reporting rule:** a strategy's declared N is the total configurations evaluated across *all* research including discarded ones — not just the final grid.

**White's Reality Check (2000, Econometrica)** — tests H₀: "the best model in the search has no predictive superiority over the benchmark." Inputs: a universe of *M* candidate models, per-period performance differential `f_k,t = perf(model_k) − perf(benchmark)`, and a **stationary bootstrap** (Politis–Romano, ~500–10,000 resamples, smoothing q≈0.5) to construct the null distribution of the maximum. Null says `E[max_k f_k] ≤ 0`; a small p-value means at least one model is genuinely superior after accounting for the whole search ([White 2000 PDF](https://users.ssc.wisc.edu/~behansen/718/White2000.pdf)).

**Hansen's SPA test (2005, JBES)** — the RC uses the *least favourable configuration*, so it loses power when many junk models are in the universe. SPA re-centres the null on models close to the benchmark, making it strictly more powerful, and is the preferred modern default ([Hsu et al., J. Empirical Finance](https://www.sciencedirect.com/science/article/abs/pii/S0927539810000022); [Data Snooping & Market-Timing, SSRN 1343896](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=1343896)). Empirically, individual rules that look significant in isolation often **stop being significant** after RC/SPA correction — which is the whole point ([Re-Examining Technical Analysis, SSRN 685361](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=685361)).

**Minimum Backtest Length (MinBTL)** — a necessary (not sufficient) condition: the sample length required so that the expected max IS Sharpe among *N* trials stays at a target given zero OOS skill. Approximation: `MinBTL (years) ≲ 2·ln(N) / E[max SR]²`. If you only have **5 years of data, no more than ~45 independent configurations** can be tried before you are "almost guaranteed" to produce IS Sharpe 1.0 / OOS zero; after 7 configurations over 2 years, same outcome ([Pseudo-Mathematics](https://www.davidhbailey.com/dhbpapers/backtest-pseudo.pdf)). This is the argument for **capping the search budget** and logging every trial.

---

## 5. Overfitting diagnostics and robustness tests

**Parameter sensitivity / plateau analysis.** Sweep the parameter grid and plot the Sharpe surface. A **broad, contiguous plateau** (neighbours within ~10% of the best) is a real edge; an **isolated spike** surrounded by mediocre cells is noise — a peak reached by stacking favourable noise, not signal ([Robustness Sweeps](https://quanterlab.com/articles/foundations-robustness); [Structural/Plateau paper, ScienceDirect](https://www.sciencedirect.com/science/article/abs/pii/S095070512400265X)). **Select the centroid of the plateau, not its maximum, and prefer round numbers** (RSI 14, not RSI 13.7). Diagnostic: correlation of parameter values chosen per WF window — high drift = instability.

**Monte Carlo on trade order (bootstrap the equity curve).** Resample the OOS trade list (with replacement or as random permutations), 1,000–10,000 iterations, rebuild the equity curve each time. This separates *sequence luck* from *trade-quality edge* and yields a distribution of max drawdowns and terminal returns ([Monte Carlo guide](https://backtrex.com/en/blog/monte-carlo-simulation-trading); [AmiBroker MC](https://www.amibroker.com/guide/h_montecarlo.html)). Plan risk on the **95th-percentile drawdown**, not the backtest's single observed drawdown. A **DD95 / historical-DD ratio > 2** means the backtest materially understates real risk ([Monte Carlo guide](https://backtrex.com/en/blog/monte-carlo-simulation-trading)). Bootstrap the **Sharpe 95% CI** too: if its lower bound crosses zero, the result is not distinguishable from break-even ([TradingView MC](https://www.tradingview.com/chart/ES1!/3PJxeFok-Monte-Carlo-Simulation-and-Statistical-Significance/)).

**Monte Carlo on price/returns (regime / perturbation).** Block-bootstrap returns with block size ≈ holding period (~21 D1 bars) to preserve autocorrelation, or add noise to prices, and re-run the whole strategy. Shuffle/perturbation injection tests whether the edge survives small data changes — the standard view being that a real edge is insensitive to plausible perturbation while a curve-fit is not.

**Cost-sensitivity sweep.** Re-run at 1×, 1.5×, 2×, 3× modelled spread/commission/slippage. A strategy whose edge evaporates at 1.5× costs was never tradable. (Harvey–Liu–Zhu's "…and the Cross-Section of Expected Returns" makes the same point for factor research: t-stats must be roughly doubled once multiple testing is accounted for, and costs kill most published edges.)

**What robust vs. fragile looks like:**

| Signal | Robust | Fragile / overfit |
|---|---|---|
| Parameter surface | Broad contiguous plateau | Isolated spike |
| WF efficiency | > 0.7, stable | < 0.4, erratic |
| IS↔OOS rank corr | > 0.7 | ≤ 0 |
| PBO | < 0.25 | > 0.25 |
| DSR (with N declared) | ≥ 0.95 | < 0.90 |
| DD95 / observed DD | < 2 | > 2 |
| Sharpe CI lower bound | > 0 | crosses 0 |
| Cost sensitivity | survives 2× costs | dies at 1.5× |
| Parameter drift across folds | small | large |

---

## 6. Minimum evidence thresholds — proposed ACCEPTANCE GATES

All numbers below are **proposed defaults**, derived from the sample-size/t-stat logic (`t ≈ SR_annual · √years`, so `years ≈ (t/SR)²`; e.g. Sharpe 0.7 needs ~8 years for t=2) plus the practitioner literature. They are the thresholds CI should enforce; tune only with a written justification in the spec.

| # | Gate | Proposed default | Rationale |
|---|---|---|---|
| G1 | Independent OOS trades | **≥ 100** | Below ~30 no inference is possible; ≥100 gives usable power; independent (de-correlated, not overlapping) bets matter more than raw count ([How Many Trades](https://medium.com/@trading.dude/how-many-trades-are-enough-a-guide-to-statistical-significance-in-backtesting-093c2eac6f05)) |
| G2 | OOS history length | **≥ 5 years / ≥ 3 distinct vol/rate regimes** | ~250 bars/yr; `years ≈ (2/SR)²` needs ~8 yr for SR=0.7, ~4 yr for SR=1.0; regimes must be covered |
| G3 | OOS folds (WF/CPCV) | **≥ 6 WF folds; CPCV N≥8,k=2 (≥28 paths)** | K=4 → only 15 partitions, too few for stable PBO (use k≥6) ([CPCV pitfalls](https://arithmion.com/learn/en/validation-and-debunking/backtest-overfit-pbo)) |
| G4 | OOS Sharpe (annualised, net) | **> 0.5**, and **WF efficiency ≥ 0.7** | Positive and materially below IS to allow decay; efficiency < 0.4 = fragile ([5-Step](https://digitalninjasystems.wpcomstaging.com/2026/05/14/from-backtest-to-live-trading-a-5-step-validation-process)) |
| G5 | Sharpe 95% bootstrap CI lower bound | **> 0** | Positive performance robust to resampling ([TradingView MC](https://www.tradingview.com/chart/ES1!/3PJxeFok-Monte-Carlo-Simulation-and-Statistical-Significance/)) |
| G6 | Deflated Sharpe Ratio | **DSR ≥ 0.95**, with declared N | Honest Sharpe after multiple-testing + non-normality correction ([DSR](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)) |
| G7 | PBO (CPCV) | **< 0.25** (reject > 0.50 outright) | Standard rejection region ([PBO guide](https://thequanthackers.com/methodology/cpcv)) |
| G8 | White RC / Hansen SPA p-value | **SPA p < 0.05** vs. benchmark (buy-and-hold) | Joint test across the whole searched universe ([White 2000](https://users.ssc.wisc.edu/~behansen/718/White2000.pdf), [Hansen SPA](https://www.sciencedirect.com/science/article/abs/pii/S0927539810000022)) |
| G9 | Parameter surface | Best config's neighbours **within 10%**, plateau-wide profitable | Trade the plateau, not the spike ([Robustness](https://quanterlab.com/articles/foundations-robustness)) |
| G10 | Cost sensitivity | Positive expectancy at **2× modelled costs** | Margin of safety for slippage/spread widening |
| G11 | Drawdown realism | **DD95 ≤ 1.5× observed (or ≤ 2× hard cap)** | Plan sizing on DD95, not the backtest path ([MC guide](https://backtrex.com/en/blog/monte-carlo-simulation-trading)) |
| G12 | Search budget | **Tried-configs N ≤ MinBTL bound** for the sample length; else reject | `MinBTL ≲ 2·ln(N)/E[max SR]²` ([Pseudo-Math](https://www.davidhbailey.com/dhbpapers/backtest-pseudo.pdf)) |
| G13 | Paper-trade soak | **≥ 100 executed live-paper trades AND ≥ 3 months** | Trade count is the statistically defensible stopping rule, calendar is secondary ([Sonar Sciences](https://sonar-sci.com/research/fundamentals/how-long-should-you-paper-trade)) |

**How many trades to distinguish skill from luck.** The t-statistic of a Sharpe estimate is `t ≈ SR · √T` (T = number of return periods). To reach t ≈ 2 you need `T ≈ 4/SR²`: a monthly strategy with SR 0.5/month needs only ~16 months, but an annualised Sharpe of 0.7 estimated from yearly data needs ~8 years. Autocorrelation shrinks the effective T further (Lo, 2002, "The Statistics of Sharpe Ratios"), so FX daily returns that are serially correlated need *more* calendar time than the naive formula suggests. This is precisely why G1/G2/G4 are set where they are: a 3-month paper-trade producing 30 trades cannot statistically prove anything, but 100 executed trades across 3 months and multiple regimes can *confirm operational fidelity* even if it cannot prove durable alpha.

---

## 7. Forward / paper trading as validation

Paper trading answers a **narrow** question: does a research-coherent strategy keep behaving as expected when signals are generated and orders handled in a live-like process? It is a **forward-validation layer, not proof of durable profitability** ([Sonar Sciences](https://sonar-sci.com/research/fundamentals/how-long-should-you-paper-trade)).

**A few weeks of live-paper results prove almost nothing statistically.** Three months ≈ 60–90 trading days; to distinguish a 60% win rate from noise typically needs 500+ trades ([Backtest vs Forward](https://digitalninjasystems.wpcomstaging.com/2026/06/01/the-difference-between-backtesting-and-forward-testing-in-trading)). The correct discipline is therefore:

- **Stop on executed-trade count, not the calendar.** Predefine the rule (≥100 trades, ≥3 months) *before* observing results — discretionary stopping is itself a selection bias ([Sonar](https://sonar-sci.com/research/fundamentals/how-long-should-you-paper-trade)).
- **High-fidelity only:** same broker's live feed, real spread/commission, brokers' actual fills, explicit latency — ideal-fill paper trading "invalidates the entire forward test" ([Forward Testing guide](https://digitalninjasystems.wpcomstaging.com/2026/05/16/how-to-validate-backtest-results-with-forward-testing)).
- **Compare distributions, not point estimates:** win rate, avg win/loss, profit factor, MAE/MFE must fall inside the backtest's bootstrap 95% CI. Expect ≤5–10% divergence.
- **Shadow / live-small partial deployment:** after paper passes, deploy ≤ 10% of target capital, then ramp in stages (10% → 25% → 50% → 100%) with a **predetermined advance check** each stage (DD within 1.5× backtest, win rate within 5%, forward Sharpe ≥ 70% of backtest Sharpe). Failure pauses and returns to validation — it does not trigger re-optimisation, which would restart the whole process ([5-Step Validation](https://digitalninjasystems.wpcomstaging.com/2026/05/14/from-backtest-to-live-trading-a-5-step-validation-process)).

---

## 8. Metrics to report — and which ones mislead

**Report these (all OOS, net of costs, with confidence intervals):** annualised return, annualised vol, **Sharpe** (+ 95% bootstrap CI), **Sortino** (downside-adjusted), **Calmar** (return ÷ max DD), **profit factor**, **expectancy per trade**, average win/loss and win rate, **R-multiples**, **MAE/MFE** distributions, **time-in-market**, max drawdown (observed **and** DD95), trade count and trade frequency, exposure/concentration, and the **DSR** with its declared *N*.

| Metric | What it adds | How it misleads |
|---|---|---|
| Sharpe | Risk-adjusted return; the lingua franca | Assumes normal i.i.d. returns, ignores path/skew/fat tails; inflates with multiple testing |
| Sortino | Only punishes downside vol | Can look good while downside losses cluster |
| Calmar | Return per unit drawdown; intuitive to capital | Ignores return frequency; one lucky small DD inflates it |
| Profit factor | Gross win ÷ gross loss | Near-1.0 is fragile; needs many trades to stabilise |
| Expectancy | Avg R per trade — the actual edge unit | Meaningless without trade count |
| MAE/MFE | Whether stops/targets are placed realistically | — |
| R-multiples | Normalises across position sizes; comparable | — |
| Annualised return | Headline number everyone quotes | **Meaningless without drawdown and trade count** — the single most misleading metric |

The core discipline: **never report annualised return alone.** A 22% return at Sharpe 0.70 over 40 trades is a different (and far weaker) claim than 22% over 400 trades with a DD95 of 12%. The prior project's 22%-vs-0.70-Sharpe corner is exactly the kind of number that looks attractive until you attach trade count and drawdown to it.

---

## 9. Reviewer checklist (apply to every candidate strategy)

- [ ] **Declared search budget N** — total configurations tried across the whole project, reported and auditable.
- [ ] **Trades are purge/embargo-clean** — no training label overlaps a test window.
- [ ] **≥ 6 OOS folds** (WF) and/or **CPCV N≥8, k=2** with ≥28 paths reported.
- [ ] **≥ 100 independent OOS trades** and **≥ 5 years / ≥ 3 regimes** of OOS coverage.
- [ ] **OOS Sharpe > 0.5** and **WF efficiency ≥ 0.7**.
- [ ] **Sharpe 95% bootstrap CI excludes zero** (≥ 10,000 resamples, block size ≈ holding period).
- [ ] **DSR ≥ 0.95** against properly declared N, with skew/kurtosis and sample length supplied.
- [ ] **PBO < 0.25** from CPCV/CSCV.
- [ ] **White RC / Hansen SPA p < 0.05** against buy-and-hold over the whole searched universe.
- [ ] **Parameter plateau ≥ 10%-of-best contiguous region**; parameters taken from centroid, not peak.
- [ ] **Positive expectancy at 2× modelled costs.**
- [ ] **DD95 ≤ 1.5× observed max DD.**
- [ ] **Paper-trade gate met:** ≥100 executed trades AND ≥3 months at live spreads/fills, metrics inside bootstrap CIs.
- [ ] **No re-optimisation after seeing OOS or paper results** — any tweak restarts validation from step 1.

---

## 10. Implications for the build spec

The backtest engine and CI must implement validation as *infrastructure*, not as a research step a human remembers to do:

1. **CPCV harness** — `backtest/validation/` with purged + embargoed combinatorial splits (`n_groups≥8`, `k=2`, label_horizon = max holding period, embargo = 1–2%). Produce the full path distribution, not one curve. Reference implementations exist ([PurgedKFold](https://github.com/Furkan-rgb/PurgeEmbargoKFoldCV), [strategy-robustness-lab](https://github.com/FrancoisRost1/strategy-robustness-lab)).
2. **PBO + CSCV reporting** — compute PBO from the CPCV path matrix automatically; expose it as a first-class result field.
3. **Deflated Sharpe reporting** — `deflated_sharpe.py` requiring observed SR, N (from a project-level trial ledger), V[SR], n, skew, kurtosis ([David H. Bailey DSR PDF](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf)).
4. **Trial ledger** — every optimiser run/parameter set/config evaluated is appended to a persistent `trials.jsonl`. N for DSR and the MinBTL check is read from this ledger, not typed by hand. Without it, overfitting risk is unassessable.
5. **White RC / Hansen SPA module** — block/stationary bootstrap over the candidate universe vs. buy-and-hold; report p-values ([White 2000](https://users.ssc.wisc.edu/~behansen/718/White2000.pdf)).
6. **Monte Carlo module** — trade-order bootstrap (10,000 iterations) for Sharpe CI + DD95, block-bootstrap price perturbation, and cost-multiplier sweep (1×–3×). All run on **OOS trades only**.
7. **Parameter-surface tooling** — 2D/3D heatmaps with automatic plateau-vs-spike classification and centroid selection.
8. **Cost-sensitivity sweep** — regression-test positive expectancy at 2× costs.
9. **Acceptance-gate enforcement in CI** — a `validate_gates.py` that imports the §6 table and **fails the build / blocks deployment** if any gate fails. Gate definitions live in versioned config, not code.
10. **Automatic rejection** — a strategy that fails any gate cannot be promoted to `enabled: true` in live config; the gate table is the source of truth, and paper/live promotion is a state machine driven by the gate results.
11. **Machine-readable validation report** per strategy: JSON with every metric in §8, the gate pass/fail matrix, and the trial count — the artifact a reviewer signs off on.
12. **Re-validation trigger** — any parameter, universe, or cost-model change bumps the validation epoch and invalidates prior OOS/paper evidence.

**Bottom line for the spec:** treat the backtest number as a hypothesis, the corrected OOS evidence as the finding, and the gate table as the gate. No strategy ships on in-sample Sharpe, full stop.

---

### Sources

- Bailey, Borwein, López de Prado & Zhu — *Pseudo-Mathematics and Financial Charlatanism* / MinBTL: https://www.davidhbailey.com/dhbpapers/backtest-pseudo.pdf ; https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2308659
- Bailey & López de Prado — *The Deflated Sharpe Ratio*: https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf ; https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2460551
- Bailey et al. — *The Probability of Backtest Overfitting* (CSCV): https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253
- Bailey — *What to Look for in a Backtest* / *How to Spot Backtest Overfitting*: https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2308682 ; https://www.davidhbailey.com/dhbtalks/battle-quants.pdf
- López de Prado — *Advances in Financial Machine Learning*, ch. 7 & 12 (purged CV, embargo, CPCV): https://toc.uni.li/FLMF049641.pdf
- White (2000) — *A Reality Check for Data Snooping*: https://users.ssc.wisc.edu/~behansen/718/White2000.pdf
- Hansen (2005) SPA + Hsu et al. stepwise SPA: https://www.sciencedirect.com/science/article/abs/pii/S0927539810000022 ; https://papers.ssrn.com/sol3/papers.cfm?abstract_id=1343896
- CPCV / PBO practitioner guides: https://thequanthackers.com/methodology/cpcv ; https://algodrill.app/combinatorial-purged-cross-validation ; https://github.com/horatioh/ml4t_diagnostic/blob/main/docs/methods/cpcv.md
- Purged/embargoed K-fold implementation: https://github.com/Furkan-rgb/PurgeEmbargoKFoldCV/blob/main/README.md
- Parameter plateau / robustness: https://quanterlab.com/articles/foundations-robustness ; https://www.sciencedirect.com/science/article/abs/pii/S095070512400265X
- Monte Carlo trade-order & drawdown: https://backtrex.com/en/blog/monte-carlo-simulation-trading ; https://www.tradingview.com/chart/ES1!/3PJxeFok-Monte-Carlo-Simulation-and-Statistical-Significance/ ; https://www.amibroker.com/guide/h_montecarlo.html
- Trade count / statistical significance: https://medium.com/@trading.dude/how-many-trades-are-enough-a-guide-to-statistical-significance-in-backtesting-093c2eac6f05
- Paper-trading stopping rule (trade count vs calendar): https://sonar-sci.com/research/fundamentals/how-long-should-you-paper-trade
- Forward-testing & phased deployment: https://digitalninjasystems.wpcomstaging.com/2026/05/16/how-to-validate-backtest-results-with-forward-testing ; https://digitalninjasystems.wpcomstaging.com/2026/05/14/from-backtest-to-live-trading-a-5-step-validation-process
