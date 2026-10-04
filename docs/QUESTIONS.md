# QUESTIONS — Answers Needed

Fill in the **Answer:** lines. When answered, each becomes a numbered decision in
`DECISIONS.md` and updates `DEV_STATE.md` §5.

Priority order is real: **Tier 1 blocks Phase 0.** Don't skip ahead.

**Recommended way to answer:** reply in chat with just the numbers (e.g. "Q1: 25k, Q2: b,
Q3: strict"). I'll do the rest.

---

## TIER 1 — Blocking. Cannot start Phase 1 without these.

### Q1. How much capital will the bot trade?
*The single highest-leverage answer. It decides the broker, which decides the hosting
platform, which decides the whole Phase 1 environment. Range is fine.*

Context: IB's IDEALPRO requires a minimum order of 20,000–25,000 units (~USD 25k / EUR 20k
notional). Below roughly USD 10k, expressing a 0.5% risk unit with a sane stop is
awkward-to-impossible there.

**Answer:**

---

### Q2. Given Q1, which broker do you want to target first?
- **(a) Interactive Brokers** — cheapest, real API, runs natively on your existing ARM VPS
  at $0. But: NZ clients are served under an FMA *exemption* (weaker client-money
  protection), and the 20k-unit minimum order may disqualify it if Q1 is small.
- **(b) Pepperstone (ASIC)** — cTrader Open API is genuinely cross-platform (not
  Windows-locked), decent costs. Not FMA-licensed, so no NZ recourse.
- **(c) An FMA-licensed NZ broker** (BlackBull FSP403326 / IG FSP684191 / CMC FSP41187) —
  on-shore recourse, segregated NZ trust funds, FSCL disputes. But MT4/MT5 only → forces a
  paid Windows VPS (~$7–13/mo), and CMC has no public retail API.

My recommendation: **(a) if Q1 supports it, otherwise (b), then (c).**

**Answer:**

---

### Q3. Validation posture: strict or pragmatic?
- **(a) Strict** — ship only strategies clearing every gate (OOS Sharpe > 0.5, DSR ≥ 0.95,
  PBO < 0.25, ≥100 OOS trades, ≥5yr OOS, 2× cost survival, …). High confidence.
  **Realistically, this may reject everything.**
- **(b) Pragmatic** — relax DSR to ≥ 0.90 and trades to ≥ 60. Ships sooner, smaller size,
  more false positives.

My recommendation: **(a), time-boxed to 3 months.** If nothing passes, that's information
about the search space, not the gates. Loosening later is safe; tightening later is not.

**Answer:**

---

### Q4. Which instruments, and what timeframe?
My recommendation: **6–8 liquid majors/crosses on H4 + D1** — EURUSD, GBPUSD, USDJPY,
AUDUSD, NZDUSD, USDCAD, EURJPY, GBPJPY — then prune by measured correlation. Note: M15 is
the *cost floor*, not a target (~16% of an M15 ATR goes to round-trip cost vs ~1.2% on D1).

Do you want specific pairs excluded, or gold/oil/indices in scope?

**Answer:**

---

### Q5. Is this trading activity going to be treated as a business or as investing?
This determines whether profits are taxable income (marginal rate 10.5–39%, plus ACC
earners' levy 1.67%, provisional tax above $5k RIT) or not. NZ has no CGT, but forex is
caught by the **financial arrangements rules regardless of intent** — so the practical
question is cash-basis vs accrual.

Have you had an NZ accountant rule on this? If not, are you willing to before live trading
(Phase 6)?

**Answer:**

---

### Q6. Stay on Oracle Always Free, or move to paid?
Oracle halved the free ARM allowance to 2 OCPU/12GB (enforced 18 Aug 2026) and **may
reclaim instances that stay idle**. You're at the exact ceiling. Pay-As-You-Go removes the
capacity lottery but permits billing.

My recommendation: **stay free through Phases 1–5** (development, where an outage is
harmless), and revisit before Phase 6's continuous soak test.

**Answer:**

---

## TIER 2 — Needed during Phase 1–4, not blocking Phase 0.

### Q7. Are you willing to pay for data?
Free options: Yahoo (no bid/ask, no swap, ~60d of 15m) and Dukascopy ticks (free, real
bid/ask, good for calibrating a spread model). Paid tick feeds typically run tens to
low-hundreds USD/month and are probably unnecessary for a solo bot.

My recommendation: **free tier only for v1.**

**Answer:**

---

### Q8. Do you want an equities/ETF capability later, or strictly forex?
Forex/CFDs are financial arrangements, **not FIF assets** — so a forex-only scope keeps FIF
rules out of the picture entirely. Adding offshore equities/ETFs above NZ$50k cost drags
FIF complexity in (proposed NZ$100k de minimis from 1 Apr 2026, subject to legislation).

**Answer:**

---

### Q9. Is there any chance this later trades other people's money or sells signals?
This is a hard line. Trading **your own account** requires no FMA licence. Handling others'
money or offering a service crosses into Derivatives Issuer / FAP territory.

**Answer:**

---

### Q10. What account structure — personal, company, or a trading entity?
Company tax is 28% but traps losses; personal uses marginal rates and can offset. Usually
an accountant call, but it changes what the bot reports.

**Answer:**

---

### Q11. Do you want a dashboard in v1?
My recommendation: **defer.** Use the Telegram digest for Phase 6 visibility, and design
the state store so a dashboard bolts on later.

**Answer:**

---

### Q12. Bare-metal or containerised deployment?
My recommendation: **bare-metal `systemd` + venv for v1** — fewer moving parts, easier to
debug. Containerise once the pipeline is proven.

**Answer:**

---

### Q13. Do you want a Value (PPP/REER) strategy leg?
Evidence is genuinely contested in currencies — one paper finds "value" returns are really
carry, and the signal has a ~3–5 year half-life. It would diversify against momentum
(correlation ~−0.53, which is the good part) but needs a fundamental data source you don't
have yet.

My recommendation: **not in v1.** Revisit once the harness exists.

**Answer:**

---

## TIER 3 — Must answer before live money (Phase 6/7).

### Q14. What leverage does the strategy actually require?
NZ currently has **no statutory cap** (brokers offer up to 500:1), but the FMA has consulted
on a 30:1 majors / 20:1 minors condition. It is **not in force** yet.

The spec assumes **no more than 30:1**. If the strategy only works above that, it is a
strategy red flag — tell me now rather than after Phase 4.

**Answer:**

---

### Q15. Which IBKR entity and margin model will apply?
Reg T (rules-based) vs Portfolio Margin (risk-based, liquidates in real time with **no
margin call**) behave very differently, and entity (IBKR LLC US vs Ireland vs Australia)
changes the margin and protection story.

**Answer:**

---

### Q16. What is your drawdown tolerance, honestly?
Trend following typically wins 35–50% of the time with a high payoff skew and long flat
periods. A 15–20% drawdown is *normal*, not a malfunction. If you'd disable the bot at
15%, we should size for a 10% cap from the start and accept lower returns.

**Answer:**

---

### Q17. What's the monthly running-cost ceiling once live?
Minimal viable deployment is roughly **$0–10/mo** on IB + your existing Oracle box, or
~$7–23/mo for MT5 on a Windows VPS. Market-data subscriptions at the broker may add a
recurring fee not in that estimate.

**Answer:**

---

### Q18. Do you want the bot to run 24/5, or only during specific sessions?
Session restriction (e.g. London/NY overlap only) would cut spread cost materially and
reduce exposure to rollover and thin-liquidity windows — but reduces trade count.

**Answer:**

---

## VERIFICATION TASKS — no answer needed, just say go

These I can check myself:

- **V1.** Confirm your Oracle instance is actually at 2 OCPU / 12GB (compliant) vs still
  provisioned at the old 4/24 (subject to deletion).
- **V2.** Which legal entity each candidate broker onboards NZ clients under — check against
  the FMA register at onboarding time.
- **V3.** Whether IBKR's FMA exemption materially restricts client-money segregation for a
  retail NZ FX account.
- **V4.** The exact FMA leverage condition status (still proposed, or in force by then).
- **V5.** Live swap tables per broker/pair, and whether negative carry is marked up beyond
  interbank.
- **V6.** Broker ToS / order-execution policy for automated-trading, anti-manipulation and
  rate-limit clauses.

---

## MINIMUM TO UNBLOCK

If you want to move fast, answer **Q1 and Q2 only** and I can start Phase 1. Everything else
can follow while the foundations are being built.
