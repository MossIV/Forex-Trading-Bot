#!/usr/bin/env bash
# One-click 24/7 unattended launcher for the Alpaca 5-Macro Risk-Parity Paper Trading Daemon (D-075/D-076).
# Tested & hardened for Oracle Linux 10.2 aarch64 (Python 3.12 stdlib-only, SELinux Enforcing),
# Ubuntu/Debian Linux, macOS, and Windows Git Bash.
#
# Usage:
#   ./start_paper_daemon.sh              # Start 24/7 background paper daemon (M3, $1,860 cap, 15m verbose heartbeat)
#   ./start_paper_daemon.sh --check      # Preflight check (OS/arch, Python >= 3.11, tzdata, SSL, .env, Alpaca clock)
#   ./start_paper_daemon.sh --test-alert # Send a test push notification to ALERT_WEBHOOK_URL (.env)
#   ./start_paper_daemon.sh --repair     # Reconcile fills, verify sleeve cash, and repair inflated peak
#   ./start_paper_daemon.sh --fg         # Run in foreground (tmux / screen / Docker / systemd)
#   ./start_paper_daemon.sh --status     # Check daemon PID + live Alpaca portfolio / KillSwitch / slippage
#   ./start_paper_daemon.sh --logs       # Follow live rotating log (logs/alpaca_macro_rp.log)
#   ./start_paper_daemon.sh --dry-run    # Run read-only blotter preview (zero orders)
#   ./start_paper_daemon.sh --stop       # Stop background daemon gracefully (SIGTERM)
#   ./start_paper_daemon.sh --restart    # Graceful restart
#
# Optional env overrides:
#   PYTHON_BIN=/usr/bin/python3  (optional explicit Python >= 3.11 path; auto-detected by default)
#   PRESET=m3|m1|m4              (default: m3 — Weekly BIL + 2% deadband)
#   CAPITAL_CAP_USD=1860         (default: 1860 ~= 3,400 NZD; set to "none" for 100% of paper account)
#   HEARTBEAT_MINUTES=15         (default: 15; set to 0 to disable heartbeat)
#   VERBOSE=1                    (default: 1 — logs per-position breakdown on each heartbeat)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PRESET="${PRESET:-m3}"
CAPITAL_CAP_USD="${CAPITAL_CAP_USD:-1860}"
HEARTBEAT_MINUTES="${HEARTBEAT_MINUTES:-15}"
VERBOSE="${VERBOSE:-1}"

STATE_FILE="$SCRIPT_DIR/state/alpaca_macro_rp.sqlite"
PID_FILE="$SCRIPT_DIR/state/alpaca_macro_rp.pid"
LOG_FILE="$SCRIPT_DIR/logs/alpaca_macro_rp.log"
ERR_LOG="$SCRIPT_DIR/logs/daemon_stderr.log"
RUNNER="$SCRIPT_DIR/scripts/alpaca_macro_runner.py"

mkdir -p "$SCRIPT_DIR/state" "$SCRIPT_DIR/logs"

# The production Alpaca runner uses 100% Python 3.11+ stdlib (ZERO third-party pip/gcc/wheel deps).
# On Oracle Linux 10.2 aarch64, system /usr/bin/python3 (Python 3.12) works immediately with zero installs.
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
        "$SCRIPT_DIR/.venv/bin/python"
        "$SCRIPT_DIR/.venv/Scripts/python.exe"
        "/usr/bin/python3"
        "python3"
        "python3.12"
        "python3.11"
        "python"
    )
    local cand
    for cand in "${candidates[@]}"; do
        if python_is_supported "$cand"; then
            command -v "$cand" 2>/dev/null || echo "$cand"
            return 0
        fi
    done

    echo "ERROR: Python >= 3.11 is required. On Oracle Linux 10: 'sudo dnf install -y python3 tzdata'." >&2
    exit 2
}

verify_runtime() {
    local py="$1"
    if ! "$py" -c '
import sqlite3, ssl, sys
from zoneinfo import ZoneInfo
ZoneInfo("America/New_York")
' 2>/dev/null; then
        echo "ERROR: Python stdlib preflight failed (requires sqlite3, ssl, and tzdata for America/New_York)." >&2
        echo "On Oracle Linux / RHEL 10 run: sudo dnf install -y python3 tzdata ca-certificates" >&2
        exit 2
    fi
}

check_env() {
    if [[ ! -f "$SCRIPT_DIR/.env" ]]; then
        echo "ERROR: $SCRIPT_DIR/.env not found. Copy .env.example to .env and add ALPACA_API_KEY / ALPACA_SECRET_KEY." >&2
        exit 2
    fi
    if ! grep -qE '^ALPACA_API_KEY=[^[:space:]]+' "$SCRIPT_DIR/.env" || ! grep -qE '^ALPACA_SECRET_KEY=[^[:space:]]+' "$SCRIPT_DIR/.env"; then
        echo "ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY must be populated in $SCRIPT_DIR/.env." >&2
        exit 2
    fi
}

is_running() {
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(cat "$PID_FILE" 2>/dev/null || true)"
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            # Guard against recycled PIDs on Linux via /proc/<pid>/cmdline
            if [[ -r "/proc/$pid/cmdline" ]]; then
                if tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "alpaca_macro_runner.py"; then
                    return 0
                fi
                return 1
            fi
            return 0
        fi
    fi
    return 1
}

build_common_args() {
    COMMON_ARGS=(
        "--preset" "$PRESET"
        "--state" "$STATE_FILE"
        "--log-file" "$LOG_FILE"
        "--heartbeat-minutes" "$HEARTBEAT_MINUTES"
    )
    if [[ "$CAPITAL_CAP_USD" != "none" && -n "$CAPITAL_CAP_USD" ]]; then
        COMMON_ARGS+=("--capital-cap-usd" "$CAPITAL_CAP_USD")
    fi
    if [[ "$VERBOSE" == "1" || "$VERBOSE" == "true" ]]; then
        COMMON_ARGS+=("--verbose")
    fi
}

run_preflight() {
    local py
    py="$(resolve_python)"
    echo "Host     : $(uname -s) $(uname -m)"
    echo "Python   : $py ($("$py" -V 2>&1))"
    verify_runtime "$py"
    echo "Stdlib   : OK (sqlite3 + ssl + America/New_York tzdata, zero pip deps required)"
    check_env
    echo "Env file : OK (.env contains ALPACA_API_KEY & ALPACA_SECRET_KEY; values redacted)"
    "$py" -c '
import os, sys
sys.path.insert(0, ".")
from broker.alpaca_client import AlpacaClient
from core.env import load_env
load_env(quiet=True)
with AlpacaClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"]) as c:
    clk = c.get_clock()
    acct = c.get_account()
print(f"Alpaca   : OK (paper={c.is_paper}, status={acct.status}, market_open={clk.is_open}, equity=${acct.equity:,.2f})")
'
    echo "Preflight: ALL CHECKS PASSED."
}

stop_daemon() {
    if ! is_running; then
        echo "Daemon is not running."
        rm -f "$PID_FILE"
        return 0
    fi
    local pid
    pid="$(cat "$PID_FILE")"
    echo "Sending SIGTERM to Alpaca paper daemon (PID $pid)..."
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 15); do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PID_FILE"
            echo "Daemon stopped cleanly."
            return 0
        fi
        sleep 1
    done
    echo "WARNING: Daemon did not exit within 15s; sending SIGKILL." >&2
    kill -KILL "$pid" 2>/dev/null || true
    rm -f "$PID_FILE"
}

start_daemon() {
    local foreground="${1:-0}"
    check_env
    local py
    py="$(resolve_python)"
    verify_runtime "$py"
    build_common_args

    if is_running; then
        echo "Alpaca paper daemon is already running (PID $(cat "$PID_FILE"))."
        echo "Use './start_paper_daemon.sh --status' or './start_paper_daemon.sh --logs'."
        return 0
    fi

    if [[ "$foreground" == "1" ]]; then
        echo "Launching Alpaca 5-Macro Risk-Parity PAPER daemon in foreground (Ctrl+C to stop)..."
        exec env PYTHONUNBUFFERED=1 "$py" "$RUNNER" --daemon --daemon-execute "${COMMON_ARGS[@]}"
    fi

    echo "Starting Alpaca 5-Macro Risk-Parity PAPER daemon (preset=$PRESET, cap=\$${CAPITAL_CAP_USD}, heartbeat=${HEARTBEAT_MINUTES}m)..."
    # Detach cleanly from SSH TTY: nohup + env both exec in place so $! is the exact Python PID,
    # stdin/stdout/stderr are redirected off the PTY (zero SSH hang on exit), and disown drops it from the shell job table.
    : > "$ERR_LOG"
    nohup env PYTHONUNBUFFERED=1 "$py" "$RUNNER" --daemon --daemon-execute "${COMMON_ARGS[@]}" </dev/null >/dev/null 2>>"$ERR_LOG" &
    local pid=$!
    disown "$pid" 2>/dev/null || true
    echo "$pid" > "$PID_FILE"

    sleep 2
    if is_running; then
        echo "Started cleanly (PID $pid, Python: $py)."
        echo "Log file : $LOG_FILE (rotating, max 25 MB)"
        echo "Watch    : ./start_paper_daemon.sh --logs"
        echo "Status   : ./start_paper_daemon.sh --status"
        echo "Stop     : ./start_paper_daemon.sh --stop"
        if [[ -f "$LOG_FILE" ]]; then
            echo "--- Initial log ---"
            tail -n 5 "$LOG_FILE"
        fi
    else
        rm -f "$PID_FILE"
        echo "ERROR: Daemon exited immediately. Inspect logs below:" >&2
        [[ -s "$ERR_LOG" ]] && cat "$ERR_LOG" >&2
        [[ -f "$LOG_FILE" ]] && tail -n 20 "$LOG_FILE" >&2
        exit 1
    fi
}

ACTION="${1:---start}"
case "$ACTION" in
    --start|"")
        start_daemon 0
        ;;
    --check|--preflight)
        run_preflight
        ;;
    --fg|--foreground)
        start_daemon 1
        ;;
    --stop)
        stop_daemon
        ;;
    --restart)
        stop_daemon
        start_daemon 0
        ;;
    --status)
        if is_running; then
            echo "Daemon process: RUNNING (PID $(cat "$PID_FILE"))"
        else
            echo "Daemon process: STOPPED"
        fi
        check_env
        py="$(resolve_python)"
        verify_runtime "$py"
        STATUS_ARGS=("--status" "--preset" "$PRESET" "--state" "$STATE_FILE")
        if [[ "$CAPITAL_CAP_USD" != "none" && -n "$CAPITAL_CAP_USD" ]]; then
            STATUS_ARGS+=("--capital-cap-usd" "$CAPITAL_CAP_USD")
        fi
        exec "$py" "$RUNNER" "${STATUS_ARGS[@]}"
        ;;
    --test-alert)
        check_env
        py="$(resolve_python)"
        verify_runtime "$py"
        exec "$py" "$RUNNER" --test-alert --preset "$PRESET"
        ;;
    --repair|--repair-state)
        check_env
        py="$(resolve_python)"
        verify_runtime "$py"
        REPAIR_ARGS=("--repair-state" "--preset" "$PRESET" "--state" "$STATE_FILE")
        if [[ "$CAPITAL_CAP_USD" != "none" && -n "$CAPITAL_CAP_USD" ]]; then
            REPAIR_ARGS+=("--capital-cap-usd" "$CAPITAL_CAP_USD")
        fi
        exec "$py" "$RUNNER" "${REPAIR_ARGS[@]}"
        ;;
    --dry-run)
        check_env
        py="$(resolve_python)"
        verify_runtime "$py"
        build_common_args
        exec "$py" "$RUNNER" --dry-run "${COMMON_ARGS[@]}"
        ;;
    --logs)
        if [[ ! -f "$LOG_FILE" ]]; then
            echo "No log file yet at $LOG_FILE. Start the daemon first."
            exit 1
        fi
        exec tail -n 40 -f "$LOG_FILE"
        ;;
    -h|--help)
        sed -n '2,21p' "$0"
        ;;
    *)
        echo "Unknown option: $ACTION (use --help for usage)" >&2
        exit 2
        ;;
esac
