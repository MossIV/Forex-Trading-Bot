# NZ Regulatory, Tax, Legal & Account-Access Realities for a Retail Algo Forex Trader

**Status:** Research input to the build spec — not legal, tax, or financial advice.
**Author context:** New Zealand resident, retail; OANDA does not accept NZ clients; user holds an Interactive Brokers paper application and an MT5 demo.
**Confidence note:** Broker availability, FMA conditions, and tax thresholds change. Every claim below is dated and cited; re-verify before the spec locks in a broker.

---

## Executive summary — the "bottom line" for the build

1. **A retail individual trading their own money needs no FMA licence or registration.** NZ's licensing regime (Derivatives Issuer licence under the Financial Markets Conduct Act 2013) applies to firms that **issue derivatives to retail investors** or provide regulated services to others — not to a person trading their own account. The line the spec must never cross is **handling other people's money or offering a trading service**; doing that without a licence/FAP is where the legal risk begins.
2. **Only brokers that accept NZ residents matter — several big names do not.** **IC Markets and Saxo do not onboard NZ residents.** **Interactive Brokers, Pepperstone, IG, CMC Markets, and BlackBull do.** OANDA is out.
3. **A licensed-on-shore path exists and is safer:** FMA-licensed Derivatives Issuers (BlackBull, CMC Markets NZ, IG Australia's NZ licence, ThinkMarkets, Axi, Plus500AU, etc.) give NZ recourse (FSCL/FDRS dispute resolution, segregated client funds). Cross-border brokers (Pepperstone via ASIC, IBKR via its US entity) are legal but you rely on an overseas regulator.
4. **Avoid offshore high-leverage brokers** (Vanuatu/Seychelles/St Vincent). They are not illegal for a NZ resident to use, but the FMA explicitly warns you lose protections and may have no recourse. The bot should not be designed to depend on them.
5. **Forex profits are taxable in NZ, and there is no capital-gains escape hatch.** FX/CFDs are caught by the **financial arrangements rules (subpart EW, Income Tax Act 2007)** independently of intent, and an active trader is also "in business." Assume taxable income, mark-to-market obligations, ACC levy, and provisional tax.
6. **API/automation is broadly allowed on the MT4/MT5 platforms at the brokers above, but terms of service and technical limits bite** (EA enable flags, anti-manipulation clauses, IBKR API pacing limits). Account-closure risk for abusive strategies is real.
7. **Before the spec locks a broker, the user must confirm ~10 open questions** (listed at the end), the biggest being: on-shore FMA issuer vs cross-border, and the tax-classification position confirmed with an NZ accountant.

---

## 1. NZ regulatory position — does the trader need a licence?

**Who is regulated.** Under the FMC Act 2013, anyone who **makes a regulated offer of derivatives to retail investors** must hold an FMA **Derivatives Issuer (DI) licence**. Forex trading for profit is treated as derivatives trading, and "any person or business offering New Zealanders contracts linked to an exchange rate must hold a derivatives issuer licence" ([FMA — Derivatives issuers](https://www.fma.govt.nz/business/services/derivatives-issuers/); [FMA — Derivatives consumer page](https://www.fma.govt.nz/consumer/investing/types-of-investments/derivatives/)).

**Who is NOT regulated: the individual trader.** A retail individual trading their **own money on their own account** is not issuing derivatives to anyone and is not making a regulated offer. No FMA licence, no FSPR registration, and no financial advice licence is required. This is the ordinary "trading your own account" position and is the same in the UK/AU/EU.

**The bright line to watch.** Licensing/registration obligations attach when you:
- **issue derivatives or offer financial products to others** (DI licence), or
- **manage other people's money or provide a financial advice service** (Financial Advice Provider / DIMS regime), or
- **run a signal service, fund, or pooled vehicle**.

A personal forex bot trading only the operator's own capital is outside all three. **Recommendation for the spec:** build strictly single-account, single-owner, no third-party capital, no copy/signal distribution — that keeps the project outside the licensing perimeter. Any later decision to trade friends' money or sell signals changes the legal analysis entirely.

**Leverage/CFD restrictions — NZ vs ESMA/FCA/ASIC.** As of the most recent sources, **NZ has NO statutory leverage cap on retail derivatives.** The FMA consulted (11 June 2024, submissions closed 7 Aug 2024) on a proposed **standard condition 14** that would cap leverage: **30:1 major FX, 20:1 minor FX/gold/major index, 10:1 other commodities/minor index, 5:1 equities, 2:1 crypto** — aligning with UK/EU/AU ([FMA consultation page](https://www.fma.govt.nz/business/focus-areas/consultation/standard-conditions-for-derivatives-issuer-licences/); [FMA consultation PDF](https://www.fma.govt.nz/assets/Consultations/Standard-conditions-for-DI-licences-consultation-paper.pdf); [DLA Piper summary](https://www.dlapiper.com/en/insights/publications/2024/06/fma-consultation-on-standard-conditions-for-derivatives-issuer-licences)).
The condition is **not yet finalised/in force**; industry reporting in mid-2026 says the FMA is *expected* to introduce caps with possible carve-outs ([BusinessDesk](https://businessdesk.co.nz/article/markets/fma-likely-to-cap-leverage-on-retail-derivatives-with-carve-outs-for-safer-firms)). **Implication:** an FMA-licensed NZ broker can currently offer high leverage (some to 500:1), but the spec should **not hard-code a leverage assumption** that assumes this persists — assume it may be capped at 30:1 on majors within the life of the project.

---

## 2. Broker availability for NZ residents (algorithmic API)

| Broker | Accepts NZ residents? | Entity / licence for NZ | Algo/API support | Notes |
|---|---|---|---|---|
| **Interactive Brokers (IBKR)** | **Yes** (New Zealand listed as available) | Contracting entity is **Interactive Brokers LLC (US)**, operating in NZ under the **FMC (Interactive Brokers LLC) Exemption Notice 2025**, in force 21 Jul 2025–20 Jul 2030; client money held under **US** rules (Special Reserve Bank Accounts, not NZ trust accounts) | **Yes** — TWS API, Client Portal Web API, FIX; free trading API for clients | See [IBKR country list](https://www.interactivebrokers.com/en/accounts/open-account-country-list.php), [IBKR API](https://www.interactivebrokers.com/en/trading/ib-api.php), [FMA exemption notice](https://www.fma.govt.nz/business/legislation/secondary-legislation/exemptions/financial-markets-conduct-interactive-brokers-llc-exemption-notice-2025/). Spot FX 100+ pairs incl. NZD. Leverage governed by US margin (much lower than offshore MT5). |
| **Pepperstone** | **Yes** | NZ clients served **cross-border via Pepperstone Group Limited (ASIC AFSL 414530, Australia)** — **not FMA-licensed** for NZ retail | **Yes** — MT4/MT5 EAs, cTrader cBots, API trading, VPS | [Pepperstone](https://pepperstone.com/en); entity split per [commentfx](https://commentfx.com/brokers/pepperstone). Holds multiple licences (FCA, CySEC, etc.) but NZ onboarding is via ASIC entity. |
| **IC Markets** | **NO** | Restricted-country list explicitly includes **New Zealand** | n/a | [IC Markets legal docs](https://www.icmarkets.com/global/en/company/legal-documents): "Raw Trading Ltd does not provide services for residents of … New Zealand…"; AU entity ceased non-AU clients. **Exclude.** |
| **CMC Markets** | **Yes** | **CMC Markets NZ Limited**, FMA Derivatives Issuer licence, **FSP41187**, active since 12 Dec 2014; retail client money **segregated on trust in NZ banks** | **Partial** — MT4 available; **no public retail REST/FIX algo API** (proprietary + MT4) | [CMC NZ regulations](https://www.cmcmarkets.com/en-nz/regulations); [FMA licensed providers](https://www.fma.govt.nz/business/licensed-providers/cmc-markets-nz-limited/). Good if an MT4-EA strategy is acceptable. |
| **IG** | **Yes** | **IG Australia Pty Ltd**, FMA Derivatives Issuer licence **FSP684191**, active 9 Jul 2021 (also ASIC-regulated) | **Yes** — MT4, MT5, ProRealTime, L2 Dealer proprietary APIs | [CompareForexBrokers NZ](https://compareforexbrokers.com/nz). Broadest market access. |
| **BlackBull Markets** | **Yes** | **Black Bull Group Limited**, FMA Derivatives Issuer licence, **FSP403326**, active 12 Aug 2020; NZ clients get **FSCL** dispute resolution | **Yes** — MT4/MT5/cTrader EAs, VPS, API trading | [SMCM](https://smcm.io/live-brokers/blackbull); Auckland-headquartered, local entity. |
| **Saxo Bank** | **NO** | New Zealand added to restricted list effective 1 Jul 2024 | (OpenAPI exists but unavailable to NZ) | [investingintheweb — Saxo countries](https://investingintheweb.com/brokers/saxo-bank-countries/); [Saxo support](https://www.help.saxo/hc/en-us/articles/10611416570269-Which-countries-are-serviced-by-Saxo). **Exclude.** |
| **OANDA** | **NO** (given) | — | — | Excluded by user's own finding. |

Other FMA-licensed issuers that will open a NZ retail FX/CFD account include **ThinkMarkets (TF Global Markets (Aust) Ltd, FSP623289), Axi (AxiCorp, FSP518226), Plus500AU (FSP486026), EC Markets, Pacific Financial Derivatives, ACE Markets, Zero Markets** ([CompareForexBrokers — FMA regulated](https://compareforexbrokers.com/nz/fma-regulated)). The FMA register lists **16 derivatives issuers, 15 active** (read ~Sep 2026).

**Key structural point:** an **FMA DI licence can be held by an overseas-incorporated company** (IG Australia, AxiCorp, TF Global Markets are all Australian companies). What matters for recourse is whether the entity holds the **NZ derivatives issuer licence** and belongs to an **NZ dispute-resolution scheme** (FSCL or FDRS) — not whether the company is NZ-incorporated. Note: **NZ has no investor compensation scheme**, so segregated trust accounts are the main protection if a broker fails.

---

## 3. Offshore / high-leverage brokers — position and recommendation

**Is it legal?** A NZ resident using a Vanuatu/Seychelles/St Vincent broker to trade their own money is **not committing an offence**, and NZ law does not forbid it. But:

- **No NZ recourse.** The FMA's own consumer guidance: "If you deal with non-licenced providers you are missing out on important protections and may have no recourse if things go wrong" ([FMA derivatives page](https://www.fma.govt.nz/consumer/investing/types-of-investments/derivatives/)). Offshore entities are outside FSCL/FDRS, so there is **no NZ ombudsman to escalate to**.
- **Thin regulation.** Vanuatu's VFSC, for example, has **no leverage limits, no negative-balance-protection requirement, and no investor compensation scheme**; capital requirements are minimal (~NZ$65k bond) ([MoneyHub forex regulation](https://www.moneyhub.co.nz/forex-regulation.html)). Licences are revoked for non-compliance routinely (e.g. VFSC notice of intention to revoke a Vanuatu dealer licence for failure to maintain systems/insurance).
- **Withdrawal / counterparty risk.** The broker is your counterparty on OTC CFDs. The FMA regularly warns about offshore/unauthorised brokers that withhold client funds — e.g. the **SuperForex** warning (unregistered, not on the FSPR) ([FMA warning](https://www.fma.govt.nz/library/warnings-and-alerts/superforex)) and the Finance Group Corp (Vanuatu)/Cent Projects (Seychelles) case where funds were withheld ([Finance Magnates](https://www.financemagnates.com/forex/regulation/new-zealands-fma-warns-of-suspected-scam-and-unauthorised-broker)).
- **Tax does not change.** NZ taxes residents on **worldwide income**; using an offshore broker does not reduce tax and increases reporting/record-keeping complexity. (FATF/CRS-style information flow also makes these accounts increasingly visible.)

**Recommendation:** **Do not design the bot around an offshore high-leverage broker.** Use an on-shore FMA-licensed issuer or a well-regulated cross-border broker (IBKR/Pepperstone). If the strategy genuinely needs >30:1 leverage to be profitable, that is a **red flag about the strategy**, not a reason to pick a Vanuatu entity. High leverage + automated execution + thin regulation is the exact combination that turns a drawdown into an unrecoverable loss.

---

## 4. NZ tax treatment of forex trading

> **General information, not tax advice.** NZ operates a self-assessment regime; the trader is responsible for the position. **Confirm the classification and calculations with an NZ accountant before the spec commits to an account structure.**

**No capital gains tax — but that does not make trading tax-free.** NZ has no broad CGT, so genuine passive capital gains are generally untaxed. Active trading is caught anyway, via two independent routes:

**(a) Intention / business tests (Income Tax Act 2007).** Property bought with the **dominant purpose of resale at a profit** is taxable (s. CB 4/CB 5), and a **business** of trading is taxable as business income (s. CB 1/CB 3). IRD weighs the whole picture — no single bright-line test: intention at acquisition; **frequency and volume**; **holding period**; **time and effort**; **systematic approach** (a trading plan, indicators, an EA, a journal); and **whether money was borrowed**. For forex this is close to automatic: the whole point is to profit from price moves ([Hatch — trader vs investor](https://help.hatchinvest.nz/en/articles/5101482-what-is-a-share-dealer-trader); [Become Wealth](https://www.become.nz/articles/trade-or-invest)).

**(b) Financial arrangements rules (subpart EW, ITA 2007) — the forex-specific catch.** FX contracts, CFDs, futures and most derivatives are **"financial arrangements."** Their income/expenditure is taxed under the FA rules **regardless of intent**, on an accrual (spreading) basis ([IRD IS 20/07 — FA rules](https://taxtechnical.ird.govt.nz/-/media/project/ir/tt/pdfs/interpretation-statements/is-20-07.pdf)). This is why "I'm an investor, not a trader" does not save a forex trader the way it can save a share investor.

**Unrealised vs realised — the important nuance.** Commentary often claims forex is **mandatorily marked-to-market every 31 March**. That is the accrual-basis default, but many retail individuals are **"cash basis persons" (CBP)** under the FA rules and therefore account on a **cash (realised) basis**. The CBP thresholds (must be under all relevant limits) are: **NZ$100,000** income-and-expenditure threshold; **NZ$1m** financial-arrangement threshold; **NZ$40,000** deferral threshold ([IRD IS 22/05 — cash basis persons](https://taxtechnical.ird.govt.nz/-/media/project/ir/tt/pdfs/interpretation-statements/2022/is-22-05.pdf)). A small retail account will usually sit under these, so **realised P&L is the practical measure** — but this must be confirmed, and a larger account or a different structure can flip it to accrual/mark-to-market. The spec's tax-reporting module should therefore be **able to output both realised P&L and a 31-March mark-to-market position**, and let the accountant decide.

**Swap / rollover interest.** The interest built into a rolling FX position is part of the **consideration of the financial arrangement** and is treated under the FA rules — assessable if received, deductible if paid, on the applicable basis. It is not "notional" for tax; it must be captured from broker statements.

**Leverage and frequency.** Both push harder toward **(i) "in business"** and **(ii) cash-basis thresholds being exceeded**. A high-frequency, leveraged, systematic EA-driven account is the textbook "business trader."

**FIF rules — only where relevant.** The **FIF rules do NOT apply to forex/CFDs** (those are financial arrangements). FIF is relevant only if the account also holds **offshore equities/funds**: once total *cost* of FIF interests exceeds **NZ$50,000** (proposed to rise to **NZ$100,000 from 1 April 2026, subject to legislation**), FDR (5% of opening value) or CV applies ([nztax.tools FIF summary](https://nztax.tools/tax-insights/sharesies-hatch-under-50k-fif-de-minimis-nz); [Become Wealth](https://www.become.nz/articles/trade-or-invest)). If the bot is **forex-only**, FIF is out of scope.

**Consequences if classified as a business trader:**
- Net trading profit is **self-employment/other income on the IR3**, taxed at marginal rates (10.5%→39%; 33% band $78,101–$180,000).
- **ACC earners' levy** applies to self-employed trading income — **1.67%** on liable earnings (capped) for 2025/26 ([TradeLog NZ](https://tradelog.nz/blog/nz-trader-tax-guide-2026)).
- **Provisional tax** once residual income tax exceeds **NZ$5,000** in a prior year.
- **Losses** offset other income in-year and carry forward indefinitely.
- **GST:** trading P&L is GST-exempt financial services; but if turnover from a *service* (signals/courses) exceeds $60,000 registration may be required.
- A **company** (28% flat) is an option for high earners — but losses trap in the company and dividends top up to marginal rates. Get advice.
- **Record-keeping:** business records kept **7 years**; convert each trade to NZD at the **RBNZ mid-rate for the trade date** ([TradeLog NZ](https://tradelog.nz/blog/nz-trader-tax-guide-2026)).

---

## 5. Practical compliance / operational duties for a solo algo trader

- **Record-keeping (IRD):** keep 7 years of trade logs, broker statements, fee/commission records, RBNZ rates used, expenses (VPS, data feeds, platform subscriptions, home-office share), and the reasoning behind the trader/investor classification. NZ is **self-assessment** — the burden of proof is on the trader.
- **AML/CFT context when opening accounts:** the broker is the reporting entity, not the customer. Under the **AML/CFT Act 2009** a NZ reporting entity must collect and verify your **full name and DOB** (and address) via standard CDD, using the **Identity Verification Code of Practice** — the IVCOP 2026 commenced 1 July 2026 ([DIA IVCOP 2026](https://www.dia.govt.nz/diawebsite.nsf/Files/AML-CFT-2026/$file/AML-CFT-Identity-Verification-Code-of-Practice-2026-a.pdf); [DIA AML/CFT Programme Guidance 2026](https://www.dia.govt.nz/diawebsite.nsf/Files/AML-CFT-2026/$file/AMLCFT-Programme-Guidance-2026.pdf)). Expect photo ID + proof of address + source-of-funds questions on larger deposits. Offshore brokers may ask for certified documents. **The trader's obligations as a customer are minimal** — you do not run an AML programme unless you become a provider.
- **Cross-border (AU/NZ) relevance:** with NZ clients, an AU (ASIC) entity applies ASIC rules; funds may sit in AU bank trusts. This is a legitimate protection difference to weigh against an on-shore FMA issuer.
- **Market conduct:** the FMC Act's market-manipulation and insider-trading provisions apply to individuals, and **automated execution does not exempt you** — layering/spoofing, quote-stuffing against a venue, or exploiting stale/erroneous prices can be misconduct and will also breach broker terms. Spot OTC FX is largely outside NZ's licensed-market conduct regime, but the broker's ToS is the binding rule. **Design the bot to be plainly non-manipulative.**

---

## 6. What else can bite — broker ToS, rate limits, account closure

- **Automated trading is allowed but not unconditional.** MT4/MT5 brokers (Pepperstone, IC Markets, BlackBull, CMC) support EAs; some **activate live accounts with algo trading disabled by default** (MT5 error **4752** "Trading by Expert Advisors prohibited" / client-side "Algo Trading" toggle) ([MQL5 forum](https://www.mql5.com/en/forum/124140); [TradeAdapter FAQ](https://tradeadapter.com/faq/error4752-10027-trading-by-expert-advisors-prohibited-autotrading-disabled-by-client-terminal)). The spec must assume EAs/algos are **off until explicitly enabled** and handle the return code cleanly.
- **Prohibited / restricted practices.** Brokers commonly prohibit or restrict **latency arbitrage, abusive HFT, price/data-error exploitation, account sharing, and any strategy deemed manipulative**, and hold the operator liable for bot behaviour. Breach = **account closure and forfeiture of profits** in some ToS.
- **API rate limits.** IBKR: **10 requests/second** per authenticated Web API session ([IBKR Web API docs](https://www.interactivebrokers.com/campus/ibkr-api-page/web-api-trading/)); **TWS API ~50 msg/sec**; **FIX ~250 msg/sec in IB Gateway** ([IBKR pacing docs](https://www.interactivebrokers.com/docs/tws-api/doc/pacing-limitations/introduction)); historical-data limits include max 50 simultaneous requests and no identical request within 15s ([IBKR historical limitations](https://interactivebrokers.github.io/tws-api/historical_limitations.html)). The bot must implement **client-side throttling**.
- **Market-data entitlements:** real-time FX/tick data may require a subscription; delayed/free feeds can make backtests unrepresentative.
- **VPS/uptime:** EAs need a continuously-running host; a local Windows box is a single point of failure. (Operationally relevant, not a legal issue.)
- **Account closure / re-verification:** inactivity fees (IBKR has none, but others do), periodic CDD refresh, and closure for ToS breach are all real. The bot must **detect and report auth/permission failures**, not silently retry forever against a suspended account.

---

## 7. Questions the user must answer or confirm before the spec is final

1. **On-shore vs cross-border broker:** is the priority FMA-licensed recourse (BlackBull/CMC/IG NZ) or feature/API fit (IBKR/Pepperstone cross-border)? This choice changes funding, protection, and dispute routes.
2. **Platform vs API:** does the strategy need a true programmable API (IBKR), or is an MT4/MT5 EA sufficient (BlackBull/CMC/IG/Pepperstone)?
3. **Account structure:** personal account vs company vs trading entity — has an NZ accountant signed off? (Affects tax rate, loss offset, ACC, provisional tax.)
4. **Tax classification:** has the accountant agreed the trader-vs-investor / cash-basis-person position, and confirmed whether the account is realised-basis or accrual (mark-to-market at 31 March)?
5. **Leverage assumption:** what leverage does the strategy actually need, and is it compatible with a possible future FMA **30:1 major-FX cap**? (Do not lock in an assumption of 500:1.)
6. **Instrument scope:** forex-only (FIF irrelevant) or will the account also hold offshore equities/ETFs (FIF $50k/$100k de minimis triggers)?
7. **Data costs & entitlements:** which real-time feed/subscription is required, and is it budgeted?
8. **Record-keeping pipeline:** does the bot persist per-trade NZD conversions at RBNZ mid-rate and a 31-March valuation export?
9. **ToS compliance review:** has the chosen broker's client agreement / order-execution policy been read for automated-trading, anti-manipulation, and rate-limit clauses?
10. **Growth path:** if the plan later includes trading others' money or selling signals, the user must revisit licensing (DI / FAP) **before** doing so — the current no-licence position depends on staying single-owner.
