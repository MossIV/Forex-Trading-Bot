"""Thin CLI entrypoint for the Alpaca 5-Macro Risk-Parity paper/live runner.

Delegates all execution, scheduling, and reporting logic to the ``execution`` package.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.alpaca_client import LIVE_TRADING_HOST, PAPER_TRADING_HOST, AlpacaClient  # noqa: E402
from core.alerts import send_alert  # noqa: E402
from core.env import load_env  # noqa: E402
from execution import (  # noqa: E402, F401
    DEFAULT_LOG_PATH,
    DIVIDEND_SYNC_COOLDOWN_S,
    ERROR_RETRY_COOLDOWN_S,
    MAX_ERROR_RETRIES,
    MAX_SPREAD_RETRIES,
    NY,
    SPREAD_RETRY_COOLDOWN_S,
    TERMINAL_ORDER_STATUSES,
    execute_rebalance_cycle,
    format_blotter,
    format_heartbeat,
    last_completed_trading_day,
    logger,
    print_status,
    reconcile_pending_orders,
    reconcile_sleeve_dividends,
    run_daemon,
    run_repair_state,
    run_snapshot,
    setup_logging,
)
from risk.alpaca_state import DEFAULT_ALPACA_STATE_PATH, AlpacaStateStore  # noqa: E402
from strategies.macro_risk_parity import PRESETS  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Alpaca 5-Macro Risk-Parity Trend Paper Runner.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="compute & print rebalance blotter without submitting orders (default)")
    mode.add_argument("--execute", action="store_true", help="submit paper market orders to Alpaca")
    mode.add_argument("--status", action="store_true", help="print portfolio, KillSwitch, and slippage status")
    mode.add_argument("--snapshot", action="store_true", help="record daily MTM equity snapshot only")
    mode.add_argument("--daemon", action="store_true", help="run 24/7 loop (daily 16:05 NY snapshot + weekly 09:35 NY rebalance)")
    mode.add_argument("--test-alert", action="store_true", help="send a test notification to ALERT_WEBHOOK_URL and exit")
    mode.add_argument("--repair-state", action="store_true", help="reconcile pending fills, recompute sleeve cash, and repair inflated peak")

    parser.add_argument("--preset", choices=sorted(PRESETS.keys()), default="m3", help="m3=Weekly BIL 2%db (default), m1=Weekly SHY, m4=Bi-Weekly BIL")
    parser.add_argument("--capital-cap-usd", type=float, default=None, help="optional USD capital cap (e.g. 1860 to mirror 3,400 NZD on a $100k paper account)")
    parser.add_argument("--state", type=Path, default=DEFAULT_ALPACA_STATE_PATH)
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG_PATH, help="rotating log file path (default logs/alpaca_macro_rp.log, max 25 MB)")
    parser.add_argument("--heartbeat-minutes", type=float, default=15.0, help="daemon heartbeat interval in minutes (default 15; 0 disables)")
    parser.add_argument("--verbose", action="store_true", help="include per-position holdings in heartbeats and verbose debug logs")
    parser.add_argument("--feed", choices=("iex", "sip"), default="iex")
    parser.add_argument("--force", action="store_true", help="allow re-running an already-completed rebalance period")
    parser.add_argument("--wait-for-open", action="store_true", help="if --execute called pre-market, wait until market open + 5m settle")
    parser.add_argument("--daemon-execute", action="store_true", help="enable real paper order submission inside --daemon")
    parser.add_argument("--allow-live", action="store_true", help="required (alongside ALPACA_ALLOW_LIVE=YES_I_UNDERSTAND) to use api.alpaca.markets")
    args = parser.parse_args()

    setup_logging(args.log_file if args.daemon else None, verbose=args.verbose)

    load_env()
    if args.test_alert:
        if not os.environ.get("ALERT_WEBHOOK_URL", "").strip():
            print("ERROR: ALERT_WEBHOOK_URL is not set in .env", file=sys.stderr)
            return 2
        ok = send_alert(
            "[PAPER] Alpaca Macro-RP Test Alert",
            f"Webhook delivery verified (preset={args.preset}, cap={args.capital_cap_usd or '100%'}).",
            level="info",
        )
        print("Test alert delivered successfully." if ok else "ERROR: Test alert failed (check webhook URL/network).")
        return 0 if ok else 1

    api_key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret_key = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    if not api_key or not secret_key:
        print("ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY must be set in .env", file=sys.stderr)
        return 2

    trading_host = LIVE_TRADING_HOST if args.allow_live else os.environ.get("ALPACA_TRADING_HOST", PAPER_TRADING_HOST)
    cfg = PRESETS[args.preset]

    with (
        AlpacaClient(api_key, secret_key, trading_host=trading_host, allow_live=args.allow_live) as client,
        AlpacaStateStore(args.state) as store,
    ):
        if args.status:
            return print_status(client, store, cfg, args.capital_cap_usd)
        if args.repair_state:
            return run_repair_state(client, store, cfg, args.capital_cap_usd)
        if args.snapshot:
            return run_snapshot(client, store, cfg, args.capital_cap_usd)
        if args.daemon:
            return run_daemon(
                client, store, cfg,
                execute=args.daemon_execute,
                capital_cap_usd=args.capital_cap_usd,
                feed=args.feed,
                heartbeat_minutes=args.heartbeat_minutes,
                verbose=args.verbose,
            )

        dry_run = not args.execute
        if args.execute and args.wait_for_open:
            clock = client.get_clock()
            if not clock.is_open:
                target = clock.next_open + timedelta(minutes=5)
                wait_s = (target - datetime.now(timezone.utc)).total_seconds()
                if wait_s > 0:
                    print(f"Waiting {wait_s/60:.1f} min for US open + 5m settle ({target.astimezone(NY):%Y-%m-%d %H:%M %Z})...", flush=True)
                    while True:
                        rem = (target - datetime.now(timezone.utc)).total_seconds()
                        if rem <= 0:
                            break
                        time.sleep(min(30.0, rem))

        rc, _ = execute_rebalance_cycle(
            client, store, cfg,
            dry_run=dry_run,
            force=args.force,
            capital_cap_usd=args.capital_cap_usd,
            feed=args.feed,
        )
        return rc


if __name__ == "__main__":
    raise SystemExit(main())
