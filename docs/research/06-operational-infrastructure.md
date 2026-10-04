# 06 — Operational & Infrastructure Requirements

**Scope:** running the forex bot 24/5 unattended, where it runs, how it survives failure,
time/market-calendar correctness, observability, secrets, disaster recovery, and go-live.
**Status:** research deliverable feeding the build spec. Figures verified Oct 2026.

---

## Executive summary

The single hardest operational fact about this project is unchanged from the spec:
**the official `MetaTrader5` Python package is Windows-only** — it speaks to the MT5
terminal over Windows named pipes (IPC), and the terminal must be running and logged in
([MQL5 docs](https://www.mql5.com/en/docs/python_metatrader5)). Interactive Brokers has no
such constraint: IB Gateway is a Java socket server, and `ib_async` runs natively on
aarch64 Linux, which is exactly what the user's Oracle Cloud ARM VPS is.

The user's existing box is an **Oracle Cloud Always Free Ampere A1** instance. Note that as
of **15 June 2026 Oracle halved the Always Free ARM allowance** from 4 OCPU / 24 GB to
**2 OCPU / 12 GB (tenancy-wide)**, and began enforcing it on **18 August 2026** — instances
over quota are disabled, then deleted after 30 days. The user's 2 vCPU / 12 GB is already
at the new ceiling ([Oracle docs](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm),
[sourcefeed](https://sourcefeed.dev/a/oracle-claws-back-half-of-clouds-best-free-tier)).
Separately, Oracle may **reclaim instances whose 95th-percentile CPU, network and memory
use all stay under 20% over a 7-day window** — a monitoring keepalive is therefore not
optional on this host.

**Recommendation:** target **IB-on-Linux on the existing Oracle ARM box first**, keep the
broker-adapter abstraction genuinely broker-agnostic, and treat MT5-on-Windows as a
second deployment target (a paid Windows VPS) validated later. Cost of the minimal viable
deployment is **≈ $0–$15/month** depending on whether you stay on Oracle free tier or buy a
small Windows VPS for MT5, plus broker commissions. None of this cost matters if the bot
isn't profitable — see the cost table's honest note at the end.

---

## 1. Hosting options compared

| Option | What it is | Marginal monthly cost | Reliability | MT5 implication |
|---|---|---|---|---|
| **Oracle Cloud Always Free ARM** (user has this) | 2 OCPU / 12 GB Ampere A1, Ubuntu ARM64, 200 GB block, 10 TB egress | **$0** | Medium: no SLA, ARM capacity scarce, **idle reclaim** if all of CPU/net/mem <20% for 7 days; capacity was cut mid-2026 | **Cannot run MT5 natively** (x86 Windows binary). Runs IB Gateway + `ib_async` natively |
| **Small Linux VPS** (Hetzner CAX11/CX22) | 2 vCPU / 4 GB, x86 or ARM | **~€3.79–4.15/mo** | High: real SLA, hourly billing, no reclaim | Same as above unless x86 + Wine (see §2) |
| **Small Windows VPS** (for MT5) | Windows Server, 2 GB / 2 vCPU, RDP | **~$7–13/mo** (e.g. $6.99 entry, $11.95 typical) | Medium-high; Windows licence included; some providers are hobby-grade | **Native MT5** — the only officially supported path; needs GUI/RDP for terminal setup |
| **Mini-PC / Raspberry Pi at home** | Own hardware, runs 24/7 under a desk | **$0 marginal** + electricity (~$3–8/mo) + ISP | **Lowest**: home power/ISP outages are the reliability ceiling; residential IP may be flagged by brokers; no remote reboot without a smart plug | Pi is ARM64 → IB only; mini-PC (x86 Windows) could run MT5 |

Sources: [Hetzner pricing](https://deploywise.dev/compare/hetzner-vs-vercel) (CX22 €4.15/mo),
[Windows VPS pricing](https://digirdp.com/cheap-windows-vps) ($6.99–17.99/mo),
[Oracle Always Free](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm).

### Latency: does the VPS region matter?

**For H1/D1 strategies, no — and it is worth understanding why.** What matters for a
bar-driven bot is *when you act relative to the bar close*, not how many milliseconds the
order takes to reach the broker. On an H1 bar:

- The bar closes on a wall-clock boundary. The bot polls/streams and detects the close,
  then computes signals and submits an order. That pipeline takes **tens of milliseconds to
  a couple of seconds** even from a distant region.
- A bar is 3,600,000 ms long. A 200 ms vs 40 ms network round-trip is a **~0.005% shift in
  entry timing** — utterly drowned by normal spread and slippage, which are measured in
  pips, not milliseconds.

Latency only becomes first-order for **sub-second/scalping** strategies or for strategies
that must enter *at* the tick that printed on the close. Those are explicitly out of scope
(spec §1.2: "no high-frequency/sub-second scalping"). So the Oracle region does not need to
be co-located with the broker's servers for this bot; **clock accuracy** (§5) matters far
more than network milliseconds. The one place latency bites operationally is *connection
re-establishment* after a broker-side reset — a slow path can leave you disconnected longer,
which is a supervision problem, not a strategy problem.

---

## 2. The MT5-on-Windows vs IB-on-Linux architectural fork

### Operational consequences of each

| Concern | MT5 on Windows | IB Gateway on Linux/ARM |
|---|---|---|
| **Runtime environment** | Windows Server + MT5 terminal GUI + Python | Linux + Java (IB Gateway) or native ARM `ib_async` |
| **Headless?** | Terminal is a GUI app; on Linux must run under **Wine + Xvfb** or a Docker/VNC image (e.g. `mt5linux`, `headless-mt5`) — officially unsupported, quirky | IB **explicitly does not support a truly headless session without a GUI**; you run it under Xvfb/VNC. It is a lighter app (~40% fewer resources than TWS) |
| **Interactive dependency** | None after initial login + "Algo Trading" enable; but terminal restarts can silently drop the trade session | Requires a **daily automated restart**; IBC (`AutoRestartTime`) or the GNZSNZ `ib-gateway-docker` image handles it. **Must be fully shut down at least once during Sunday** or IBKR invalidates auto-restart credentials |
| **IPC flakiness** | Named-pipe IPC can silently fail; every call must be checked with `mt5.last_error()`, and connection health verified via `mt5.terminal_info()` not a cached flag | TCP socket to 127.0.0.1:4001/4002; reconnection is well-understood, `ib_async` re-syncs state on reconnect |
| **Auth durability** | MT5 login is stored in the terminal profile; survives restarts | Credentials encrypted in IBC's autorestart file; occasional forced 2FA re-login (rare) |
| **ARM64 support** | No — x86 Windows binary; Wine on ARM is not viable | Yes — native aarch64 |

Sources: [IB Gateway docs](https://www.interactivebrokers.com/docs/tws-api/doc/architecture/the-trader-workstation/the-ib-gateway)
(daily restart, no headless), [IBC issue #290](https://github.com/IbcAlpha/IBC/issues/290)
(Sunday shutdown requirement), [ib-gateway-docker-aarch64](https://github.com/queensberry-research/ib-gateway-docker-aarch64),
[ib_async](https://github.com/ib-api-reloaded/ib_async) (v2.1.0, Dec 2025, actively
maintained by Matt Stancliff since ib_insync's author died in 2024).

### Recommendation: **target IB-on-Linux first**

Reasoning, in priority order:

1. **It runs on hardware the user already owns, for $0.** The Oracle ARM box is idle
   otherwise. MT5 would force a new paid Windows VPS.
2. **No Wine layer to debug.** The MT5-under-Wine path is a known risk area (spec §6 Path
   B); starting there adds an unsupported compatibility layer *on top of* an
   already-fiddly stateful terminal.
3. **IB's operational model is more predictable** — a documented daily restart is easier to
   design around than an undocumented terminal that may or may not have kept its session.
4. **`ib_async` is alive.** v2.1.0 shipped Dec 2025 with active CI; `ib_insync` is
   effectively frozen.

Caveats to accept honestly: IB's **IDEALPRO minimum order is 20,000 units of the base
currency** (e.g. EUR 20,000, USD 25,000) and commissions are **0.20 bp with a $2.00 minimum
per order** ([IBKR commissions](https://www.interactivebrokers.com/en/pricing/commissions-spot-currencies.php),
[order sizes](https://www.interactivebrokers.com/en/trading/forexOrderSize.php)). That
minimum order size is a *real constraint on position sizing* for a small account and must
feed back into the risk config, not just operations. MT5 demo/live accounts allow much
smaller minimum lots.

### What "broker-agnostic" actually requires operationally

It is not enough to have a `BrokerAdapter` ABC. To be *operationally* broker-agnostic:

- **No broker-specific types leak upward.** Timestamps, prices and position identifiers are
  normalized in the adapter, not in the orchestrator.
- **Session/holiday logic lives outside the adapter** (a shared market-calendar module), so
  switching brokers does not switch calendars silently.
- **The supervisor must be broker-neutral.** A Windows Scheduled Task or an NSSM service for
  MT5 and a systemd unit for IB must both be able to run the *same* entry point
  (`forex_bot.py --mode run`) with only config differing.
- **State/DB schema carries a `broker` column** so an audit trail from a MT5 run is never
  confused with an IB run.
- **Secrets are named per broker** (`MT5_PASSWORD` vs `IB_PASSWORD`) so one host never needs
  the other's credentials.
- **The adapter contract includes a `health()` returning broker-neutral connection state**,
  because "connected" means different things on each side.

---

## 3. Reliability engineering

### 3.1 Process supervision — a bare `python bot.py` is not acceptable

A foreground `python bot.py` dies with the SSH session, does not come back after reboot,
and gives no crash-loop protection. Required behaviour:

- **Linux:** a `systemd` service with `Restart=always`, `RestartSec=10`, and
  `StartLimitIntervalSec`/`StartLimitBurst` to cap crash loops (systemd's own docs; see
  [docker vs systemd restart notes](https://www.dash0.com/faq/how-to-start-docker-containers-automatically-after-reboot)).
  Optionally `Type=notify` + `WatchdogSec=60` so a **hung** process (not just a dead one) is
  killed and restarted via `sd_notify("WATCHDOG=1")`
  ([systemd watchdog guide](https://oneuptime.com/blog/post/2026-03-02-how-to-configure-systemd-watchdog-for-service-health-checks-on-ubuntu/view)).
- **Windows:** **NSSM** (or WinSW) so the bot is a real Windows service that starts at boot
  before login, survives logouts, and auto-restarts with a delay
  ([NSSM overview](https://windowsforum.com/news/turn-windows-desktop-into-a-resilient-automation-server-with-nssm.390975/latest)).
  A **Windows Scheduled Task** with "restart on failure" is the fallback but is weaker
  (session isolation quirks, no true service semantics).
- **Docker:** `--restart unless-stopped` on the bot container *and* on any IB Gateway
  container; this is the right default for long-running services
  ([Docker restart policies](https://oneuptime.com/blog/post/2026-01-16-docker-restart-policies/view)).
  Do **not** set `restart: always` if you ever want a manual `docker stop` to stick.

The supervisor must restart the **whole bot process**, not just the connection thread — a
process that has lost its broker session and can't recover should exit non-zero and let the
supervisor give it a clean slate.

### 3.2 Health-check / heartbeat design

Two distinct liveness signals, both required:

1. **Internal health loop** (already in spec §3.7): every N seconds assert broker connected
   (`mt5.terminal_info()` / `ib.isConnected()`), DB writable, and **last-bar-received
   recency** within tolerance *for the current timeframe while the market is open*.
2. **External heartbeat** to a dead-man's-switch service (e.g. **Healthchecks.io** free
   tier) — a periodic HTTPS ping. If pings stop, the external service alerts the user. This
   is what catches "the whole VPS is down," which no on-box watchdog can catch.

On the Oracle free tier the external ping is *doubly* useful: it is also the network
activity that helps keep the instance out of the <20% idle-reclaim bucket.

### 3.3 Graceful shutdown and mid-flight order safety

- Handle `SIGTERM`/`SIGINT` (and on Windows the service stop signal): stop accepting new
  signals, **wait for any in-flight order to reach a terminal state** (filled/rejected/
  timeout), persist state, then exit 0.
- Never exit while an order is unacknowledged. A hard kill mid-`order_send` is exactly the
  scenario §3.5's reconciliation exists to clean up, but preventing it is cheaper.
- Set a bounded shutdown grace period (e.g. 30 s); if an order can't be resolved, log it
  loudly and let the supervisor restart the process, which then reconciles.

### 3.4 Clock synchronisation (NTP)

Bar-close logic is *definitionally* wall-clock dependent: "act on the new H1 bar" means
"detect that the clock crossed HH:00:00 server/broker time." If the box clock drifts:

- Bar boundaries fire early/late → duplicate or **missed** bar processing.
- Order timestamps and audit records misalign with broker fills.
- DST/session logic miscomputes.

Requirements: run an NTP client (**chrony**, or `systemd-timesyncd` where an external daemon
isn't warranted), with `makestep 1 3` so a large initial offset is corrected fast, and
**alert if `chronyc tracking` reports an offset beyond ~100 ms**
([chrony FAQ](https://chrony-project.org/faq.html),
[Ubuntu chrony guide](https://oneuptime.com/blog/post/2026-01-07-ubuntu-time-synchronization-ntp-chrony/view)).
Also store and compare **broker server time vs local time** in the heartbeat — a divergence
is an early warning of a clock or broker problem.

### 3.5 Automatic reconnection with backoff

Every broker call is wrapped with retry + timeout (spec §3.1). The operational rules:

- Reconnect with **exponential backoff + jitter** (e.g. 1s, 2s, 4s… capped at 60s), never a
  tight retry loop.
- Distinguish **transient** (requote, timeout) from **fatal** (bad credentials, account
  disabled). Fatal → alert and stop; transient → retry.
- After any reconnect, **always re-query full state** (positions, open orders, account) and
  reconcile against the local DB before trading resumes.

### 3.6 Idempotency at the process level — restart mid-order

The dangerous case: the process crashes *after* it sent an order but *before* it recorded
the result. Required behaviour:

- Every order carries a **client-side unique ID** (spec §3.5). IB's Web API exposes exactly
  this as **`cOID`, which must be unique for 24 h** — use the same field semantics for MT5
  via the `comment`/magic number.
- On startup, the reconciliation step queries the broker for recent orders and matches by
  ID: if the intent is already live, adopt it; if it never landed, either resend (idempotent
  ID prevents duplicate) or mark failed; never blindly resubmit.
- The **state DB is the source of truth for intent**; the broker is the source of truth for
  reality. Startup reconciles the two and refuses to trade until they agree.

---

## 4. Market-calendar and timezone handling

- **Trading week:** retail FX runs **Sunday ~17:00 to Friday ~17:00 New York time**
  ([OANDA](https://www.oanda.com/bvi-en/cfds/hours-of-operation/),
  [Babypips](https://www.babypips.com/tools/forex-market-hours)). Note OANDA shows a 6-minute
  break 16:59–17:05 NY and an extra NZD break. The scheduler must be **closed** outside this
  window — polling and "stale data" alerts must be suppressed, or the bot will false-alarm
  every weekend.
- **DST transitions** are the classic bug source. The market boundary is defined in
  **America/New_York**, not UTC. Twice a year the UTC time of the open/close shifts by an
  hour. **Rule: compute session boundaries in the broker/exchange's exchange-timezone
  (`America/New_York`) and convert to UTC via a tz library (`zoneinfo`), never by hardcoding
  UTC hours.** The MT5 *server* time (GMT+2/+3 depending on DST) is a third clock — normalize
  everything to UTC internally and convert only at the broker boundary.
- **Broker holidays:** FX has a handful of low-liquidity holidays (e.g. Christmas/New Year,
  some national holidays) when markets are closed or spreads blow out. Maintain a
  **config-driven holiday list per broker** rather than hardcoding; treat a holiday as
  "market closed" for the scheduler and suppress stale-data alerts.
- **Defining the "trading day" for the daily-loss-limit:** this must be defined **in the
  same exchange timezone used for the session** (e.g. the day rolls at the New York FX open
  or at a fixed NY midnight), **not** at local UTC midnight and **not** at the VPS's local
  midnight. Roll the daily loss counter at that boundary so "a day's loss" is a coherent,
  reproducible window across DST changes. Persist the rolling window's start/end in the DB.

---

## 5. Observability

### Logging

- **Structured JSON lines** (one object per line) to a rotating file, with stable keys:
  `ts` (UTC ISO-8601), `level`, `event`, `strategy_id`, `symbol`, `order_id`,
  `client_order_id`, `reason`, `latency_ms`. Ship to stdout as well for systemd/journald.
- **Retention/rotation:** rotate daily, compress, keep **≥ 90 days local** and ship a copy
  off-box (§6). Audit trail must survive a VPS loss.
- Log **rejected signals with reasons** and **every risk decision**, not just executions — a
  rejection log is how you tell a strategy bug from a risk-manager bug.

### Metrics worth emitting

Equity, open exposure (per symbol/currency/strategy), daily P&L, rolling drawdown, win rate,
avg R-multiple, profit factor, **execution slippage (requested vs fill price)**, broker
connection uptime, last-bar age, heartbeat age, order latency. These back both alerting and
the deferred dashboard.

### Alerting channels and the page-vs-log line

Use **Telegram** (free Bot API) as the primary channel; email/SMTP as backup. The critical
design decision is what **pages** the user (wakes them) vs what is merely logged or
digested:

| MUST page (act now) | Merely logged / daily digest |
|---|---|
| Kill-switch tripped (daily loss / max drawdown) | Individual signal generated |
| Bot unresponsive / heartbeat missed > N min | Individual order filled normally |
| Broker connection lost > N min **during market hours** | Per-trade P&L |
| Unhandled exception / crash-loop detected | Daily summary digest |
| Clock offset > threshold, or broker-vs-local time divergence | Info-level reconnect events |
| Position opened without a stop-loss (should be impossible — alarm if it isn't) | Backtest/report completion |

### "Market closed" vs "bot is dead"

This is the single most important observability distinction. The **market-calendar module
is the oracle**: the heartbeat/health logic asks "is the market open right now?" before
judging staleness. If closed → state is `MARKET_CLOSED`, no alert, display shows a green
"healthy, sleeping" status and the next open time. If open and no bar in tolerance → state
is `DEGRADED` → alert. The external dead-man's-switch (heartbeat) is *separate*: it pings
regardless of market state, so "VPS down on a Sunday" still pages. Encapsulate the health
verdict in a single function that returns `HEALTHY | MARKET_CLOSED | DEGRADED | DEAD`
so every caller agrees.

---

## 6. Data, secrets, and disaster recovery

### Secrets

- **Never in git.** `.env` is gitignored; `config.example.yaml` is the template. The repo
  already does this — keep it.
- Read secrets from **environment variables** injected by the service manager (systemd
  `EnvironmentFile=`, NSSM's environment block) or a secret store. The service file itself
  (which may live in the repo) must contain only *references*, not values.
- Rotate broker passwords and the Telegram token if a host is suspected compromised.
- Least privilege: run the bot as a dedicated non-root user; the Oracle box should not need
  sudo at runtime.

### State DB backups and restore drills

- SQLite DB (`data/forex_bot.db`) plus the log file are the **audit trail and the risk
  manager's memory**. Back them up on a schedule (e.g. hourly `sqlite3 .backup` + daily full)
  to **object storage off the VPS** (Oracle Always Free includes 20 GB object storage;
  a second small bucket or any cheap S3-compatible store works).
- A backup you have never restored is not a backup: **perform a restore drill** — rebuild a
  test instance from the latest backup and confirm the bot can start, reconcile state, and
  produce the same equity curve. Do this once before go-live and quarterly after.

### Remote log shipping

- Ship JSON logs off-box continuously (e.g. to object storage or a log host). If the VPS
  dies, the audit trail must not die with it. Oracle provides 10 TB/mo egress — shipping
  logs is practically free.

### Disaster recovery — VPS dies with open positions

The operator runbook when the host is gone:

1. **Don't panic-close from the phone first.** Open positions at the broker are already
   protected by their **stop-losses** (mandatory per spec §5) — the bot being down does not
   make them naked.
2. **Reach the broker directly** (MT5 mobile / IBKR app or web) and confirm position state
   and that SL/TP are attached. Only intervene manually if a position lacks a stop.
3. **Stand up a new host** (Oracle console rebuild is ~10 minutes once the steps are
   scripted; a fresh IB Gateway login may need 2FA).
4. **Restore the state DB from the latest off-box backup** and start the bot in **paper mode
   first** to confirm it reconciles to the broker's live position state.
5. **Reconcile, then resume.** The bot must adopt orphaned broker positions, not re-open
   them (idempotency IDs, §3.6).
6. Post-incident: note the gap in coverage in the audit log before resuming.

Because the whole host is treated as **disposable-but-replaceable**, the provisioning steps
must be **scripted** (a bootstrap script / Ansible / Docker compose) rather than hand-typed,
or the 10-minute rebuild becomes an afternoon.

---

## 7. Go-live runbook (ordered checklist)

1. Code complete; unit/integration tests green (`pytest`); config validates
   (`forex_bot.py --mode validate`).
2. Backtest + walk-forward validated on the shipped strategies.
3. **Paper-trading soak test on the real host**: run IB (or MT5) in paper mode **unattended
   for the minimum 2–4 weeks** (spec §8). Gate: no unexplained gaps, clean weekend handling,
   reconnection verified by physically dropping the network.
4. **Chaos pass**: kill the broker terminal, restart the VPS, feed a malformed bar — confirm
   the supervisor restarts the bot and it reconciles without duplicate orders.
5. Clock check: chrony synchronised, offset alert armed.
6. Backups running; **one successful restore drill completed**.
7. External heartbeat armed (dead-man's switch); Telegram alerts tested end-to-end (send a
   synthetic kill-switch alert and confirm it arrives).
8. Secrets in the environment/secret store only; confirm `git log` has no credentials.
9. Verify **exchange-timezone session boundaries** and a DST transition in a simulated test.
10. Go live at **minimum position sizing**, kill-switch thresholds set **tighter** than
    long-run targets (e.g. daily loss 1.5%, max DD 5%).
11. **First-week watch list:** every heartbeat gap, every reconnect, first weekend
    open/close behaviour, slippage vs backtest assumptions, kill-switch never tripped,
    equity curve sanity, DB growth.
12. Only after a clean unattended month, relax thresholds toward long-run targets — slowly.

### Manual kill-switch procedure

Independent of the bot's own control flow (spec §11):

- **Preferred:** a standalone script (`scripts/kill_switch.sh`) that connects directly to the
  broker API, **closes all positions and cancels all orders**, and writes a
  `TRADING_HALTED` sentinel that the bot checks on startup and in its loop. It must work even
  if the main process is hung.
- **Fallback:** the broker's own mobile/web UI — close positions by hand.
- On Windows/MT5 the same thing via a short Python script using the `MetaTrader5` package.
- Document the exact URL/command in the README so it can be executed from a phone in an
  emergency. Test it once (on paper) before trusting it.

---

## 8. Cost summary — minimal viable deployment

| Item | Choice | Monthly cash cost | Notes |
|---|---|---|---|
| Compute | Oracle Always Free ARM (existing) | **$0** | 2 OCPU / 12 GB; idle-reclaim risk; no SLA |
| Compute (MT5 alternative) | Small Windows VPS | **~$7–13** | Only if targeting native MT5 |
| Optional second Linux VPS | Hetzner CAX11/CX22 | **~€3.79–4.15** | For redundancy/off-box tooling |
| Market data | IBKR spot FX subscription / Yahoo (paper) | **$0–~$10** | IBKR FX data fees vary by account; Yahoo free for paper mode |
| Alerts | Telegram Bot API | **$0** | Free |
| Heartbeat / uptime monitor | Healthchecks.io free tier | **$0** | ~20 checks free |
| Off-box backup storage | Oracle Object Storage free (20 GB) | **$0** | 10 GB standard + 10 GB IA |
| Log shipping | Oracle egress (10 TB/mo free) | **$0** | Practically free |
| Broker commissions | IB IDEALPRO 0.20 bp, **$2 min/order** | **variable** | Material: many small orders hit the $2 floor |
| **Total (IB on existing Oracle)** | | **≈ $0–$10/mo** | |
| **Total (MT5 on Windows VPS)** | | **≈ $7–23/mo** | |

**Honest note:** this infrastructure cost is trivial — **tens of dollars a month at most**.
It buys *availability and auditability*, not profit. The real costs of this project are
(a) the development and validation time before go-live, and (b) **losses if the strategy is
not actually profitable** — a losing strategy that costs $0/mo to run still loses money every
week it trades. The IBM $2/order minimum is also a genuine drag for a small account and
should be modelled in the backtester's cost assumptions, not discovered live.

---

## 9. Implications for the build spec

Concrete operational requirements the build spec must encode:

- **OR-1** — A `MarketCalendar` module is a first-class component: exchange-timezone session
  boundaries (`America/New_York`), per-broker holiday lists, DST-correct, and the single
  oracle for "is the market open?" used by both the scheduler and the health checker.
- **OR-2** — A broker-neutral `health()` on the adapter returning
  `HEALTHY | MARKET_CLOSED | DEGRADED | DEAD`, used by the orchestrator's health loop.
- **OR-3** — Supervisor artifacts shipped in-repo: a **systemd unit** (`Restart=always`,
  `RestartSec`, `WatchdogSec`, `EnvironmentFile=`), an **NSSM install script**, and a
  **docker-compose** with `restart: unless-stopped` for the bot and IB Gateway.
- **OR-4** — A **dead-man's-switch heartbeat** that pings an external service every N minutes,
  independent of market state.
- **OR-5** — **NTP check + alert**: verify chrony offset < 100 ms and compare broker server
  time to local; expose both as metrics.
- **OR-6** — **Idempotent startup reconciliation**: on every start, query broker state, match
  by client order ID (IB `cOID` semantics), adopt orphaned positions, and refuse to trade
  until local DB and broker agree.
- **OR-7** — **Graceful shutdown** handler that drains in-flight orders within a bounded
  grace period and persists state before exit.
- **OR-8** — The `daily_loss_limit` window must roll at a **configurable exchange-timezone
  boundary**, persisted, not at UTC/local midnight.
- **OR-9** — **Structured JSON logging** with a documented key schema, daily rotation,
  ≥90-day local retention, and **off-box shipping** configured.
- **OR-10** — **Secrets exclusively via environment/secret store**; config file contains
  references only; CI must fail if a secret pattern appears in tracked files.
- **OR-11** — **Automated off-box DB + log backup** plus a documented, tested **restore drill**.
- **OR-12** — A standalone **manual kill-switch script** (flatten + halt sentinel) that works
  independently of the main process, documented in the README.
- **OR-13** — **Backtester cost model** must include broker-specific commission minimums
  (IB's $2/order floor) and configurable spread/slippage so live costs aren't a surprise.
- **OR-14** — A **go-live gate checklist** and a **paper-soak minimum duration** enforced in CI
  or docs, so "go live" is a process, not a feeling.
