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
.venv/bin/python scripts/alpaca_macro_runner.py --dry-run --preset m3 --capital-cap-usd 1860
.venv/bin/python scripts/alpaca_macro_runner.py --status
```

## 3. Enable 24/7 `systemd` Service

Edit `User=` and paths in `deploy/alpaca-macro-rp.service` if needed, then:

```bash
sudo cp deploy/alpaca-macro-rp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now alpaca-macro-rp.service
sudo journalctl -u alpaca-macro-rp.service -f
```

## Safety Guarantees Built Into the Runner

- **Paper-only lock by default:** refuses `api.alpaca.markets` unless BOTH `--allow-live` AND `ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND` are explicitly set.
- **Persistent D-010 KillSwitch:** high-water mark persists in `state/alpaca_macro_rp.sqlite` across reboots; at `>= 10%` drawdown from peak, rotates 100% into `BIL` (0–3m T-bills).
- **Weekly idempotency:** records completed ISO week (`YYYY-Www`) and uses deterministic `client_order_id` (`mrp-m3-YYYYMMDD-SYM-SIDE-v1`), preventing duplicate orders across restarts.
- **Sell-before-buy + 0.5% cash buffer:** settles all sells before submitting buys so a 1× cash account never trips insufficient buying power.
- **Live slippage telemetry:** logs signed fill slippage (bps vs pre-trade NBBO mid) on every order to audit live fills against D-075's `2 bps/side` budget (`--status`).
