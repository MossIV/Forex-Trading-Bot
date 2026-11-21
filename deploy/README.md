# 24/7 Linux VPS Deployment Guide — Alpaca 5-Macro Risk-Parity Runner (D-075)

Pure HTTPS REST execution (zero GUI, zero Xvfb, zero weekly manual 2FA).

## 1. Install on Ubuntu / Debian Linux

```bash
sudo mkdir -p /opt/forex-trading-bot
sudo chown "$USER:$USER" /opt/forex-trading-bot
git clone <your-repo-url> /opt/forex-trading-bot
cd /opt/forex-trading-bot

python3.11 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env
chmod 600 .env
# Edit .env and add ALPACA_API_KEY and ALPACA_SECRET_KEY (Paper keys)
```

## 2. Verify Read-Only Dry Run First

```bash
./start_paper_daemon.sh --dry-run
./start_paper_daemon.sh --status
```

## 3. Launch 24/7 Unattended Paper Daemon

### Option A — One-Click Script (Fastest, Any Linux / macOS / Git Bash)

```bash
./start_paper_daemon.sh              # Start 24/7 background paper daemon (M3, $1,860 cap, 15m verbose heartbeat)
./start_paper_daemon.sh --logs       # Follow rotating log (logs/alpaca_macro_rp.log, max 25 MB)
./start_paper_daemon.sh --status     # Check PID + Alpaca portfolio / KillSwitch / fill slippage
./start_paper_daemon.sh --stop       # Graceful SIGTERM shutdown
```

### Option B — `systemd` Service (Auto-Start Across VPS Reboots)

Edit `User=` and paths in `deploy/alpaca-macro-rp.service` if needed, then:

```bash
sudo cp deploy/alpaca-macro-rp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now alpaca-macro-rp.service
sudo journalctl -u alpaca-macro-rp.service -f
```

> **Heartbeat & Logging Overhead:** Both options run with `--heartbeat-minutes 15 --verbose`, logging one structured status line + per-position breakdown every 15 minutes (`~4 lines/hr`, 2 tiny GETs / 15m vs Alpaca's 200 req/min limit, `< 1 ms` CPU, hard-capped at `25 MB` rotating log disk). Pass `HEARTBEAT_MINUTES=0` to disable heartbeats or `VERBOSE=0` for compact lines.

## Safety Guarantees Built Into the Runner

- **Paper-only lock by default:** refuses `api.alpaca.markets` unless BOTH `--allow-live` AND `ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND` are explicitly set.
- **Persistent D-010 KillSwitch:** high-water mark persists in `state/alpaca_macro_rp.sqlite` across reboots; at `>= 10%` drawdown from peak, rotates 100% into `BIL` (0–3m T-bills).
- **Weekly idempotency:** records completed ISO week (`YYYY-Www`) and uses deterministic `client_order_id` (`mrp-m3-YYYYMMDD-SYM-SIDE-v1`), preventing duplicate orders across restarts.
- **Sell-before-buy + 0.5% cash buffer:** settles all sells before submitting buys so a 1× cash account never trips insufficient buying power.
- **Live slippage telemetry:** logs signed fill slippage (bps vs pre-trade NBBO mid) on every order to audit live fills against D-075's `2 bps/side` budget (`--status`).
