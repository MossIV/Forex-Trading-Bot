# 02 — Cost Structure, Execution Reality & Broker Options (Retail FX, New Zealand)

*Research doc feeding the build spec. Scope: the **economics and reality of execution** for a retail FX bot — not architecture. All quantitative claims are cited; indicative ranges are labelled as such. Figures verified via web sources at time of writing (2026).*

---

## Executive summary

1. **The all-in round-trip cost on a major pair is roughly 0.5–1.3 pips per standard lot**, made of spread + commission. On a raw-spread/ECN account (IC Markets, Pepperstone Razor) that is ~0.1–0.3 pips spread + ~$7 round-trip commission per lot (0.7 pip equivalent on a USD-quoted pair). On a spread-only account it is ~1.0–1.3 pips with no commission. IBKR is the cheapest of the lot at ~0.4 pip of commission (0.08–0.20 bps, $2 minimum/order) plus a ~0.1–0.3 pip spread.
2. **Expressed against volatility, this cost is trivial on D1/H4 and punishing on M15.** On EURUSD a ~0.9 pip round trip is ~1% of the daily ATR but ~16% of an M15 ATR. As a fraction of 1R (a 1.5×ATR stop) it rises from ~0.8% of 1R on D1 to ~11% of 1R on M15.
3. **The minimum edge to break even is a win-rate penalty that scales inversely with timeframe and R:R.** On H1 with cost ≈ 5% of 1R, a 1:1 system needs ~52.5% wins (vs 50%); a 2:1 system needs ~35% (vs 33.3%). On M15 with cost ≈ 11% of 1R, the penalty roughly doubles.
4. **Carry (swap) can dominate the cost stack for multi-day holds.** Triple swap on Wednesday (T+2 settlement) turns one night into three. A carry-negative pair can bleed 1+ pip/night; over a 5-night hold that is 7–8 pips — more than the entire spread+commission cost of the trade.
5. **Execution is not free of broker incentive.** "No dealing desk" does not guarantee A-book routing; hybrid and B-book models mean a profitable, high-win-rate bot can change the broker's incentive against it. Last-look, requotes, asymmetric slippage, rollover/news spread spikes and non-guaranteed stops on weekend gaps are real.
6. **For this build, target Interactive Brokers first** (native ARM/Linux API, cheapest FX cost, algorithmic trading explicitly supported) with **BlackBull Markets (FMA) or Pepperstone (ASIC)** as the MT5 fallback. **Yahoo Finance is fine for D1/H1 research but is structurally inadequate for execution-cost modelling** — it gives mid prices only, no bid/ask, no swap, no sub-60-day M15, and no spread history.

---

## 1. The full cost stack for a retail FX trade

### 1.1 Bid/ask spread by pair

Spreads are variable and broker-specific. The figures below (pips, indicative averages) are drawn from broker specification pages and independent reviews:

| Pair | Standard (spread-only) avg — e.g. FXCM | Raw/ECN avg — e.g. IC Markets | EURUSD raw trough (London-NY overlap) |
|---|---|---|---|
| EURUSD | ~1.3 | ~0.1 | 0.0–0.1 |
| GBPUSD | ~1.7 | ~0.2–0.4 | 0.1–0.3 |
| USDJPY | ~1.4 | ~0.2–0.4 | 0.1–0.3 |
| AUDUSD | ~1.8 | ~0.3–0.6 | 0.2–0.4 |
| NZDUSD | ~2.0 | ~0.4–0.7 | 0.3–0.5 |

Sources: FXCM average spreads (TradingPedia, <https://tradingpedia.com/forex-brokers/fxcm>); IC Markets raw spread table (EURUSD avg 0.1 pips, <https://www.ic.com/en/trading-pricing/spreads>); Pepperstone Razor min spreads 0.0 pts and Standard min 1 pip (<https://pepperstone.com/en/trading/costs-and-fees>). Treat all as *typical, not guaranteed* — every broker disclaims that live spreads differ.

### 1.2 Spread by session (EURUSD *raw* spread, GMT)

| Window | Session | EURUSD raw spread (pips) | Liquidity |
|---|---|---|---|
| 00:00–02:00 | Early Asian | 0.3–0.8 | Low |
| 02:00–06:00 | Tokyo core | 0.2–0.5 | Medium |
| 08:00–12:00 | London core | 0.0–0.2 | High |
| 12:00–16:00 | **London–NY overlap** | **0.0–0.1** | Very high |
| 16:00–20:00 | NY afternoon | 0.1–0.4 | Medium-high |
| 20:00–21:55 | Late NY | 0.3–0.6 | Low |
| **21:55–22:05** | **Daily rollover** | **1.0–5.0** | Very low |
| 22:05–00:00 | Post-rollover | 0.4–1.0 | Very low |

Source: ForexSpreadCompare hour-by-hour guide, <https://forexspreadcompare.com/artigos/spread-widening-times>. The rollover spike (≈21:55–22:05 GMT; ≈10:55–11:05 NZ time in summer) is the single most predictable cost hazard: EURUSD spreads routinely jump to 2–5 pips and minors to 10–20+. **Never send market orders or leave tight stops live through this window.**

### 1.3 News and event widening

| Event | EURUSD spread spike | Duration |
|---|---|---|
| NFP | 2–8 pips | 15–30 s |
| FOMC rate decision | 3–10 pips | first ~60 s |
| ECB rate decision | 2–6 pips (EUR pairs) | seconds |
| CPI / GDP | 1–4 pips | seconds |

Source: <https://forexspreadcompare.com/artigos/spread-widening-times>. Weekly open (Sunday ≈22:00 GMT) also runs wide for the first 15–30 minutes.

### 1.4 Commission models

- **Per-lot per side:** IC Markets Raw and Pepperstone Razor = **$3.50/lot/side** ⇒ **$7.00 round trip** per standard lot (MT4/MT5). cTrader = $6 round trip; TradingView = $7 round trip; Pepperstone platform = $3.50/side. Sources: <https://pepperstone.com/en/trading/costs-and-fees>, <https://www.ic.com/en/trading-pricing/spreads>.
- **Per-million / bps:** **IBKR = 0.08–0.20 bps × trade value**, minimum **$2.00 per order** (Tier I). On a $100,000 notional, 0.20 bps = $2.00, so a round trip ≈ **$4.00 = 0.4 pip**. Sources: <https://www.interactivebrokers.com/en/pricing/commissions-spot-currencies.php>, <https://www.interactivebrokers.com/en/trading/products-spot-currencies.php>.
- **Spread-only (commission-free):** Pepperstone Standard and IC Markets Standard bake the fee into a ~1-pip spread. CMC's FX Active charges **0.0025% per transaction** (≈$2.50 per $100k side) on top of x.0-pip spreads. Source: <https://www.cmcmarkets.com/en-nz/cfd/fx-active>.

### 1.5 Slippage, latency and requotes

- Retail-facing quotes **lag the institutional feed by tens to hundreds of milliseconds**; the resulting latency-arbitrage/slippage is documented as a persistent microstructure feature of OTC FX. Source: *Persistence of Latency Arbitrage Opportunities in Retail Forex Markets*, <https://bjftradinggroup.com/Research-Papers/arbitrage-persistence-paper.pdf>.
- Slippage is worst at news, rollover and thinly-traded session handoffs — the same windows where spread widens. Market orders fill at "first available price," not your requested price.
- **Requote / last look ("last-look hold")** is a broker option to hold an order for a few ms and reject or re-price it. It is the main mechanism by which a market-maker/markup model protects itself against fast or informed flow. Sources: <https://bjftradinggroup.com/broker-execution-transparency>, <https://www.spencerlogic.com/blog/stp-vs-ecn-vs-market-maker-execution-model/>.
- **"Stop hunting"** in the collusive sense is largely a retail myth, but the *mechanical* equivalent is real: stop clusters sit where liquidity is thin, and there is no guarantee a stop fills at its trigger price. Source: <https://www.earnforex.com/guides/do-forex-brokers-really-stop-hunt>.

### 1.6 All-in cost per round trip (benchmark)

For a USD-quoted major (EUUSD-like, $10/pip/standard lot), **indicative all-in cost**:

| Account model | Spread | Commission | All-in round trip |
|---|---|---|---|
| Raw/ECN (IC, Pepperstone Razor) | 0.1–0.3 pip | $7/lot = 0.7 pip | **0.8–1.0 pip** |
| Spread-only (Pepperstone/IC Standard, FXCM) | 1.0–1.3 pip | $0 | **1.0–1.3 pip** |
| IBKR spot FX | 0.1–0.3 pip | $4/lot = 0.4 pip | **~0.5–0.7 pip** |

Use **~0.9 pip round trip on EURUSD** as the backtester constant for a raw ECN account, and **~1.2 pip** for a spread-only account.

---

## 2. Expressing cost in strategy units (the "minimum edge" problem)

### 2.1 Cost as a fraction of ATR and of 1R

Using **EURUSD 2025 average daily range = 75 pips** (Offbeat Forex ADR table, <https://offbeatforex.com/forex-average-daily-range-table/>) and **H1 ATR(14) ≈ 8–18 pips** (The Trading Mentor, <https://thetradingmentor.net/ms/strategies/grid-trading/>); H4/M15 ATR values below are standard sqrt-of-time approximations and are **indicative**:

| Timeframe | Approx ATR (pips) | Round-trip cost ÷ ATR | 1R (1.5×ATR stop) | Cost ÷ 1R |
|---|---|---|---|---|
| M15 | ~5.5 | **~16%** | ~8.3 pips | **~11%** |
| H1 | ~12 | **~7.5%** | ~18 pips | **~5%** |
| H4 | ~30 | **~3%** | ~45 pips | **~2%** |
| D1 | ~75 | **~1.2%** | ~112 pips | **~0.8%** |

The same 0.9-pip cost that is noise on daily bars is an eighth of your risk unit on M15.

### 2.2 Worked break-even win rate

Let **R** = risk per trade (stop distance), **c** = round-trip cost (pips), **p** = win rate, TP = k·R.

`EV = p·(k·R) − (1−p)·R − c`. Setting EV = 0:

**`p_breakeven = (1 + c/R) / (k + 1)`**

With **c/R = 0.05 (H1, cost ≈ 5% of 1R):**

| R:R (k) | Break-even win rate | vs. zero-cost |
|---|---|---|
| 1:1 | (1.05)/2 = **52.5%** | +2.5 pp |
| 2:1 | (1.05)/3 = **35.0%** | +1.7 pp |
| 3:1 | (1.05)/4 = **26.3%** | +1.3 pp |

With **c/R = 0.11 (M15, cost ≈ 11% of 1R):**

| R:R (k) | Break-even win rate | vs. zero-cost |
|---|---|---|
| 1:1 | 1.11/2 = **55.5%** | +5.5 pp |
| 2:1 | 1.11/3 = **37.0%** | +3.7 pp |
| 3:1 | 1.11/4 = **27.8%** | +2.8 pp |

**Reading:** cost is a fixed *penalty on win rate* that is worst for tight stops and low R:R. A high-frequency M15 scalper that would be marginally profitable at zero cost (50.5% at 1:1) is **underwater after costs**. A D1 trend-follower at 2:1 needs only ~33.6% and is essentially unaffected. **This is the strongest quantitative argument for trading H4/D1 over M15 for a retail bot.**

### 2.3 Adding swap to the break-even

Swap is a per-night drag. Using a cited retail swap (Afterprime EURUSD long **−$10.77/night**, short **+$1.76/night** per standard lot, <https://afterprime.com/swaps/eurusd>):

- Long (carry-negative) held **5 nights, one of which is the triple-swap Wednesday = 7 days of swap**: 7 × 1.08 pips = **~7.5 pips** ⇒ ~10% of a 75-pip D1 ATR and ~6.7% of a 112-pip 1R stop. That is ~8× the round-trip spread+commission.
- Short (carry-positive) earns +0.18 pip/night — the same hold *adds* ~1.2 pips.

**A multi-day strategy's profitability can flip sign purely on which side of the carry it holds.**

---

## 3. Rollover / swap mechanics in detail

- **What it is:** the overnight interest differential between the two currencies in the pair, plus a broker markup. Applied in *points* per standard lot (100,000 base units); MT4/5 auto-converts. If you close before the daily rollover you pay nothing. Source: <https://www.ic.com/en/trading-pricing/swap-rates>.
- **Triple-swap Wednesday:** spot FX settles **T+2**. Rolling a position through **Wednesday's** rollover moves the value date from Friday to Monday — three calendar days — so **3× swap is charged that night**. FX/metals/commodity-CFD swaps triple Wednesday; energies/indices/crypto triple Friday. Sources: <https://www.ebc.com/forex/triple-swap-wednesday-forex>, <https://www.ic.com/en/trading-pricing/swap-rates>, <https://forex-basics.com/concepts/why-swap-is-triple-on-wednesday/>.
- **Negative vs positive carry:** a *positive-carry* pair pays you to hold (e.g. long a high-yield vs low-yield currency); a *negative-carry* pair charges you. Most pairs are negative on at least one side, and brokers mark the negative side worse than the positive side is better.
- **Interaction with trend-following holds:** trend-following holds positions for days-to-weeks. If the trend is in a carry-negative direction (e.g. long a low-yielding currency against a high-yielding one), the daily swap accrues against the position and can wipe out a modest trend gain. Over a 20-day hold with ~16 swap-days (three Wednesdays), 1.08 pips/night ≈ **17 pips** — more than a 1R stop on H4.
- **The trap:** naive backtests that score price-only P&L *systematically overstate* multi-day strategy returns because they ignore carry. **The backtester must model swap as a per-night cashflow with the triple-Wednesday rule.**

---

## 4. Broker execution models (why "no dealing desk" ≠ safe)

- **Market maker (B-book):** the broker is the counterparty; your loss is its gain. Tight/fixed spreads, fast fills, no slippage guarantees needed — it simply books the other side. Conflict of interest is structural. Source: <https://devexperts.com/blog/a-book-b-book-and-hybrid-models-in-forex-brokerage/>.
- **STP/ECN (A-book):** orders are passed to external liquidity providers; the broker earns spread markup or per-lot commission and profits regardless of your P&L — **no direct conflict of interest**. Sources: <https://finerymarkets.com/blog/a-book-vs-b-book-brokers-key-differences-explained>, <https://www.linkedin.com/pulse/what-a-book-vs-b-book-simple-guide-forex-brokers-uptrader-75xve>.
- **Hybrid:** the most common real-world model. A broker A-books "good" flow and B-books "bad" (unprofitable, latency-arb, or toxic) flow, deciding per-client or per-order via a risk engine. This is why "no dealing desk" and "ECN-style pricing" claims are **not guarantees** — the routing decision can change as your account's profile changes. Sources: <https://devexperts.com/blog/a-book-b-book-and-hybrid-models-in-forex-brokerage/>, <https://bjftradinggroup.com/broker-execution-transparency>.
- **How a bot's win rate changes broker incentive:** a consistently **profitable, high-win-rate bot is toxic flow** — the broker loses either as counterparty (B-book) or as a marketing-cost centre. Hybrid brokers respond by requoting, widening your specific spread, delaying fills, or moving your account to B-book. **A naive, mean-reverting, high-win-rate bot is exactly the profile most likely to be B-booked or restricted.** A trend-following bot with a *lower* win rate and occasional large wins is usually treated more benignly.
- **Last look and asymmetric slippage:** the contractual right to hold an order for a few ms and reject/re-price it; asymmetrically applied (your winners get worse, your losers stand). Measure fills, don't trust marketing. Sources: <https://bjftradinggroup.com/broker-execution-transparency>, <https://fxcalendarpro.com/blog/forex-trading-broker-slippage-policy>.
- **Weekend gap risk — stops are NOT guaranteed:** spot FX closes Friday and reopens Sunday; news continues, so markets can open materially away from Friday's close. A stop is a *market order once triggered* — it fills at the first available price (or not at all if there is a gap with no quotes). Negative-balance protection is not universal. Sources: <https://fxrisk.ai/broker-clause/stop-limit-not-guaranteed-gap-risk/>, <https://kenmacro.com/weekend-gap-explained/>.

---

## 5. Broker/platform options usable from New Zealand

**NZ regulatory context (verified):** any broker offering leveraged FX/CFDs to NZ residents must hold a **Derivatives Issuer (DI) licence** from the FMA, be on the FSP Register, and be in an approved dispute scheme. FMA DI licencees must hold **NZD 1m minimum capital**, segregate client funds in trust accounts with daily reconciliations, and operate a physical NZ office. **There is no investor compensation scheme**; disputes go to the FDRS (up to NZD 350,000). There is currently **no statutory leverage cap** (30:1 proposed for majors, not yet in force). Source: <https://wibestbroker.com/fma-nz-regulated-forex-brokers>, <https://www.forexbrokers.com/guides/new-zealand>.

IBKR serves NZ clients under an **FMA exemption notice** rather than a DI licence — which means some NZ client-money/property protections do **not** apply to IBKR accounts. Source: FMA exemption notice (PDF), <https://www.fma.govt.nz/assets/Exemption/Financial-Markets-Conduct-Interactive-Brokers-LLC-Exemption-Notice-2025.pdf>; IBKR client-money disclosure, <https://gdcdyn.interactivebrokers.com/Universal/servlet/Registration_v2.formSampleView?formdb=4840>.

### Comparison table

| Broker | Entity & licence | Jurisdiction | API (algo) | Typical FX cost (majors) | Min deposit | Algo allowed? |
|---|---|---|---|---|---|---|
| **Interactive Brokers** | IBKR LLC (US SEC/FINRA); NZ via FMA exemption | US (+ NZ exemption) | **TWS API** (socket), **Client Portal Web API** (REST), **FIX** — cross-platform, ARM/Linux native | Comm **0.08–0.20 bps, min $2/order**; spreads from **0.1 pip** | No account minimum for standard individuals | **Yes** — APIs are first-class |
| **Pepperstone** | Pepperstone Group Ltd, **ASIC AFSL 414530** (NZ clients via AU entity; Pepperstone NZ Ltd exists) | Australia | MT4/MT5 (Win-only Python), **cTrader Open API** (cross-platform), TradingView | Razor: 0.0-pt spreads + **$3.50/lot/side**; Standard: ~1 pip, no comm | ~$200 (varies; $10 by card) | Yes (EAs, cTrader algos) |
| **IC Markets** | IC Markets (Seychelles) / IC Markets Global; ASIC entity for AU | Seychelles / Australia | MT4/MT5, **cTrader Open API** | Raw: EURUSD avg **0.1 pip** + **$3.50/lot/side**; Standard ~1 pip | ~$200 | Yes |
| **CMC Markets** | **CMC Markets NZ Ltd, FMA DI, FSP41187** (since 2014) | New Zealand | **MT4** (EAs); no public REST API | FX Active: 0.0 pip on 6 majors + **0.0025%/transaction** | USD $0 | Yes (via MT4) |
| **BlackBull Markets** | **Black Bull Group Ltd, FMA DI, FSP403326** (since 2020) | New Zealand | MT4/MT5, **cTrader**, TradingView | Raw ECN spreads + commission (NZ-domiciled) | **NZ$0** | Yes |
| **IG Markets** | **IG Markets Ltd (NZ), FMA DI, FSP18923** | New Zealand | MT4 EAs; IG REST API (region-limited) | Spread-based, from ~1 pip | NZ$0 (varies) | Yes (MT4) |
| **Saxo Bank** | Saxo Bank A/S (FSA Denmark) | Denmark (global) | **Saxo OpenAPI** (REST + streaming, OAuth) — cross-platform | Spread from **0.4 pip**; no commission; no minimum funding for individual account | No minimum (some entities $2k–5k) | Yes |
| **FXCM** | CySEC 392/20, FCA 217689, ASIC 309763 | Cyprus/UK/AU | Trading Station (limited API) | Spread-only: EURUSD ~1.3, GBPUSD ~1.7, NZDUSD ~2.0 pips | $50 | Restricted |

Sources per row: IBKR <https://www.interactivebrokers.com/en/pricing/commissions-spot-currencies.php>, <https://www.interactivebrokers.com/en/trading/ib-api.php>; Pepperstone <https://pepperstone.com/en/trading/costs-and-fees>; IC Markets <https://www.ic.com/en/trading-pricing/spreads>; CMC <https://www.cmcmarkets.com/en-nz/cfd/fx-active>, <https://compareforexbrokers.com/nz/cmc-markets-review>; BlackBull <https://blackbull.com/en/company-news/blackbull-markets-receives-nz-fma-licence>, <https://www.fma.govt.nz/business/licensed-providers/black-bull-group-limited>; NZ broker list <https://www.fxleaders.com/forex-brokers/forex-brokers-by-country/forex-brokers-new-zealand/>; Saxo <https://www.home.saxo/en-sg/rates-and-conditions/forex/spreads-and-commissions>, <https://www.home.saxo/accounts/individual>; FXCM <https://tradingpedia.com/forex-brokers/fxcm>; FMA DI list <https://wibestbroker.com/fma-nz-regulated-forex-brokers>.

**Notes:** entity and minimum deposit can differ by entry route — verify the *actual legal entity* on your onboarding documents against the FMA register. IBKR's TWS API is the only option here that is natively supported on the Oracle ARM/Linux VPS; Pepperstone/IC cTrader Open API is the next-best cross-platform route.

---

## 6. Data-cost reality

### What free Yahoo Finance gives and denies

| Timeframe | Yahoo history | Usable for |
|---|---|---|
| 1m | ~7 days | nothing structural |
| 15m | **~60 days only** | recent sanity checks |
| 1h | ~730 days (~2 yr) | H1 backtests |
| 1d | 5+ years | multi-year D1 backtests |

Source: <https://www.quantvps.com/blog/yahoo-finance-api-documentation>, yfinance docs <https://ranaroussi.github.io/yfinance/reference/api/yfinance.download.html>. Consistent with the skill notes (Yahoo 15m ≈ 60 days; H1 ≈ 2 yr; D1 5+ yr).

**What Yahoo does NOT give you (critical for a realistic backtester):**
- **No true bid/ask** — mid/last only. You cannot derive historical spread, so you cannot model cost accurately; you must *impose* a spread model from external data.
- **No swap/carry data** at all — must be modelled from policy-rate differentials + a broker markup.
- **No reliable volume** — FX "volume" is tick count, not real turnover.
- **Gap/quality issues** on FX symbols (weekend gaps, stale prints, occasional bad ticks).
- **No intraday spread history** for session-aware cost modelling.

### Free tick/spread data (bid/ask)

- **Dukascopy Bank** historical tick data — free bid & ask quotes and volume for 1,600+ instruments, via their web export or the `dukascopy-node` library. Best free route to real spread modelling. Sources: <https://www.dukascopy.com/swiss/english/marketwatch/historical/>, <https://github.com/Leo4815162342/dukascopy-node>.
- **TrueFX** (Integral) — free tick-level bid/ask for majors, downloadable as monthly files after registration; tick-only, no candles. Source: <https://marketdata-hub.com/guide/marketdata-hub-vs-truefx>.

### Paid data (indicative)

Commercial tick/quote feeds (e.g. Polygon.io FX, Databento, Refinitiv/EBS, MT5 broker tick history via Tickstory) typically cost **tens to low-hundreds of USD per month** depending on instruments, depth and history — treat as an indicative range, verify current pricing before budgeting. For a solo retail bot, **Dukascopy free ticks + an imposed spread model is sufficient**; paid feeds only become necessary for tick-level scalping research on exotic pairs. Source (comparison): <https://marketdata-hub.com/guide/best-free-historical-market-data-sources>.

---

## 7. Implications for the build spec

**Cost model the backtester MUST include (non-negotiable):**
1. **Configurable spread per pair, per session** — not a single constant. Default EURUSD raw 0.1 pip (London-NY) / 0.6 pip (Asian) / exclude 21:55–22:05 GMT; GBPUSD 0.3; USDJPY 0.3; AUDUSD 0.5; NZDUSD 0.6.
2. **Commission** as an explicit per-lot or bps input: default ~~$7/lot round trip (raw ECN) or 0.4 pip (IBKR). Model it as 2× per-side so partial fills are handled.
3. **Swap/rollover** as a per-night cashflow with **triple-swap Wednesday** (FX). Store long/short swap in points per lot; never assume zero.
4. **Slippage model:** at minimum a fixed + a volatility-scaled component; realistically, apply extra slippage at news windows and rollover. Reject trades if live spread > N× its rolling median (already in the risk spec §5.7).
5. **Fill realism:** stops fill at first available price (not stop price) and can gap past them; model weekend gap risk as a fill-at-open scenario.

**Strategy constraints implied by cost:**
- Prefer **H4/D1** over M15: cost is ~0.8–3% of 1R on H4/D1 vs ~11% on M15. A marginal M15 scalper cannot survive the cost stack.
- Require **higher R:R** where costs are relatively large: at c/R=5%, moving from 1:1 to 2:1 cuts the break-even win rate from 52.5% to 35%.
- **Track carry side per position.** Add a rule: reject or reduce size on multi-day entries that are materially carry-negative unless trend expectancy exceeds the projected swap drag.

**Broker target order:**
1. **Interactive Brokers first** — cheapest FX cost (~0.5–0.7 pip round trip), native ARM/Linux API (TWS API / Client Portal REST / FIX), algo trading explicitly supported. Note the NZ exemption means reduced client-money protections — acknowledge in the risk section.
2. **BlackBull Markets (FMA, NZ$0 min) or Pepperstone (ASIC)** as the MT5/cTrader fallback — NZ-local or AU-regulated, algos permitted. Prefer **cTrader Open API** over MT5 Python on the Linux VPS (MT5 Python is Windows-only; the user's MT5 demo is MetaQuotes-Demo, usable for a Windows-hosted validation path).
3. **Avoid spread-only accounts for the primary deployment** — the ~1.2-pip round trip vs ~0.9 pip raw ECN is a ~30% cost increase on the dominant cost line.

**Spread filters for execution (add to risk manager):**
- Hard-reject if live spread > **2× rolling 60-minute median**.
- Hard-reject market orders in **21:50–22:10 GMT** (rollover) and the first **30 min of the weekly open**.
- Widen/relocate stops before scheduled high-impact events (NFP/FOMC/CPI) or flatten ahead of them.

---

### Open items to verify before live trading
- Exact *legal entity* each broker will onboard this NZ client under (FMA DI vs ASIC vs offshore) — check onboarding docs against the FMA register.
- Live swap tables per broker/pair (terminal → Specification) and whether the broker's negative side is marked up beyond interbank.
- Whether IBKR's FMA exemption materially restricts the account (client-money segregation) for retail FX.
- Real fill-quality data from paper trading to calibrate the slippage model.
