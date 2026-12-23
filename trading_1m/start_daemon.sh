#!/usr/bin/env bash
# Unattended launcher for the SPY 1-Minute VWAP/RVOL Options Trading Bot (trading_1m).
# Supports Linux (Ubuntu/Debian/Oracle Linux), macOS, and Windows Git Bash.
#
# Usage:
#   ./trading_1m/start_daemon.sh              # Start background paper daemon (nohup + PID file)
#   ./trading_1m/start_daemon.sh --check      # Preflight check (Python >= 3.11, deps, tzdata, trading_1m/.env, Alpaca clock/account)
#   ./trading_1m/start_daemon.sh --dry-run    # Run read-only dry-run mode in foreground (zero orders)
#   ./trading_1m/start_daemon.sh --fg         # Run in foreground (tmux / screen / Docker / systemd)
#   ./trading_1m/start_daemon.sh --status     # Check daemon PID, health.json heartbeat, and SQLite journal summary
#   ./trading_1m/start_daemon.sh --logs       # Follow rotating log (trading_1m/logs/trading_1m.log)
#   ./trading_1m/start_daemon.sh --stop       # Stop background daemon gracefully (SIGINT so open orders cancel & journal drains)
#   ./trading_1m/start_daemon.sh --restart    # Graceful restart
#
# Optional env overrides:
#   PYTHON_BIN=/opt/forex-trading-bot/.venv/bin/python
#   ENV_FILE=/opt/forex-trading-bot/trading_1m/.env

set -euo pipefail

BOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$BOT_DIR/.." && pwd)"
cd "$ROOT_DIR"

ENV_FILE="${ENV_FILE:-$BOT_DIR/.env}"
STATE_DIR="$BOT_DIR/state"
LOG_DIR="$BOT_DIR/logs"
PID_FILE="$STATE_DIR/trading_1m.pid"
HEALTH_FILE="$STATE_DIR/health.json"
JOURNAL_DB="$STATE_DIR/trades.db"
LOG_FILE="$LOG_DIR/trading_1m.log"
OUT_LOG="$LOG_DIR/daemon_stdout.log"

mkdir -p "$STATE_DIR" "$LOG_DIR"

python_is_supported() {
    local cand="$1"
    [[ -n "$cand" ]] && (command -v "$cand" >/dev/null 2>&1 || [[ -x "$cand" ]]) || return 1
    "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1
}

resolve_python() {
    if [[ -n "${PYTHON_BIN:-}" ]]; then
        if python_is_supported "$PYTHON_BIN"; then
            echo "$PYTHON_BIN"
            return 0
        fi
        echo "ERROR: PYTHON_BIN=$PYTHON_BIN is missing or older than Python 3.11." >&2
        exit 2
    fi

    local candidates=(
        "$ROOT_DIR/.venv/bin/python"
        "$ROOT_DIR/.venv/Scripts/python.exe"
        "$BOT_DIR/.venv/bin/python"
        "$BOT_DIR/.venv/Scripts/python.exe"
        "python3"
        "python"
    )
    local cand
    for cand in "${candidates[@]}"; do
        if python_is_supported "$cand"; then
            command -v "$cand" 2>/dev/null || echo "$cand"
            return 0
        fi
    done

    echo "ERROR: Python >= 3.11 is required. Install deps via 'pip install -r trading_1m/requirements.txt'." >&2
    exit 2
}

verify_runtime() {
    local py="$1"
    if ! "$py" -c '
import pydantic, requests, alpaca.trading.client
from zoneinfo import ZoneInfo
ZoneInfo("America/New_York")
' 2>/dev/null; then
        echo "ERROR: Python dependency preflight failed (requires alpaca-py, pydantic, requests, tzdata)." >&2
        echo "Install via: $py -m pip install -r trading_1m/requirements.txt" >&2
        exit 2
    fi
}

check_env() {
    if [[ ! -f "$ENV_FILE" ]]; then
        echo "ERROR: $ENV_FILE not found. Copy trading_1m/.env.example to trading_1m/.env and populate credentials." >&2
        exit 2
    fi
}

is_running() {
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(cat "$PID_FILE" 2>/dev/null || true)"
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            if [[ -r "/proc/$pid/cmdline" ]]; then
                if tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "trading_1m"; then
                    return 0
                fi
                return 1
            fi
            return 0
        fi
    fi
    return 1
}

run_preflight() {
    local py
    py="$(resolve_python)"
    echo "Host     : $(uname -s) $(uname -m)"
    echo "Python   : $py ($("$py" -V 2>&1))"
    verify_runtime "$py"
    echo "Deps     : OK (alpaca-py, pydantic, requests, America/New_York tzdata)"
    check_env
    echo "Env file : OK ($ENV_FILE)"
    "$py" -c '
import sys
from alpaca.trading.client import TradingClient
from trading_1m.config import load_config

env_path = sys.argv[1]
cfg = load_config(env_path, require_credentials=True)
tc = TradingClient(
    api_key=cfg.broker.api_key_id.get_secret_value(),
    secret_key=cfg.broker.api_secret_key.get_secret_value(),
    paper=cfg.broker.paper,
)
clk = tc.get_clock()
acct = tc.get_account()
print(
    f"Alpaca   : OK (paper={cfg.broker.paper}, feed={cfg.broker.data_feed.value}, "
    f"status={acct.status}, market_open={clk.is_open}, equity=${float(acct.equity):,.2f}, "
    f"sizing={cfg.risk.sizing_mode}, risk_per_trade=${cfg.risk.risk_per_trade_usd:.2f})"
)
' "$ENV_FILE"
    echo "Preflight: ALL CHECKS PASSED."
}

stop_daemon() {
    if ! is_running; then
        echo "trading_1m daemon is not running."
        rm -f "$PID_FILE"
        return 0
    fi
    local pid
    pid="$(cat "$PID_FILE")"
    echo "Sending SIGINT to trading_1m daemon (PID $pid) for graceful order cancel & journal drain..."
    kill -INT "$pid" 2>/dev/null || true
    for _ in $(seq 1 25); do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PID_FILE"
            echo "Daemon stopped cleanly."
            return 0
        fi
        sleep 1
    done
    echo "WARNING: Daemon did not exit within 25s; sending SIGTERM." >&2
    kill -TERM "$pid" 2>/dev/null || true
    sleep 3
    if kill -0 "$pid" 2>/dev/null; then
        echo "WARNING: Sending SIGKILL to PID $pid." >&2
        kill -KILL "$pid" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
}

start_daemon() {
    local foreground="${1:-0}"
    local dry_run="${2:-0}"
    check_env
    local py
    py="$(resolve_python)"
    verify_runtime "$py"

    local cmd=("$py" "-m" "trading_1m.main" "--env-file" "$ENV_FILE")
    if [[ "$dry_run" == "1" ]]; then
        cmd+=("--dry-run")
        echo "Launching trading_1m in DRY-RUN foreground mode (zero orders)..."
        exec env PYTHONUNBUFFERED=1 "${cmd[@]}"
    fi

    if is_running; then
        echo "trading_1m daemon is already running (PID $(cat "$PID_FILE"))."
        echo "Use './trading_1m/start_daemon.sh --status' or './trading_1m/start_daemon.sh --logs'."
        return 0
    fi

    if [[ "$foreground" == "1" ]]; then
        echo "Launching trading_1m in foreground (Ctrl+C to stop)..."
        exec env PYTHONUNBUFFERED=1 "${cmd[@]}"
    fi

    echo "Starting trading_1m background daemon (env=$ENV_FILE)..."
    : > "$OUT_LOG"
    nohup env PYTHONUNBUFFERED=1 "${cmd[@]}" </dev/null >>"$OUT_LOG" 2>&1 &
    local pid=$!
    disown "$pid" 2>/dev/null || true
    echo "$pid" > "$PID_FILE"

    sleep 2
    if is_running; then
        echo "Started cleanly (PID $pid, Python: $py)."
        echo "Log file : $LOG_FILE"
        echo "Health   : $HEALTH_FILE"
        echo "Journal  : $JOURNAL_DB"
        echo "Watch    : ./trading_1m/start_daemon.sh --logs"
        echo "Status   : ./trading_1m/start_daemon.sh --status"
        echo "Stop     : ./trading_1m/start_daemon.sh --stop"
        if [[ -f "$LOG_FILE" ]]; then
            echo "--- Initial log ---"
            tail -n 5 "$LOG_FILE"
        fi
    else
        rm -f "$PID_FILE"
        echo "ERROR: Daemon exited immediately. Inspect logs below:" >&2
        [[ -s "$OUT_LOG" ]] && cat "$OUT_LOG" >&2
        [[ -f "$LOG_FILE" ]] && tail -n 20 "$LOG_FILE" >&2
        exit 1
    fi
}

show_status() {
    if is_running; then
        echo "Daemon process : RUNNING (PID $(cat "$PID_FILE"))"
    else
        echo "Daemon process : STOPPED"
    fi
    local py
    py="$(resolve_python)"
    "$py" -c '
import json, sqlite3, sys
from pathlib import Path

health_path = Path(sys.argv[1])
journal_path = Path(sys.argv[2])

if health_path.is_file():
    try:
        h = json.loads(health_path.read_text(encoding="utf-8"))
        ts = h.get("ts_et")
        lb = h.get("last_bar_et")
        op = h.get("open_positions_count")
        pnl = h.get("daily_pnl_usd", 0)
        ks = h.get("kill_switch_active")
        print(
            f"Health         : ts={ts} last_bar={lb} "
            f"open={op} daily_pnl=${pnl:.2f} kill_switch={ks}"
        )
    except Exception as exc:
        print(f"Health         : unreadable ({exc})")
else:
    print("Health         : no health.json yet")

if journal_path.is_file():
    try:
        conn = sqlite3.connect(str(journal_path))
        sig_n = conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
        trd_n, tot_pnl = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(realized_pnl_usd), 0.0) FROM trades"
        ).fetchone()
        recent = conn.execute(
            "SELECT session_date, symbol, qty, exit_reason, realized_pnl_usd "
            "FROM trades ORDER BY id DESC LIMIT 5"
        ).fetchall()
        conn.close()
        print(f"Journal        : signals={sig_n}, trades={trd_n}, cumulative_pnl=${tot_pnl:,.2f}")
        for r in recent:
            print(f"  {r[0]} | {r[1]:21s} | x{r[2]} | {r[3]} | pnl=${(r[4] or 0.0):.2f}")
    except Exception as exc:
        print(f"Journal        : unreadable ({exc})")
else:
    print("Journal        : no trades.db yet")
' "$HEALTH_FILE" "$JOURNAL_DB"
}

ACTION="${1:---start}"
case "$ACTION" in
    --start|"")
        start_daemon 0 0
        ;;
    --check|--preflight)
        run_preflight
        ;;
    --dry-run)
        start_daemon 1 1
        ;;
    --fg|--foreground)
        start_daemon 1 0
        ;;
    --stop)
        stop_daemon
        ;;
    --restart)
        stop_daemon
        start_daemon 0 0
        ;;
    --status)
        show_status
        ;;
    --logs)
        if [[ ! -f "$LOG_FILE" ]]; then
            echo "No log file yet at $LOG_FILE. Start the daemon first."
            exit 1
        fi
        exec tail -n 40 -f "$LOG_FILE"
        ;;
    -h|--help)
        sed -n '2,20p' "$0"
        ;;
    *)
        echo "Unknown option: $ACTION (use --help for usage)" >&2
        exit 2
        ;;
esac
