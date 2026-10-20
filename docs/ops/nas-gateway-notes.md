# NAS gateway — applied fixes and open follow-ups

**Date:** 2026-10-20
**Status:** Applied on the NAS. One code fix is in the working tree, uncommitted.
**Context:** Follows `docs/ops/nas-migration.md`. That document covers *moving* the jobs.
This one records what the move actually required on the target host, and what is still open.

`nas-migration.md` is deliberately scoped to the jobs — which host owns the store, what the
two path-bearing fields are, how the shim delegates. Four of the six failures below are
invisible from there because they are properties of the **host**, not of the jobs: a
credential that exists in the wrong layer, a schedule whose timezone arithmetic changes the
hours it can reach, a uid mismatch, and a formatting bug that only fires on an empty store.

---

## 1. Applied fixes

### 1.1 Provider credentials must live in the profile `.env`, not only in the container environment

**Symptom.** The rollover job failed on two consecutive scheduled fires:

```
ProviderNotConfiguredError: No LLM provider configured.
```

The quiet job kept working throughout — it is `no_agent`, so it never touches an LLM.
That asymmetry is the clue: this is not a general provider problem, it is specific to the
agent-backed path.

**Root cause.** `auth.json` holds exactly one pool entry for openrouter, and it is
metadata-only:

```
id 0797ea  label OPENROUTER_API_KEY  source: env:OPENROUTER_API_KEY
request_count 0  last_status None  secret_fingerprint sha256:f24547d8b98adc7d
```

`source: env:…` means the value is hydrated from `os.environ` at load time and is **never
stored**. `agent/credential_pool.py:2093` skips any api-key entry whose `runtime_api_key`
did not hydrate:

```python
if entry.auth_type == AUTH_TYPE_API_KEY and not entry.runtime_api_key:
    continue
```

The key existed only as a container environment variable, and **not** in `$HERMES_HOME/.env`.
In the profile-scoped cron context there was nothing to hydrate from, so the pool resolved
empty, so provider resolution had no primary and no fallback:

```
resolve_provider_client: openrouter requested but OpenRouter credential pool has no usable entries
run_agent: Init-time provider resolution failed: primary 'openrouter' unresolvable
           (credential pool exhausted); fallback entries refused: none configured
```

**Fix.** `OPENROUTER_API_KEY` appended to `$HERMES_HOME/.env`; gateway restarted so it loads.
`.env` was backed up first. The stored value's sha256 prefix is `f24547d8b98adc7d` — matching
both the container env value and the pool's own recorded `secret_fingerprint`, i.e. the same
credential, byte-identical.

**Verified** with a throwaway agent cron job (trivial prompt, far-future schedule, deleted
afterwards): `OpenAI client created ... provider=openrouter`, `API call #1: in=14099 out=18
upstream=DigitalOcean`, `completed successfully`, response `pong`.

**Lesson.** `$HERMES_HOME/.env` is the documented home for API keys, and for the credential
pool a container `-e VAR=…` is **not equivalent**. Anything that resolves credentials through
the pool needs the profile `.env`.

### 1.2 The quiet sampler's schedule could not reach the even UTC hours

`10 */2 * * *` is evaluated in **Pacific/Auckland** (see `nas-migration.md` and the prompt),
and `+13` is an odd offset, so the parity flips in UTC. Running the real expression through
croniter gives:

```
UTC hours the quiet job fires on:  1, 3, 5, 7, 9, 11, 13, 15, 17, 19, 21, 23
never covered:                     0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22
```

The store matched this exactly — twelve buckets had no sampler at all, and would never have
had one. The campaign would have looked like it was filling steadily while ten hours sat at
zero forever.

**Fix.** `10 * * * *`. All 24 UTC hours are now reachable.

**Residual, and it is real:** the job fires at `:10` past the hour, so each bucket is filled
from the **first ~8 minutes of that hour only** — coverage yes, representativeness no. A
sample taken at 14:10 is not a sample *of* hour 14 in any strong sense. Fixing that properly
needs a rotating offset across the hour, which a cron expression cannot express; it wants
either a wrapper that jitters its own start, or a different notion of the bucket.

### 1.3 Both jobs were unpinned

`nas-migration.md` step 6 says to resolve the model deliberately rather than inherit it.
Neither job was pinned, so both resolved at fire time from `model.default`.

The rollover job is now pinned: `--provider openrouter --model deepseek/deepseek-v4.1-flash`.
Pinning is meaningless for the quiet job — it is `no_agent` and spends no tokens.

### 1.4 Empty-store `TypeError` in the quiet sampler

`costs/spread_profile.py:160` returns `(None, None, [])` for an empty store, and
`scripts/sample_spread_quiet.py` formatted `last` directly:

```python
print(f"spread tick: {verdict} — {gathered} samples this run, "
      f"{total} total, {len(hours)}/24 hours covered, "
      f"through {last:%Y-%m-%d %H:%M} UTC")     # TypeError when last is None
```

The enclosing `except Exception` then replaced the verdict with
`spread tick: sampled, but the store summary failed: TypeError`.

This mattered more than it looks. `nas-migration.md` step 2 says *"do not schedule anything
until this line appears"* — and the line could **not** appear on a fresh host, because a fresh
host has an empty store. The acceptance test was unreachable in exactly the state it was
written for. On a live market day the bug is invisible.

**Fix:** `through = f"{last:%Y-%m-%d %H:%M} UTC" if last is not None else "no samples yet"`.
The closed-market verdict now prints. **Status: uncommitted in the working tree.**

### 1.5 Ownership: the host uid must match the runtime uid

Everything under `/opt/data` was `10000:10000` while the host user is `1000`, so `0600` files
— including every cron output — were unreadable over the SMB share.

**Fix:** `PUID=1000` / `PGID=100` on the container. `docker/stage2-hook.sh:104-116` remaps the
`hermes` user/group at boot and re-owns the Hermes-managed subtrees (`:250`, `:274-319`).

**Do not use `--user`** — `main-wrapper.sh` explicitly refuses an arbitrary non-hermes uid and
exits 1. Start as root (the default) and pass `PUID`/`PGID`.

Verified: `find /opt/data ! -uid 1000 | wc -l` → `0`.

### 1.6 Store transfer

`spread_export.jsonl` (the pre-migration store from the Windows host, 1,335 samples, hours
07:00–20:00) was imported via `scripts/spread_transfer.py`:

```
target reports/spread_profile.sqlite: 2890 -> 4225 rows (+1335 new, 0 already present)
```

Coverage 13/24 → **14/24**. This is also what let D-046 refine its correction — the widening
that D-045 attributed to all six pairs turns out to be **EURJPY-specific** once the stores are
merged.

---

## 2. Open recommendations

### 2.1 The rollover job's report has nowhere to go

`deliver: local` (it was `origin`, with `origin: null`). `channel_directory.json` is
`{"platforms": {}}` and the gateway serves only `api_server`, so there is no messaging target
on this host. The job runs, does 15 tool-driven API calls, writes a report to
`$HERMES_HOME/cron/output/9bc86cde5f7f/` — and nobody is told.

That is a defensible choice (local-only until a platform is connected) but it should be a
**choice**, not a leftover. Point it at a real channel when one exists:
`hermes cron edit 9bc86cde5f7f --deliver telegram`.

### 2.2 The schedule is stated three different ways

| Where | Says |
|---|---|
| `jobs.json` `schedule.expr` | `55 9 * * *` → 20:55 UTC |
| the job's own prompt | "It is set to 09:50 local, which is 20:50 UTC" |
| `docs/DEV_STATE.md` §5c | `50 9 * * *` |

The expression is authoritative; the prompt and DEV_STATE are stale by five minutes. Small,
but D-045's whole failure mode was a plausible-looking claim that nobody re-derived.

### 2.3 Hour 21 is now the highest-value bucket, and it is sampled by luck of arithmetic

D-046: hour 21 is **8–11× wider** than any calm hour. D-047: the cost model still uses a flat
spread, so that widening is measured but *not represented*. The rollover job fires at 20:55 UTC
and samples 25 minutes → **20:55–21:20**, which does bracket the transition.

Worth stating plainly: the reason the job matters is no longer R-4.4's stated mechanism (D-047
shows the filter *hurts*), it is that hour 21 is the input to whatever replaces the flat spread.
The prompt's "WHY THIS JOB EXISTS" still argues from R-4.4 and is now inconsistent with D-047.

### 2.4 `.env` backup contains every secret in the profile

`.env.bak-<timestamp>` was created before the credential edit. It is a full copy of the
secrets file and should be deleted once the fix is settled. Nothing should read it.

### 2.5 Free model vs `deepseek/deepseek-v4.1-flash` — recommendation: **keep the paid model**

Measured, not estimated. The one rollover run that ever completed made **15 API calls,
139,241 input tokens, 4,304 output tokens** (the agent loop re-sends the growing conversation
each turn, so input accumulates 5.8k → 13k). At the listed `deepseek/deepseek-v4.1-flash`
rates that is roughly **1–5 US cents per run**, one run per day:

| | |
|---|---|
| per run | ~$0.01–0.05 |
| per month | ~$0.36–1.43 |
| **per year** | **~$4–17** |

Meanwhile the quiet job is `no_agent` and costs **nothing**. So this single job is the entire
LLM spend of the campaign, and it is single-digit dollars a year.

Against that:

- **The saving is not real.** Optimising at most ~$17/year is not a cost decision.
- **Free SKUs are capacity- and rate-limited.** OpenRouter's `:free` endpoints routinely
  return "no provider available" or 429. The failure we spent this session diagnosing was
  *exactly* a provider-resolution failure, and a free-SKU outage would look the same in
  `cron doctor` — one more thing that reads like a config bug.
- **Free endpoints rotate.** The model behind `:free` can change without notice, which breaks
  comparability of a daily report whose value is comparing today against yesterday.
- **The report does arithmetic.** It compares per-pair medians, p90 and worst against the calm
  baselines already in the store and asserts a ratio. A weaker model is likelier to mis-state
  one — and D-045 is precedent: a plausible generalisation (one pair → all six) got published
  and needed a full correction two days later. A confidently wrong number is worse than no
  number, which is the philosophy the rest of this repo already runs on.
- **Data policy.** Some `:free` endpoints log or train on prompts. The prompt embeds the store
  summary and the previous run's output.

There is already one accidental data point: the single run that succeeded used
`nvidia/nemotron-3-ultra-550b-a55b:free` (a free fallback) and produced a usable report. That
is luck, not policy.

**If resilience is the goal — not cost — the higher-value change is a configured *fallback*.**
Today there is none (`fallback entries refused: none configured`). Keep the cheap paid model as
primary and give it a free model as fallback. That converts "job fails, bucket-day lost" into
"job runs on a worse model", which is the trade worth making.

### 2.6 Internal inconsistency in the pool

The pool entry's `secret_fingerprint` was recorded while the pool was *working* — the seeder
saw the key — yet resolution failed afterwards, because the entry is env-sourced and the env
is not what the profile-scoped resolver reads. The fingerprint being present is therefore not
evidence the credential is usable. A pool entry that can be seeded but never hydrated is a
sharp edge worth knowing about.

---

## 3. What this document does not claim

- **It does not claim the rollover job now succeeds on its own schedule.** The agent path is
  proven by the probe; the job's next scheduled fire is 2026-10-20 20:55 UTC and has not been
  observed end to end. It was deliberately not triggered manually: it runs a 25-minute sampler
  and firing it outside the window would drop a non-representative sample into a bucket.
- **It does not claim the transfer is complete.** That is a one-time move of the pre-migration
  store; the two hosts no longer both run the jobs.
- **No claim is made about within-hour representativeness** (see 1.2). Coverage is 24/24
  reachable; sample quality inside an hour is a separate, unsolved problem.
- **Live vs demo.** Everything here is demo-account data. Nothing above says anything about
  live spreads.

## 4. Verifying any of it

```bash
hermes cron list                      # both jobs, schedules, next runs
hermes cron doctor                    # script health + last-run status
hermes cron runs 9bc86cde5f7f         # the rollover job's durable attempts
grep -c '^OPENROUTER_API_KEY=' "$HERMES_HOME/.env"     # 1
grep 'credential pool' "$HERMES_HOME/logs/agent.log" | tail   # no 'no available entries'
```
