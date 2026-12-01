# 03 — Risk & Capital-Preservation Mathematics

**Scope:** position sizing, risk of ruin, drawdown math, portfolio heat/correlation, leverage, stop placement, and concrete parameter defaults. This document is the *math* behind the seven v1 risk rules in `Trading_Bot/forex_bot_spec.md` §5, and it is explicit about where those defaults are naive.

**Conventions.** `equity` = account equity in account currency. `R` = the risk amount of one trade (1R = the money lost if the stop fills). Assumed retail account: **USD 10,000**, running on an ARM64 Oracle VPS against an MT5 demo (and IBKR later). Every number below is computed, not asserted; the formulas are given so the risk-manager can reproduce them.

Labels used throughout: **[DERIVED]** = follows from the stated formula; **[RULE OF THUMB]** = practitioner convention with a defensible basis but not mathematically forced; **[VERIFY]** = depends on broker/regulator and must be read from the live account.

---

## 1. Position-sizing methods

### 1.1 The universe of methods

| Method | Position size rule | FX-specific note |
|---|---|---|
| Fixed lot | constant `L` lots regardless of equity/volatility | naive; risk expands as equity shrinks |
| Fixed fractional (% risk) | risk `r%` of equity per trade; size = `r·E / SL_dist` | **default choice** |
| Volatility targeting / ATR | stop = `k·ATR`; then size = `r·E / (k·ATR)` | reduces to fixed-fractional in FX |
| Fixed ratio (Ralph Vince) | add size every `Δ` of profit | slower early, aggressive later |
| Kelly / fractional Kelly | size fraction `f*` of capital | strong theory, fragile inputs |

### 1.2 Fixed fractional — the workhorse **[DERIVED]**

```
lots = (equity × r%) / (SL_distance_in_pips × pip_value_per_lot)
```

Worked example, USD 10,000, `r = 1%` → risk budget = **$100**:

| Pair | pip value/lot | SL (pips) | lots | notional | effective leverage |
|---|---|---|---|---|---|
| EURUSD | $10 | 20 | 0.500 | ~50,000 | 5.0× |
| EURUSD | $10 | 30 | 0.333 | ~33,333 | 3.3× |
| EURUSD | $10 | 50 | 0.200 | ~20,000 | 2.0× |
| GBPJPY | ~$9.2 | 40 | 0.272 | ~27,200 | 2.7× |

Note the last column: a 1% risk budget produces **2–5× notional leverage even before the broker's cap**. This is the single most important fact for §5 — the leverage cap is *not* the binding constraint; the stop distance is.

### 1.3 Volatility targeting / ATR-based **[DERIVED]**

```
SL = k × ATR(period)        # typical k = 1.5–2.5
lots = (equity × r%) / (SL_pips × pip_value_per_lot)
```

| ATR (pips) | k | SL (pips) | lots at 1% risk |
|---|---|---|---|
| 15 | 1.5 | 22 | 0.444 |
| 25 | 1.5 | 38 | 0.267 |
| 40 | 2.0 | 80 | 0.125 |

**Key insight — the two converge.** In FX the lot size is *derived from the SL distance*, so "volatility targeting" and "fixed fractional" are the same arithmetic. The only difference is **what determines the stop**: a fixed-pip stop scales size inversely with pip value; an ATR stop first widens/narrows the stop to the regime, then sizes to a fixed risk. The ATR version is strictly better because it keeps **risk constant across volatility regimes** while a fixed-pip stop silently changes risk when volatility changes. What ATR-based sizing does *not* do is target a portfolio volatility — that would require sizing the *whole book* by recent portfolio σ, which is a v2 refinement.

### 1.4 Fixed ratio (Vince) **[DERIVED, but not recommended for v1]**

Size increases by one unit each time profit grows by `Δ = units × delta`:
```
next_delta = current_units × delta
```
It front-loads conservatism and back-loads aggression, which is the opposite of what a small, unproven retail account wants. Listed for completeness; **do not implement in v1**.

### 1.5 Kelly and fractional Kelly

For a binary win/loss with win probability `p` and payoff ratio `R = avgWin/avgLoss` **[DERIVED]**:

```
f* = p − (1−p)/R          (fraction of capital to risk — full Kelly)
```

Equivalent R-multiple forms: `f* = W − (1−W)/R`, and `f* = Expectancy / avgWin`.

| p (win rate) | R | full Kelly `f*` | half | quarter |
|---|---|---|---|---|
| 0.55 | 1.0 | 10.0% | 5.0% | 2.5% |
| 0.50 | 1.5 | 16.7% | 8.3% | 4.2% |
| 0.45 | 2.0 | 17.5% | 8.7% | 4.4% |
| 0.55 | 1.5 | 25.0% | 12.5% | 6.3% |

**Why full Kelly is dangerous for a single strategy with an estimated edge:**

1. **The log-growth curve is concave with a cliff.** Growth per trade is `g(f)=p·ln(1+fR)+(1−p)·ln(1−f)`. Betting **twice** Kelly returns growth to **zero** — maximum risk for no reward. Computed for p=0.55, R=1 (f*=0.10): f=0.20 → g ≈ −0.00014 ≈ 0 **[DERIVED]**. Overbetting is catastrophic; underbetting is merely suboptimal — a deeply asymmetric cost.
2. **The edge is estimated, not known.** Kelly is acutely sensitive to `p` and `R`. The relative error in the mean-return estimate is ≈ `1/(SR·√T)`; for a Sharpe-1 strategy over one year that is ~100% — your `f*` could easily be double the truth, landing you in the zero-growth zone.
3. **Expected drawdown at full Kelly is ~50%.** Simulations of a 5%-edge, full-Kelly book over a few hundred trades show **median max drawdown 50–60%** (expected, not worst-case) versus 20–30% at half Kelly.

**Defensible fraction:** **¼ to ½ Kelly**, and for a brand-new retail bot with <100 live trades, **≤¼ Kelly**. Fractional-Kelly growth retains `λ(2−λ)` of peak: half-Kelly ≈ **75%** of the growth rate (computed: 0.749) with roughly half the volatility; quarter-Kelly ≈ 44% of growth. **Crucially, adding those size*levels* are academic for retail FX sized off a stop** — a Kelly fraction of "16.7% of capital per trade" is not implementable meaningfully. Use Kelly only to *sanity-check* that your chosen `r%` is well inside `f*`, never as the sizing rule.

---

## 2. Risk of ruin and survival math

### 2.1 Two formulas

**(a) Vince / gambler's-ruin "advantage" form [DERIVED]** (equal, binary, 1R-loss bets):
```
edge = p·R − (1−p)
RoR  = ((1 − edge) / (1 + edge))^N        N = capital units = 1 / risk_fraction
```

**(b) Fixed-fractional form [DERIVED]** (the one to implement, because FX sizing is fixed-fractional):
```
r* = smallest root in (0,1) of:  p·r^(R+1) − r + (1−p) = 0      (for R=1: r* = (1−p)/p)
u  = number of 1R losses to reach the ruin threshold  =  ln(1 − X) / ln(1 − risk)
RoR = r*^u
```
where `X` is the drawdown fraction you define as ruin. Examples: p=0.50,R=1.5 → r*=0.7197; p=0.45,R=2 → r*=0.7134; p=0.55,R=1 → r*=0.8182.

**Important:** with fixed-fractional sizing the account **mathematically cannot reach exactly zero** (every loss is a fraction). So "ruin" must be defined as an **unrecoverable drawdown** (e.g. 30% or 50%), not as 0%. The 100%-wipe column is therefore uninformative; the tables below use **50% DD = ruin**.

### 2.2 Probability of hitting X% drawdown vs risk-per-trade

System: **50% win rate, 1.5R payoff** (edge +0.25R; full Kelly 16.7%). Values are probabilities of *ever* touching that drawdown **[DERIVED]**:

| risk/trade | 10% DD | 20% DD | 30% DD | 40% DD | 50% DD |
|---|---|---|---|---|---|
| 0.25% | 0.0% | 0.0% | 0.0% | 0.0% | 0.0% |
| 0.50% | 0.1% | 0.0% | 0.0% | 0.0% | 0.0% |
| 0.75% | 1.0% | 0.0% | 0.0% | 0.0% | 0.0% |
| **1.00%** | 3.2% | 0.1% | 0.0% | 0.0% | 0.0% |
| 1.50% | 10.1% | 0.8% | 0.0% | 0.0% | 0.0% |
| **2.00%** | 18.0% | 2.7% | 0.3% | 0.0% | 0.0% |
| 3.00% | 32.1% | 9.0% | 2.1% | 0.4% | 0.1% |
| **5.00%** | 50.9% | 23.9% | 10.2% | 3.8% | 1.2% |
| 10.00% | 72.0% | 49.8% | 32.9% | 20.3% | 11.5% |

Read the rows by eye: moving from 1% to 5% risk roughly **17×'s** the chance of a 20% drawdown; moving to 10% makes a 30% drawdown (32.9%) roughly as likely as not.

### 2.3 Why >2% risk-per-trade is generally reckless **[RULE OF THUMB, now quantified]**

Two independent forces:

- **Ruin escalates exponentially, not linearly.** `RoR = r*^u` with `u = ln(1−X)/ln(1−risk)`. Halving risk ≈ **doubling the exponent** `u`, which squares-down the survival probability. Units of 1R-loss to a 50% drawdown: **69 at 1% risk, 34 at 2%, 13.5 at 5%, 6.6 at 10%** **[DERIVED]**. With r*≈0.72, 69 units → ~1e-10; 13.5 units → ~1e-2.
- **Expectation of the worst streak.** `E[longest losing streak] ≈ ln(N)/ln(1/(1−p))`. For p=0.50 over 1,000 trades that is **10.0** consecutive losses; at p=0.45, **11.6**. A 10-loss streak at 2% risk is a **~18% drawdown**; at 5% risk, **~40%**.

The published-survey band where every serious text (Vince, Tharp, Brown) converges is **0.5–1.5% per trade**; above **2%** the survival math starts to depend on the edge estimate being *right*, which it never reliably is.

### 2.4 Win rate × payoff interaction

Break-even win rate = `1/(1+R)`. At R=1 you need >50%; at R=2, >33.3%; at R=3, >25%. Edge = `p·R −(1−p)`. A **zero/negative edge makes RoR = 100%** regardless of sizing — no money-management rescues a losing system. Verify edge first; size second.

---

## 3. Drawdown mathematics

### 3.1 Recovery asymmetry **[DERIVED]**

`required_gain = DD/(1−DD)`, i.e. `= 1/(1−DD) − 1`:

| DD | gain to recover |
|---|---|
| 10% | +11.1% |
| 20% | +25.0% |
| 30% | +42.9% |
| 40% | +66.7% |
| **50%** | **+100%** |
| 70% | +233% |
| 80% | +400% |
| 90% | +900% |

This is why the *defensive* objective dominates: capital lost to a deep DD must be re-earned at a strictly higher rate.

### 3.2 Max drawdown grows with time and trade count **[DERIVED]**

The realized max drawdown is the *minimum of a running process*, so its expected magnitude is non-decreasing in the number of observations. For a profitable strategy the expected max DD grows **roughly with the logarithm of the number of periods**; for a zero-drift process, closer to the **square root** — much faster. Empirically (55% WR, 1.5R, 1% risk) the practitioner tables put expected MDD at ~6–8% over 100 trades, ~10–14% over 500, ~12–18% over 1,000, ~15–22% over 5,000. **A backtest's MDD is a lower bound on lifetime MDD** — the live account will eventually exceed it.

### 3.3 What drawdown is survivable

- **Financially:** the kill-switch must trip *before* the recovery curve turns convex. A 30% DD needs +43% — already painful but recoverable. A **50% DD needs +100%** and destroys most retail accounts.
- **Psychologically [RULE OF THUMB]:** published research and practitioner surveys put the tolerable band at **10–20%**; professional desks target 10–15%. Add margin for stress: a bot's *design* drawdown should be **≤20%**, with a hard halt well before that.

---

## 4. Portfolio heat and correlation

### 4.1 Why per-trade risk is insufficient

Per-trade risk caps each *position*; it says nothing about how positions **add up**. Long EURUSD + long GBPUSD + long AUDUSD are three "independent" 1% risks to a naive risk-manager and **one ~3% short-USD bet** in reality. Simultaneous correlated losses fail together, and the daily-loss limit trips on the sum, not the per-trade number.

### 4.2 Effective portfolio risk from correlations **[DERIVED]**

If positions have risk contributions `R_i` (in equity-%) and pairwise return correlation `ρ_ij`, the combined adverse move has standard deviation:

```
σ_portfolio = sqrt( Σ_i R_i² + 2·Σ_{i<j} ρ_ij·R_i·R_j )
```

For `n` equal 1% risks:

| Book | naive sum | effective (1σ) | ratio |
|---|---|---|---|
| 3 independent (ρ=0) | 3.0% | 1.73% | 0.58× |
| 3 short-USD cluster (ρ=0.8) | 3.0% | 2.79% | 0.93× |
| 5 positions avg ρ=0.6 | 5.0% | 4.12% | 0.82× |
| 2 identical bets (ρ=1.0) | 2.0% | 2.00% | 1.00× |

**Interpretation:** diversification *understates* nothing when positions are uncorrelated, but a correlated cluster collapses toward the naive sum. `Max total open risk` **must** be measured on the *correlated* book, not the arithmetic sum. **[VERIFY]** real ρ from a rolling window (60–120 bars of returns); published EURUSD–USDCHF ρ ≈ −0.9 to −1.0, EURUSD–GBPUSD ρ ≈ +0.85 to +0.95, and the USD factor dominates the majors.

### 4.3 Correlation-clustering rules a bot can implement

Simple, deterministic, auditable — no ML:

1. **Currency net exposure.** Decompose every pair into its two legs and sum signed notional per currency. If net |USD| exposure exceeds `K × equity`, reject/shrink. This alone kills the "long EURUSD + long GBPUSD + long AUDUSD" trap even with a broken correlation matrix.
2. **Cluster cap.** Compute rolling ρ over a lookback; union-find pairs with ρ ≥ 0.7 into clusters; cap **aggregate risk per cluster** (e.g. ≤ 1.5× single-trade risk). This is the "one big short-USD bet" guard.
3. **Direction check on negatives.** ρ ≤ −0.7 with *opposite* directions = same bet; treat as one cluster.
4. **Stale-correlation fallback.** If the lookback has too few bars, fall back to a static table (majors grouped by USD side) so the guard never silently disables.
5. **Haircut sizing, don't just veto.** Shrinking the new position by `1/√(cluster_members)` is friendlier than a hard reject and keeps the bot trading.

---

## 5. Leverage — the trap

### 5.1 Retail leverage caps by jurisdiction **[VERIFY]**

| Regulator / region | Majors | Minors | Gold/indices | Crypto |
|---|---|---|---|---|
| **ESMA / EU** (Aug-2018 decision) | 30:1 | 20:1 | 20:1 / 10:1 | 2:1 |
| **FCA (UK)** (PS19/18) | 30:1 | 20:1 | 20:1 / 10:1 | 2:1 |
| **ASIC (AU)** | 30:1 | 20:1 | 20:1 | 2:1 |
| **US (NFA 2-43b)** | 50:1 | 20:1 | — | — |
| **New Zealand (FMA)** | **no cap enforced in practice; brokers commonly offer up to 500:1** (FMA has *proposed* ESMA-style 30:1/20:1 — not yet in force as of this writing) | | | |

So an NZ-based trader (or one using an offshore entity in Seychelles/Belize/Vanuatu) can obtain **500:1 or "unlimited"** leverage that a London or Sydney counterpart cannot legally get. **This is not an advantage.** [DERIVED/observed] Under ESMA rules a 1-lot EURUSD position needs ~3.3% margin and stop-out at 50% of required margin; under 500:1 it needs ~0.2% margin, so the *margin* constraint becomes irrelevant and the *stop-out* fires from a tiny adverse move.

### 5.2 Notional leverage vs effective risk leverage **[DERIVED]**

- **Notional leverage** = position notional / equity (a 0.333-lot EURUSD at $10k = 3.3×).
- **Effective risk leverage** = (money lost if SL fills) / equity = your risk-per-trade. A 3.3× notional position with a 30-pip SL risks **1%** — the notional number is irrelevant to survival.

The bot must govern **effective risk leverage** (= `r%`, plus portfolio heat), and treat available notional leverage as a **free parameter that must never be consumed**. High available leverage is a trap precisely because it lets a *bug* (wrong pip value, missing SL, sizing unit error) convert into a catastrophic loss before the margin call ever intervenes. Cap margin usage well below the regulator's limit.

### 5.3 Margin-call / stop-out mechanics — MT5 vs IBKR **[VERIFY]**

**MT5 (retail CFD):** the broker blocks margin at open and recomputes **margin level = equity / used margin × 100** on every tick. Two thresholds:
- **Margin call** (warning, e.g. 100%): no new positions.
- **Stop-out** (forced close, typically **50%** under ESMA/FCA; offshore accounts often 20–30%; US NFA accounts use a 100% regime but with far lower leverage).

Closing priority is broker-specific — **largest-loss-first, FIFO, or hybrid** — so the algorithm may close a position a human would keep. On a $10k account at 1:30, a 1-lot EURUSD starts at ~300% margin level and only stop-outs around 880 pips against you — *your SL, not the broker, must be the binding exit*.

**IBKR (margin/Reg T vs Portfolio Margin):** IBKR is a **securities** broker for spot FX access. Reg T is **rules-based** (25% intraday → 4:1, 50% overnight → 2:1, plus a Special Memorandum Account). **Portfolio Margin** is **risk-based** (SPAN-like scenario analysis): lower margin for hedged/diversified books, higher for concentrated ones. IBKR **does not make margin calls — it liquidates in real time** on a deficiency. For a bot this matters twice: (a) a single correlated book can be liquidated *without warning*, and (b) Portfolio Margin's risk-based requirement changes as correlations change, so margin can *rise* into a crisis. **Conclusion:** neither platform's stop-out is a risk plan; both must be subordinate to the bot's own SL and kill-switch. **[RULE OF THUMB]** keep margin usage ≤ 20–30% of equity so the broker's exit never becomes the binding one.

---

## 6. Stop placement

| Method | Pro | Con |
|---|---|---|
| Fixed-pip | simple, comparable across trades | ignores regime; too tight in high-vol, too wide in low-vol |
| **ATR-based** | adapts to volatility, keeps R constant | needs ATR period/k tuned; lags regime change |
| Structure-based (swing/S-R) | logically tied to invalidation; best evidence of "wrong" | irregular distance → irregular size; hard to automate robustly |

**The core tradeoff [DERIVED].** Wider stop ⇒ smaller size for constant risk ⇒ fewer whipsaw exits but slower, more capital-efficient-in-R moves; tighter stop ⇒ larger size ⇒ more whipsaw. Since **expected R is roughly invariant to stop distance for a given strategy edge**, the choice is about *survival under noise*, and whipsaw is a real cost. Prefer **stop = max(structure level, 1.5×ATR)** so noise can't knock you out.

**Spread and effective stop.** The stop fills at the *other* side of the spread:
```
effective_SL = nominal_SL − spread
```
A 5-pip stop with a 1.5-pip spread has a real risk distance of ~3.5 pips, and its **cost as a fraction of R is spread/SL = 30%** of your risk budget paid as friction. **Rules:** require `SL ≥ ~4–5× spread`, reject if `spread > k × 20-bar-median spread` (the v1 spread-sanity rule), and always size off the *spread-adjusted* distance.

---

## 7. Concrete recommended defaults for the new bot

| Parameter | Default | Reasoning |
|---|---|---|
| **risk_per_trade_pct** | **0.5%** (range 0.25–1.0) | At 1% a 30% DD has ~0% ruin risk in the model; 0.5% buys margin for the *model being wrong* (fat tails, correlation, edge decay). Conservative default costs some expected return — see note. |
| **max_total_open_risk_pct** (portfolio heat) | **3%** naive-sum cap, **2% cluster-adjusted** | Naive cap alone is naive (§4); enforce on the correlated book, cap per currency-net-exposure and per cluster. |
| **daily_loss_limit_pct** | **2.5%** (≈ 5 losing trades at 0.5%) | Stops a bad day from compounding; must be checked on *closed* equity plus a floating-equity guard. |
| **max_drawdown_pct (halt)** | **15%** soft (halve size), **20%** hard halt + optional flatten | 20% needs only +25% to recover; 50% needs +100% — the hard line sits far below unrecoverable territory. |
| **max margin usage** | **≤ 25% of equity** | Keeps the broker's stop-out strictly subordinate to the bot's SL. |
| **min SL distance** | **≥ 5× current spread, ≥ 1.5×ATR** | Spread must be < ~20% of R; ATR floor prevents crude fixed-pip stops in high volatility. |
| **sizing rule** | fixed-fractional on **ATR-based** stop | Risk constant across regimes; lot derived from SL distance (converges, §1.3). |
| **Kelly usage** | sanity-check only, cap `r% ≤ 0.25 × f*` | Full Kelly ≈ 50% expected DD; ¼-Kelly is the defensible bound for an unproven edge. |
| **max_positions_total / per symbol** | **6 / 1** | With 0.5% risk and a 3% heat cap, the position count is effectively bounded anyway; 1 per symbol avoids self-correlation and FIFO/lot-management headaches. |
| **correlation lookback** | 90 bars of returns, cluster threshold ρ ≥ 0.7 | Long enough to be stable, short enough to adapt; static table fallback. |

**Where the conservative default costs expected return (be honest):** halving risk from 1% to 0.5% removes ~76% of the squares'-worth of growth taken *directly* at the individual-trade level is small (growth is ≈ linear in `r` near zero, so it roughly halves per-trade growth *if* the strategy is truly at 1% optimal) — but it **superlinearly** cuts deep-drawdown probability. Fractional Kelly quantifies the tradeoff: half-Kelly keeps ~75% of the growth with ~half the volatility. For a first live deployment on modest capital, **paying ~25% of theoretical growth to cut the probability of an unrecoverable drawdown by an order of magnitude is the correct trade.** Note the v1 spec's `risk_per_trade_pct: 0.5` and `max_total_open_risk_pct: 5` — the 0.5% is already sound; **the 5% total-open-risk default is too loose** (it implies a 10-trade correlated cluster, and a 5% heat cap at high correlation can approach a 5% single-move loss, i.e. ~a third of the 15% soft halt in one bad cluster). Tighten to **3% naive / 2% cluster-adjusted**.

### Naive v1 defaults, and the fix

| v1 rule | Naive because | Fix |
|---|---|---|
| Max risk per trade % | assumes every trade risks exactly `r%`; gaps/slippage exceed it | size off spread-adjusted SL; add a slippage buffer; re-check realised R |
| Max total open risk | arithmetic sum ignores correlation (§4) | currency-net + cluster-adjusted heat |
| Daily loss limit | checked on closed P&L only | include floating equity; block re-entry after trip |
| Max drawdown halt | single hard number, no graduated response | graduated: soft at 15% (halve size), hard at 20% |
| Position caps | count alone doesn't bound risk | tie to heat, not count |
| Spread sanity | binary reject | also fold spread into sizing/stop distance |

### Required risk-manager behaviours (build-spec implications)

1. **SL is mandatory and validated** — reject any order without one, and reject if `SL < 5× spread` or `SL < 1.5×ATR`.
2. **Sizing is a pure function** `(equity, r%, SL_pips, pip_value) → lots`, unit-tested against the tables in §1.2, rounding **down** to the lot step.
3. **Heat is computed on the correlated book** (currency-net + cluster), not the arithmetic sum, before any order is approved.
4. **Kill-switch is graduated** (halve → halt → optional flatten) and trip state is persisted in the state store, surviving restarts.
5. **Margin usage is monitored every tick**; the bot must halt new entries well before the broker's margin-call level, never relying on stop-out.
6. **Every risk decision is logged** with inputs and the formula output (audit + backtest parity), including *rejections*.
7. **Sizing scales down after drawdown**, not just halts — a recovery-mode multiplier (e.g. 0.5×) while the equity curve is below its prior peak.

---

## Sources

- ESMA leverage caps / 2018 decision; FCA PS19/18 alignment — `esma.europa.eu`, `fca.org.uk`, `fx-brokers.eu/blog/esma-leverage-cap-2018-retrospective-8-year-data`
- US NFA Rule 2-43b 50:1 / 20:1 — `journalplus.co/regulations/forex-regulations-usa`
- NZ high leverage (up to 500:1) and proposed FMA 30:1 — `nzherald.co.nz`, `tradingpedia.com/new-zealand/`, `fx-list.com/high-leverage-brokers-new-zealand`
- Kelly, fractional Kelly, estimation error, drawdown law `P(x)=x^((2−λ)/λ)` — `quantrading.space/post.php?slug=kelly-criterion-position-sizing`, `ml4trading.io`, `forexexperts.com`, `quanttraderjournal.com`
- Risk of ruin (Vince advantage / fixed-fractional root) — `marketsbench.com/calculators/risk-of-ruin-calculator`, `investingoal.com/calculators/risk-of-ruin/`, `trading.glass/.../risk-of-ruin`
- Max drawdown growth with horizon (Magdon-Ismail et al. 2004) — `quantrading.space/post.php?slug=maximum-drawdown-explained`, `pomegra.io`, `quantengines.com/blog/drawdown-management-guide`
- FX correlations / USD factor — `forex.com/en/news-and-analysis/currency-pair-correlation`, `investopedia.com/trading/using-currency-correlations-advantage`, `mql5.com/en/articles/18052`
- MT5 margin-call / stop-out mechanics — `mql5.com/en/book/automation/account/account_margin`, `forex-basics.com/risk/margin-call-deep-mechanics/`, `babypips.com`
- IBKR Reg T vs Portfolio Margin, real-time liquidation — `interactivebrokers.com/en/trading/marginRequirements/marginPortfolio.php`, `interactivebrokers.com/campus/glossary-terms/reg-t-margin`
