# Moving the spread-sampling cron jobs to a NAS gateway

**Status:** prepared here, not yet executed. Nothing in this document has been run against
the NAS.

## What "moving a cron job" actually means

Cron execution is **the gateway daemon ticking a per-profile job store every 60 seconds**:

> "Cron execution is handled by the gateway daemon. The gateway ticks the scheduler every 60
> seconds, running any due jobs in isolated agent sessions."
> — `hermes-agent.nousresearch.com/docs/user-guide/features/cron`

Jobs live in `<HERMES_HOME>/cron/jobs.json`. **One gateway process per host ticks every
profile's store.** There is no per-job "run this over there" flag — you are changing *which
host owns the store*.

## ⚠️ The failure this document exists to prevent

The double-fire guard is a **local file lock** (`~/.hermes/cron/.tick.lock`). It prevents
overlapping ticks *within one filesystem*. It cannot see across hosts.

**If both machines hold a copy of `jobs.json`, both will fire the jobs.** For this project
that is concretely bad: each host writes to its own `reports/spread_profile.sqlite`, so you
end up with two accumulating stores that never merge — and a coverage report you cannot
trust.

Accepted topologies:

| | |
|---|---|
| ✅ **Move wholesale** | copy the jobs to the NAS **and remove/pause them here** |
| ✅ Share one `HERMES_HOME` | one store, lock works across both. Fragile over SMB/NFS — `flock` semantics on network filesystems are unreliable, and a silently broken lock is exactly the failure being guarded against |
| ❌ **Copy and leave both running** | double-fires; two divergent stores |

## Preconditions to verify FIRST

Every job depends on these, and a failure in any of them produces a sampler that runs
cleanly and collects nothing:

1. **Outbound network access** from the NAS to `demo.ctraderapi.com:5036` (TLS).
   ```bash
   nc -vz demo.ctraderapi.com 5036
   ```
2. **Broker credentials** — the repo `.env` with `OPENAPI_CLIENT_ID`, `OPENAPI_CLIENT_SECRET`,
   `OPENAPI_ACCESS_TOKEN`, `OPENAPI_REFRESH_TOKEN`. The access token expires in ~30 days, so a
   stale copy fails quietly.
3. **The repo** on the NAS, as a Linux checkout.
4. **A Linux virtualenv.** `scripts/spread_tick.py` discovers `.venv/bin/python` on POSIX
   automatically — no path editing needed.

## Steps

### 1. On the NAS — get the repo

```bash
git clone -b chore/nas-portable https://github.com/MossIV/Forex-Trading-Bot.git ~/Forex-Trading-Bot
cd ~/Forex-Trading-Bot
```

**The sampler needs Python 3.11+ and nothing else.** Verified by inspecting the import graph:
the entire path — `spread_tick.py` → `sample_spread_quiet.py` → `profile_spread.py` →
`broker/openapi_client.py` → `costs/spread_profile.py` — pulls in **zero third-party
packages**. It uses only `socket`, `ssl`, `json`, `struct`, `sqlite3`, `subprocess`,
`argparse` and friends. It does not even import `core/bar_grid.py`, so the `tzdata`/`ZoneInfo`
concern does not apply to it.

That means **no `uv`, no `pip install`, no virtualenv strictly required** for the job to run.
A venv is still good hygiene, and `spread_tick.py` will use one if present:

```bash
uv venv --python 3.11 .venv      # optional
```

### 1b. Only if you want to run the test suite

The *tests* need the real dependencies, which the sampler does not:

```bash
uv venv --python 3.11 .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest -q      # expect ~699 passing
```

Worth doing if you want to confirm the checkout is intact, but it is not a precondition for
sampling. Don't let a pandas install on a NAS become the thing that blocks the campaign.

### 2. On the NAS — confirm the sampler works before scheduling it

```bash
cp <path-to-.env> .env                      # credentials
.venv/bin/python scripts/spread_tick.py --seconds 20
```

Expect a single line. On a closed market it should say so:

```
spread tick: COLLECTED NOTHING (market closed?) — 0 samples this run, ...
```

**That is a pass.** It means the plumbing works and the tool is honest about a closed market.
Do not schedule anything until this line appears.

### 3. On the NAS — make sure the profile exists

The jobs live under the `coding` profile. Confirm the Hermes home structure:

```bash
hermes --version
echo "$HERMES_HOME"                 # unset for the default profile
ls "$HERMES_HOME/profiles/coding/cron/" 2>/dev/null || echo "profile not present"
```

### 4. Copy the jobs across

From this machine, copy `profiles/coding/cron/jobs.json` to the NAS at the matching path.
Then **edit the two path-bearing fields** — they are the only Windows-specific parts left:

- **`workdir`** — `D:\github\Forex-Trading-Bot` → the NAS checkout path
- **the rollover job's prompt** — it names `D:\github\Forex-Trading-Bot` and
  `.venv/Scripts/python.exe`; replace with the Linux equivalents

The quiet job's `script: spread_tick.py` is resolved **relative to the NAS profile's
`scripts/` directory**, so place the shim there (step 5).

### 5. Place the cron shim on the NAS

Cron resolves `script` under `$HERMES_HOME/profiles/<profile>/scripts/`, so the shim is
necessarily per-host. It should be three lines of delegation — all the logic lives in the
repo's `scripts/spread_tick.py`, which is portable:

```python
# $HERMES_HOME/profiles/coding/scripts/spread_tick.py
import subprocess, sys
from pathlib import Path
REPO = Path.home() / "Forex-Trading-Bot"          # <-- the ONLY host-specific line
sys.exit(subprocess.run([str(REPO / "scripts" / "spread_tick.py")], cwd=str(REPO)).returncode)
```

### 6. Pin the model BEFORE moving

An unpinned job resolves its model **at fire time** from the main agent model. Resolve this
deliberately rather than inheriting whatever the NAS is set to:

```bash
hermes config set cron.model deepseek/deepseek-v4.1-flash   # fleet default, no chat impact
# or per job:
hermes cron edit <job_id> --provider openrouter --model deepseek/deepseek-v4.1-flash
```

### 7. Start the gateway on the NAS

```bash
hermes gateway                        # foreground first, to watch it tick
sudo hermes gateway install --system  # then as a boot-time service
```

### 8. STOP the gateway here — this is the step that gets forgotten

Until this host stops ticking the `coding` profile, both machines fire the same jobs. Either
disable the jobs here, or stop this gateway.

## Verifying it worked

```bash
hermes cron list                       # on the NAS: next_run_at, last_status
```

Then check the store after a tick — the coverage should grow on the NAS, and **not** on this
machine. If both grew, two stores are live and the campaign is split.

## What is deliberately NOT in this document

- **Any claim that this has been tested against a NAS.** It has not — I have no access to it.
  See step 2 for the one check that proves the sampler works there.
- **A migration script.** Copying `jobs.json` and editing two fields is small enough to do by
  hand and inspect; automating it would hide the two fields that actually need thought.
