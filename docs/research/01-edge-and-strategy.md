# 01 — Edge and Strategy Economics: What Actually Produces Positive Expectancy (Net of Costs) in Retail FX

**Status:** Research note feeding the build specification.
**Scope:** The *economics of edge* — which documented FX anomalies are plausibly harvestable by a retail bot, what they earn net of realistic costs, and what this imposes on the design. Architecture/module contracts are covered in `forex_bot_spec.md` and are deliberately **not** repeated here.
**Author stance:** Brutally honest. Where the evidence is contested or I am uncertain, it is flagged. Where a number is an estimate rather than a published figure, it is labelled *(estimate)*.

---

## Executive summary

1. **The academic FX factor zoo is real but thin, and most of it is a *diversified-portfolio* edge, not a single-pair edge.** Three premia recur across decades of peer-reviewed work: **carry** (interest-rate differential), **momentum/trend** (time-series and cross-sectional), and **value** (PPP/REER). Mean reversion, intraday seasonality and calendar effects are documented but much weaker and/or dominated by trading costs at retail scale.
2. **Gross Sharpe ratios of 0.4–0.8 per strategy are the honest starting point** — and these are *gross of transaction costs, gross of fees, and measured on broad baskets*, not one pair on one broker feed. Transaction costs are described in the literature as "first-order" and leave several popular strategies unprofitable once realistic spreads/frequency are applied.
3. **Retail costs are a structural tax that the academic literature understates.** A raw-spread account is roughly 0.1–0.3 pip EUR/USD spread plus ~$7/lot round-turn commission (≈1–1.5 pips all-in); a standard account is ~1 pip spread, no commission. A strategy whose gross edge is measured in fractions of a pip per trade is dead before it launches.
4. **Trend following is the most defensible primary edge for a retail bot** because it is the most robust out-of-sample (137 years of evidence), *low win rate / high payoff*, survives costs at D1/H4, and has crash-hedging behaviour. It is also emotionally hard to run — which is precisely why it still works.
5. **Carry is real but has a fat left tail** (negative skewness, "up by the stairs, down by the elevator"). It cannot be run naked by a retail bot without crash/regime guardrails.
6. **Value and momentum are negatively correlated (~−0.5), and combining them is the single most reliable way to lift portfolio Sharpe.** Running *several weakly-correlated strategies/pairs* beats optimising one.
7. **Timeframe:** M15/H1 is the economically sensible floor for a cost-aware retail bot; H4/D1 is where trend following's signal-to-noise and cost ratio is best. Sub-M15 "scalping" is a negative-expectancy trap at retail spreads.
8. **The base rate is brutal:** across regulated-broker disclosures and academic transaction datasets, 71–89% of retail accounts lose money over ordinary windows, and long-horizon studies put consistent winners at roughly **10–16%** at best. The bot's job is to be a disciplined, low-cost, diversified trend/carry harvester — not to beat the market.

---

## 1. Documented anomalies / factor premia in FX

### 1.1 Time-series momentum / trend following — *evidence quality: STRONG*
The single best-evidenced FX edge. Moskowitz, Ooi & Pedersen (2012) document that a security's own past 12-month return positively predicts its future return across ~58 futures/forward markets including currencies, and that a diversified time-series-momentum (TSMOM) portfolio delivered a Sharpe ratio **greater than 1** (roughly 2.5× the equity market's) over 1985–2009. Crucially, the effect survives out of sample for individual markets: Hurst, Ooi & Pedersen (2017) extend the test back to **1880** and find trend following profitable in **every decade**, with an **average gross Sharpe ratio of ≈0.4 across 67 markets**, and profitable in 8 of the 10 largest crisis periods.
Sources: [Moskowitz, Ooi & Pedersen, JFE 2012 (PDF)](https://w4.stern.nyu.edu/facdir/lpederse/papers/TimeSeriesMomentum.pdf); [Hurst, Ooi & Pedersen, JPM 2017](https://www.aqr.com/Insights/Research/Journal-Article/A-Century-of-Evidence-on-Trend-Following-Investing); [SSRN abstract](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2993026).

*Contested:* Huang et al. (2020) report a **lack of statistical evidence** for TSMOM in some replicated samples, and factor returns generally shrink out of sample (see §1.7). Trend is not a licence to print money; it is a small, persistent, time-varying premium.
Source: [Huang et al. via Sciencedirect replication note](https://www.sciencedirect.com/science/article/pii/S1057521922002058).

### 1.2 Carry (interest-rate differential / UIP violation) — *evidence quality: STRONG (premium), STRONG (crash risk)*
Going long high-yielding and short low-yielding currencies earns a positive average excess return because uncovered interest parity fails. Lustig, Roussanov & Verdelhan document a high-minus-low (HML) carry trade with Sharpe ratios around **0.3–0.5** for developed-currency baskets, rising toward **0.77–0.83** in later all-currency samples; the Lustig–Stathopoulos–Verdelhan (AER 2019) T-bill-implemented long-short carry return averaged **2.66% p.a., Sharpe 0.36** over 1975–2015. A **"dollar carry"** (short USD vs. a broad basket when foreign rates exceed US rates) produced Sharpe ratios **above 0.50** and was largely uncorrelated with both HML carry and equities.
Sources: [Lustig, Roussanov & Verdelhan, JFE 2014 (PDF)](https://web.mit.edu/adrienv/www/LRV_JFE_2014.pdf); [Lustig, Stathopoulos & Verdelhan, AER 2019](https://www.aeaweb.org/articles?id=10.1257%2Faer.20180098).

The critical caveat is **crash risk**: Brunnermeier, Nagel & Pedersen (2008) show carry returns are **negatively skewed with fat tails** — "profitable on average, but has crash risk." High rate differentials predict *more* negative skewness, and carry unwinds cluster when funding liquidity dries up.
Source: [Brunnermeier, Nagel & Pedersen, NBER w14473](https://www.nber.org/papers/w14473).

### 1.3 Value (PPP / REER reversion) — *evidence quality: MODERATE, contested in currencies*
Currency "value" (buy cheap, sell expensive on a real-exchange-rate or 5-year-reversal measure) is part of the Asness, Moskowitz & Pedersen (2013) "Value and Momentum Everywhere" framework, which finds a value premium across eight asset classes including currencies. But currency value is **slow and unreliable**: half-life of reversion is typically **3–5 years**, meaning a bot will be early and wrong for a long time.
Sources: [Asness, Moskowitz & Pedersen 2013 summary](https://tryvantage.co/insights/paper-trail-asness-moskowitz-pedersen-2013); [FX value overview](https://quantmemo.com/strategies/fx-value-ppp).

*Contested:* A "Currency Value" SSRN paper finds the opposite of the naive intuition — low-valuation currencies actually predict *relative depreciation*, and the high returns attributed to "value" are really the **carry component**. Barroso & Santa-Clara found insignificant value results using real exchange rates. Treat value as a **diversifier / counterweight to momentum**, not as a standalone retail edge.
Source: [Currency Value (SSRN 2492082)](https://doi.org/10.2139/ssrn.2492082).

### 1.4 Cross-sectional currency momentum — *evidence quality: MODERATE–STRONG gross, WEAK net for retail*
Menkhoff, Sarno, Schrimpf & Schmeling (2012) find a cross-sectional spread of **up to ~10% p.a.** between past winner and loser currencies across up to 48 currencies (1976–2010). But it is **highly turnover-sensitive**: applying the full quoted bid-ask spread cuts the best strategy from ~10% to ~**4% p.a.** and wipes out most variants; two-thirds of turnover and the winners/losers themselves carry above-average spreads. The authors stress "effective limits to arbitrage that prevent momentum returns from being easily exploitable."
Sources: [Menkhoff et al., JFE 2012 (BIS WP)](https://www.bis.org/publications/working-paper-366-currency-momentum-strategies.pdf); [CEPR abstract](https://cepr.org/publications/dp8747).

### 1.5 Mean reversion / short-term reversal — *evidence quality: WEAK for FX retail*
Short-term reversal is well documented in equities and is driven substantially by **bid-ask bounce** and non-fundamental microstructure, not a tradable signal. There is a documented **weekend-overreaction reversal** in spot FX (a calendar effect), but the effect sizes are small relative to retail costs.
Sources: [Weekend overreaction in spot FX (JIMF)](https://www.sciencedirect.com/science/article/abs/pii/S1042444X16300998); [NY Fed, Decomposing Short-Term Return Reversal](https://www.newyorkfed.org/medialibrary/media/research/staff_reports/sr513.html). *Assessment: not a sound basis for a retail bot on its own.*

### 1.6 Seasonality and time-of-day / session effects — *evidence quality: MODERATE (existence), WEAK (harvestability net of cost)*
Intraday seasonality in **volatility, volume and spreads** is robust: activity and volatility peak during the London morning and the **London–NY overlap**, with troughs at the Tokyo and London lunch hours and around 21–22 GMT.
Source: [Ito & Hashimoto, "Intraday seasonality in activities of the foreign exchange markets" (JIMF/NBER w12413)](https://www.nber.org/system/files/working_papers/w12413/w12413.pdf).
But **higher volatility ≠ harvestable directional alpha**, and spreads are *narrowest* exactly when everyone is watching — so session-conditioned strategies mostly help by *avoiding* thin/liquidity-dead conditions (a cost filter), not by generating directional edge. **End-of-month flow (WMR 4 p.m. London rebalancing)** models were historically profitable but practitioners now describe them as substantially **decayed/arbitraged** ("RIP Month End Models").
Source: [Spectra Markets, RIP Month End Models](https://www.spectramarkets.com/amfx/rip-month-end-models/).

### 1.7 Net-of-cost reality: the factor premium shrinks and sometimes vanishes
- **Costs are first-order.** CEPR DP19037 finds proportional quoted-spread costs are small but volume/price-impact costs "quickly erode returns, leaving many popular strategies unprofitable." Trade-size and rebalancing frequency matter enormously.
  Sources: [CEPR DP19037](https://cepr.org/publications/dp19037); [Alpha Architect summary](https://alphaarchitect.com/fx-markets/).
- **Turnover is the enemy.** Post-cost FX momentum returns *rise* as the look-back is lengthened toward ~6 months — i.e. **faster strategies are too costly to trade net.**
  Source: [Retaining alpha: trade size & rebalancing frequency in FX (JIMF)](https://www.sciencedirect.com/science/article/abs/pii/S1386418120300148).
- **Out-of-sample decay is real.** AQR's "How Do Factor Premia Vary Over Time?" finds a **~30% drop in premia out of sample** and additional post-publication decay; currency momentum alpha in particular is reported as deteriorating out of sample.
  Sources: [AQR — How Do Factor Premia Vary Over Time](https://www.aqr.com/Insights/Research/Journal-Article/How-Do-Factor-Premia-Vary-Over-Time-A-Century-of-Evidence); [Quantpedia — Currency Momentum Factor](https://quantpedia.com/strategies/currency-momentum-factor).

---

## 2. Realistic net-of-cost performance expectations

The table below gives **honest ranges** a competent retail bot might achieve, at ~10% annualised volatility and with retail costs. All figures are **estimates** synthesised from the cited gross statistics, the documented cost drags, and professional-index reality (the SG CTA Index has run a Sharpe of ≈**0.56** since 2000, and the SG Trend Index's recent rolling annualised return has been well under 5% — professional CTAs are *not* printing 20%/yr).
Sources: [CFM on SG CTA Index Sharpe](https://www.cfm.com/is-trend-really-having-a-bad-year/); [SG Trend Indicator](https://wholesale.banking.societegenerale.com/fileadmin/indices_feeds/ti_screen/index.html).

| Approach | Gross Sharpe | **Net Sharpe (est.)** | **Annualised return @10% vol (est.)** | Win rate (est.) | Max DD (est.) | Trade freq |
|---|---|---|---|---|---|---|
| **Trend following** (diversified, multi-pair, H4/D1) | 0.4–0.9 | **0.3–0.6** | **3–8%** | 35–45% | 15–30% | few–several per month |
| **Carry** (monthly rebalance, basket) | 0.3–0.6 | **0.2–0.45** | **2–6%** | 55–65% | 20–40% | ~monthly |
| **Value / PPP** | 0.3–0.7 (slow) | **0.15–0.4** | **1–4%** | 50–60% | 15–30% | ~quarterly |
| **Cross-sectional momentum** | 0.4–0.8 | **0.2–0.5** | **2–6%** | 45–55% | 20–35% | monthly |
| **Single-pair indicator crossover** (e.g. MA on EURUSD) | ~0–0.3 | **≤0** | **≈0 or negative** | 40–55% | 20–40% | varies |
| **Sub-hour scalping** (< M15) | any | **negative** | **negative** | ~50% | blow-up risk | high |

**Key honesty points:**
- **A net Sharpe of 0.3–0.5 is a good outcome for a retail bot.** It means roughly a 3–7% annualised return at modest volatility, with real drawdowns — not the "5–10% per month" that marketing implies.
- **Win rate tells you almost nothing**; expectancy = (win% × avg win) − (loss% × avg loss). Trend following can be profitable at a **sub-40% win rate**.
- The base rate: 71% average retail loss rate across 49 EU/FCA-regulated brokers; 74–89% in national regulator studies. The best long-horizon academic study (Hayley & Marsh, 95,617 retail FX traders, 2010–2012) found only **9.77–16.08%** finished with positive cumulative P&L.
  Sources: [BrokerRank loss-rate compilation](https://brokerrank.net/research/retail-loss-rates); [The Life and Death of a Retail Forex Account](https://forexdetox.substack.com/p/the-life-and-death-of-a-retail-forex); [Is Forex Trading Profitable?](https://globalbrokerindex.com/is-forex-trading-profitable).

---

## 3. Payoff-structure characteristics (and why they matter for survivability)

| | **Trend following** | **Mean reversion / carry** |
|---|---|---|
| Win rate | Low (35–45%) | High (60–80%) |
| Payoff skew | **Positive** (few large winners) | **Negative** (small wins, fat left tail) |
| Losing streaks | Frequent, small | Rare, catastrophic |
| Psychology | Painful — long flat/bleed periods | Seductive — smooth, then a cliff |
| Regime that kills it | Range-bound chop, violent trend reversals | Sustained trends, liquidity shocks |
| Cost profile | Low turnover at H4/D1 | Often high turnover; carry is cheap |

**Why this matters for the bot:** Trend following's *positive* skew means a bot can survive a string of losses without ruin — the risk manager's job is trivial. Carry's *negative* skew means the bot can look brilliant for months and then lose a year's profit in days (Brunnermeier et al.); a **mandatory stop / crash guard is non-negotiable**. For **user tolerance**, be explicit: a trend bot will have losing weeks and a car
ry bot will have a smooth curve punctuated by a scary drawdown. Also note the **disposition effect** — retail traders systematically cut winners and hold losers (1M+ trades studied), destroying a trend edge if they intervene. **The bot must be allowed to run; hands-off is a feature.**
Source: [Han & Preda 2025 / disposition-effect datasets reviewed](https://forexdetox.substack.com/p/the-life-and-death-of-a-retail-forex).

---

## 4. Volatility regime and market-structure filtering

**When each works / fails:**
- **Trend following:** works in *trending, higher-volatility* regimes; bleeds in range-bound chop and suffers at sharp trend reversals (e.g. March 2009). It performs best when volatility is high and cross-market correlations are low.
- **Carry:** works in calm, risk-on regimes; fails violently in liquidity/risk-off shocks (2008, Aug 2015, Mar 2020).
- **Mean reversion/grid:** works in ranges; fatal in sustained trends.

**Do regime filters add net value?**
- **Volatility *scaling* (position sizing by inverse volatility) is the best-supported overlay.** Moreira & Muir (2017) show volatility-managed portfolios substantially raise Sharpe ratios **including for the currency carry trade**. (Note: Harvey et al. find vol-scaling helps risk assets much more than currencies/commodities specifically — so treat the benefit as *moderate* for a pure-FX book, and the main value as **drawdown control**, not Sharpe uplift.)
  Sources: [Moreira & Muir, NBER w22208](https://www.nber.org/papers/w22208); [Harvey et al., "The Impact of Volatility Targeting"](https://people.duke.edu/~charvey/Research/Published_Papers/P135_The_impact_of.pdf).
- **Hard regime switches (e.g. "only trend when ADX > X")** are widely used but weakly evidenced; they are prone to overfitting and can themselves add turnover cost. The defensible version is a **risk throttle** (reduce/zero exposure in extreme vol or after a trend-reversal event), not a discretionary on/off switch.

**Assessment:** A **volatility-target position sizer + a drawdown kill-switch** are well-justified. Aggressive, parameterised regime-timing filters are *not* — flag them as opt-in and unproven.

---

## 5. Portfolio construction across strategies and pairs

The central result for a multi-strategy bot: **value and momentum are negatively correlated (~−0.53 within and across asset classes), and combining them lifts Sharpe dramatically** — AMP report value alone 0.73, momentum alone 0.67, and the 50/50 combination **1.42** across all asset classes. Cross-asset value–momentum correlations are *negative in every cross-classification*. Carry and momentum have their own distinct, low-to-moderate correlation structure, and the "dollar carry" is near-uncorrelated with HML carry and equities.
Sources: [AMP 2013 summary](https://tryvantage.co/insights/paper-trail-asness-moskowitz-pedersen-2013); [AMP working paper (PDF)](https://spinup-000d1a-wp-offload-media.s3.amazonaws.com/faculty/wp-content/uploads/sites/3/2018/11/Value-and-Momentum-Everywhere_000.pdf).

**Implications:**
1. **Running several weakly-correlated strategies beats optimising one.** A trend leg + a carry leg + a value leg, sized by inverse volatility, will have a materially higher portfolio Sharpe and smoother equity curve than any single leg — *even if each leg is mediocre*.
2. **Diversify across pairs too** — but beware that most FX pairs share a **USD/dollar factor**; "10 pairs" is often 1–2 effective bets. Genuine diversification requires *different* currency blocks and *different* strategy *types*.
3. **Correlation is regime-dependent and spikes toward 1 in crises** (exactly when you need diversification most). Size for the *stressed* correlation, not the average.

---

## 6. Economically sensible timeframe for a retail bot

| Timeframe | Verdict | Reasoning |
|---|---|---|
| Tick / sub-M15 (scalping) | **Avoid** | Edge per trade is a fraction of a pip; retail all-in cost is ~1–1.5 pips. Negative expectancy by construction. |
| **M15** | **Floor / possible** | Usable only for high-quality, filtered signals with few trades/day and low spread pairs (EUR/USD). Cost drag is significant. |
| **H1** | **Good** | Better signal-to-noise; cost drag manageable; enough trades for statistical confidence over months. |
| **H4** | **Best default** | Trend signals are cleaner; turnover low; costs become a small fraction of average trade P&L. |
| **D1** | **Very good for trend/carry** | Lowest turnover, most robust evidence base (academic signals are monthly/D1). Slower to build a track record. |

**Reasoning anchor:** post-cost FX momentum returns *increase* as you lengthen the look-back to ~6 months; fast strategies are "too costly for even small portfolios." The economic sweet spot for a cost-aware retail bot is therefore **H4/D1 for trend and carry**, with M15/H1 acceptable only with strict filtering and on the tightest-spread pairs.
Source: [Retaining alpha (JIMF)](https://www.sciencedirect.com/science/article/abs/pii/S1386418120300148).

---

## 7. What NOT to build

1. **Naive sub-M15 scalping.** Edge smaller than spread + commission → guaranteed negative expectancy. The economics only work with institutional pricing and latency.
2. **Martingale / averaging-down.** Doubling after losses produces a smooth curve ending in ruin; the required capital grows geometrically and retail margin caps make the recovery trade impossible. Inevitable blow-up, not bad luck.
3. **Grid systems without hard caps.** Grids accumulate losses as a *triangular* (quadratic) function of adverse moves; unconstrained grids are "almost-sure ruin" — a formal result (Taranto & Khan, GTP vs GRP). Only survivable with fixed lot size, hard level/exposure caps, vol-derived spacing, and a kill-switch — at which point it is barely a grid.
   Sources: [Grid/grid-martingale maths](https://fxtool.co/en/classroom/martingale-grid-ea-risks); [Why grid EAs blow up](https://steadypips.net/guides/why-grid-eas-blow-up).
4. **Indicator-optimised crossovers** (MA cross, RSI, Bollinger on one pair with grid-searched parameters). These are the classic overfit artefacts: great in the optimised window, ~0 or negative live. They are also the *reference* strategies in the existing spec — fine as *interface tests*, never as production edge.
5. **Anything that trades too often for its edge.** Turnover is the cost multiplier; a signal worth 2 pips gross is worthless if round-trip cost is 1.5 pips and you rebalance daily.
6. **News/event straddle scalping on retail fills.** Slippage and spread widening are worst exactly at the moment these fire.

---

## Evidence-quality summary

| Claim | Quality | Note |
|---|---|---|
| Trend following / TSMOM premium | **Strong** | 137 yrs, out-of-sample, but ~0.4 gross Sharpe and partly contested (Huang et al.) |
| Carry premium & crash risk | **Strong** | Multiple NBER/JFE/AER papers; skewness well documented |
| FX transaction costs erode returns | **Strong** | CEPR/JIMF; magnitude depends on frequency/size |
| Value (PPP) premium in currencies | **Moderate / contested** | Conflicting results; slow; overlaps carry |
| CS currency momentum net of cost | **Moderate** | ~10% gross → ~4% at full spread |
| Intraday/session seasonality | **Moderate (existence) / Weak (alpha)** | Volatility & volume yes; tradable directionality no |
| Volatility targeting improves carry Sharpe | **Moderate** | Moreira–Muir yes; Harvey et al. mixed for FX |
| Value+momentum diversification | **Strong** | AMP: 0.73/0.67 → 1.42 combined |
| Martingale/grid inevitability of ruin | **Strong** | Mathematical |
| Retail loss base rate | **Strong** | Regulator disclosures + academic datasets |

---

## Implications for the build spec

1. **Primary strategy = trend following (time-series momentum) on H4/D1, multi-pair.** This is the best evidenced, most cost-robust, most crash-hedged edge. Make it the first production strategy, not the MA-crossover toy.
2. **Second strategy = carry, but only with mandatory crash guardrails** — vol-targeted sizing, hard per-trade stop, exposure cap, and a risk-off/vol-spike kill filter. Never naked carry.
3. **Add a value (PPP/REER) signal as a diversifier, not a standalone.** Rebalance quarterly; it exists to be *negatively correlated* with trend.
4. **Portfolio, not single-strategy.** The orchestrator must support running trend + carry + value concurrently with **inverse-volatility position sizing** and **cross-strategy correlation-aware exposure caps** (the spec's §3.4 correlation guard should become v1, not "optional v2").
5. **Cost model is a first-class requirement.** Every backtest must apply realistic per-symbol spread + commission + slippage and **simulate at bar-open of the *next* bar** (no look-ahead). Reject any strategy whose gross edge per trade is under ~3–5× round-trip cost.
6. **Turnover budget.** Add an explicit max-trades-per-day/week constraint and a minimum-holding-period; the research is unambiguous that cost drag scales with frequency.
7. **Volatility-target position sizer** (size = risk_target / ATR or realised vol), replacing naive fixed-lot. This is the single highest-value, best-evidenced overlay.
8. **Payoff-aware risk framing.** Don't judge a trend strategy on win rate. Store and report **expectancy, average R-multiple, profit factor, and skew/max-adverse-excursion** per strategy — win rate alone is misleading and will cause the user to abandon a working trend system during a normal losing streak.
9. **Walk-forward + paper soaks are mandatory** (already in the spec) — but additionally require **out-of-sample decay awareness**: discount any backtest result by ~25–30% for the documented out-of-sample shrink before deciding it has an edge.
10. **Set user expectations explicitly in the README/spec.** Realistic target: net Sharpe ~0.3–0.5, low-to-mid single-digit to ~10% annualised at modest volatility, with real drawdowns. Anything promising more is a red flag.
11. **Timeframe defaults:** trend on H4/D1; carry monthly rebalance on a basket of majors; M15 only for a niche, tightly filtered, tight-spread strategy — and document that M15 is the *cost floor*, not an invitation to scalp.
12. **Explicitly document "what NOT to build" (Section 7) in the strategy-development guide** so future contributors don't add martingale/grid/scalping EAs that the framework technically permits.

---

### References (consolidated)
- Moskowitz, Ooi & Pedersen (2012), *Time Series Momentum*, JFE — https://w4.stern.nyu.edu/facdir/lpederse/papers/TimeSeriesMomentum.pdf
- Hurst, Ooi & Pedersen (2017), *A Century of Evidence on Trend-Following Investing* — https://www.aqr.com/Insights/Research/Journal-Article/A-Century-of-Evidence-on-Trend-Following-Investing
- Lustig, Roussanov & Verdelhan (2014), *Countercyclical currency risk premia*, JFE — https://web.mit.edu/adrienv/www/LRV_JFE_2014.pdf
- Lustig, Stathopoulos & Verdelhan (2019), *Term Structure of Currency Carry Trade Risk Premia*, AER — https://www.aeaweb.org/articles?id=10.1257%2Faer.20180098
- Brunnermeier, Nagel & Pedersen (2008), *Carry Trades and Currency Crashes*, NBER w14473 — https://www.nber.org/papers/w14473
- Menkhoff, Sarno, Schrimpf & Schmeling (2012), *Currency momentum strategies*, JFE — https://www.bis.org/publications/working-paper-366-currency-momentum-strategies.pdf
- Asness, Moskowitz & Pedersen (2013), *Value and Momentum Everywhere*, JF — https://spinup-000d1a-wp-offload-media.s3.amazonaws.com/faculty/wp-content/uploads/sites/3/2018/11/Value-and-Momentum-Everywhere_000.pdf
- *Currency Value* (SSRN) — https://doi.org/10.2139/ssrn.2492082
- CEPR DP19037, *Importance of Transaction Costs for Asset Allocation in FX Markets* — https://cepr.org/publications/dp19037
- *Retaining alpha: trade size & rebalancing frequency in FX*, JIMF — https://www.sciencedirect.com/science/article/abs/pii/S1386418120300148
- Moreira & Muir (2017), *Volatility Managed Portfolios*, NBER w22208 — https://www.nber.org/papers/w22208
- Harvey et al., *The Impact of Volatility Targeting* — https://people.duke.edu/~charvey/Research/Published_Papers/P135_The_impact_of.pdf
- AQR, *How Do Factor Premia Vary Over Time?* — https://www.aqr.com/Insights/Research/Journal-Article/How-Do-Factor-Premia-Vary-Over-Time-A-Century-of-Evidence
- Ito & Hashimoto, *Intraday seasonality in FX markets*, NBER w12413 — https://www.nber.org/system/files/working_papers/w12413/w12413.pdf
- Spectra Markets, *RIP Month End Models* — https://www.spectramarkets.com/amfx/rip-month-end-models/
- BrokerRank, *Retail Loss Rates across 49 Brokers* — https://brokerrank.net/research/retail-loss-rates
- CFM, *Is Trend really having a bad year?* (SG CTA Sharpe) — https://www.cfm.com/is-trend-really-having-a-bad-year/

*All performance figures are estimates synthesised from the cited gross statistics and documented cost drags unless a published figure is explicitly quoted. This is not investment advice.*
