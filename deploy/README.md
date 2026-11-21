# 24/7 Linux VPS Deployment Guide — Alpaca 5-Macro Risk-Parity Runner (D-075)

Pure HTTPS REST execution using **100% Python 3.11+ standard library** — **zero third-party pip packages, zero `gcc`/Rust compilation, zero ARM64 wheel issues, zero GUI, zero 2FA**.

---

## 1. Quick Install on Oracle Linux 10.2 `aarch64` (OCI Ampere ARM64)

Oracle Linux 10.2 ships with **Python 3.12**, `tzdata`, `ca-certificates`, `chronyd`, and **SELinux Enforcing** out of the box. Install under `/opt/forex-trading-bot` (avoiding SELinux `user_home_t` execution blocks under `/home/opc` if using `systemd`):

```bash
sudo dnf install -y git python3 tzdata ca-certificates
sudo mkdir -p /opt/forex-trading-bot
sudo chown "$USER:$USER" /opt/forex-trading-bot
git clone <your-repo-url> /opt/forex-trading-bot
cd /opt/forex-trading-bot

mkdir -p state logs
cp .env.example .env
chmod 600 .env
# Edit .env and add ALPACA_API_KEY and ALPACA_SECRET_KEY (Paper keys)
```

> **Note for Ubuntu / Debian:** swap the first line for `sudo apt-get update && sudo apt-get install -y git python3 tzdata ca-certificates` (Python 3.11+ required). No `.venv` or `pip install` is needed to run the paper daemon; only create a `.venv` with `pip install -e ".[dev]"` if you want to run offline backtests or `pytest`.

---

## 2. Run Preflight & Read-Only Dry Run

```bash
./start_paper_daemon.sh --check      # Verifies OS/arch, Python >= 3.11, sqlite3, ssl, NY tzdata, .env, Alpaca Paper clock
./start_paper_daemon.sh --dry-run    # Read-only Monday target weights & planned blotter (zero orders)
./start_paper_daemon.sh --status     # Account equity, KillSwitch state, and slippage summary
```

---

## 3. Launch 24/7 Unattended Paper Daemon

### Option A — One-Click Script (Zero `sudo`, Survives SSH Logout)

```bash
./start_paper_daemon.sh              # Starts detached via nohup + closed TTY FDs (M3, $1,860 cap, 15m verbose heartbeat)
./start_paper_daemon.sh --logs       # Follow rotating log (logs/alpaca_macro_rp.log, max 25 MB)
./start_paper_daemon.sh --status     # Check PID + Alpaca portfolio / KillSwitch / fill slippage
./start_paper_daemon.sh --stop       # Graceful SIGTERM shutdown (exits within ~1s)
```

### Option B — `systemd` Service (Auto-Start Across Reboots, SELinux Enforcing Safe)

`deploy/alpaca-macro-rp.service` uses `User=opc` and `/usr/bin/python3` (`bin_t` under SELinux Enforcing). Adjust `User=` if not on OCI Oracle Linux, then:

```bash
mkdir -p /opt/forex-trading-bot/state /opt/forex-trading-bot/logs
sudo restorecon -Rv /opt/forex-trading-bot
sudo cp deploy/alpaca-macro-rp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now alpaca-macro-rp.service
sudo systemctl status alpaca-macro-rp.service
sudo journalctl -u alpaca-macro-rp.service -f
```

> **Oracle Linux 10 SELinux note:** Do **not** point `systemd`'s `ExecStart=` at a `.venv/bin/python` inside `/home/opc/` — SELinux Enforcing blocks `init_t` from executing `user_home_t` binaries (`status=203/EXEC`). Keeping the repo in `/opt/forex-trading-bot` and running `/usr/bin/python3` avoids this completely.

> **Heartbeat & Logging Overhead:** Both options run with `--heartbeat-minutes 15 --verbose`, logging one structured status line + per-position breakdown every 15 minutes (`~4 lines/hr`, 2 lightweight GETs / 15m vs Alpaca's 200 req/min limit, `< 1 ms` CPU, hard-capped at `25 MB` rotating log disk). Pass `HEARTBEAT_MINUTES=0` to disable heartbeats or `VERBOSE=0` for compact lines.

---

## Safety Guarantees Built Into the Runner

- **Paper-only lock by default:** refuses `api.alpaca.markets` unless BOTH `--allow-live` AND `ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND` are explicitly set.
- **Persistent D-010 KillSwitch:** high-water mark persists in `state/alpaca_macro_rp.sqlite` (SQLite WAL mode for concurrent `--status` reads) across reboots; at `>= 10%` drawdown from peak, rotates 100% into `BIL` (0–3m T-bills).
- **Weekly idempotency:** records completed ISO week (`YYYY-Www`) and uses deterministic `client_order_id` (`mrp-m3-YYYYMMDD-SYM-SIDE-v1`), preventing duplicate orders across restarts.
- **Sell-before-buy + 0.5% cash buffer:** settles all sells before submitting buys so a 1× cash account never trips insufficient buying power.
- **Live slippage telemetry:** logs signed fill slippage (bps vs pre-trade NBBO mid) on every order to audit live fills against D-075's `2 bps/side` budget (`--status`).
