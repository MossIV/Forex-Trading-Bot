#!/usr/bin/env bash
# One-click 24/7 unattended launcher for the Alpaca 5-Macro Risk-Parity Paper Trading Daemon (D-075/D-076).
#
# Usage:
#   ./start_paper_daemon.sh              # Start 24/7 background paper daemon (M3, $1,860 cap, 15m verbose heartbeat)
#   ./start_paper_daemon.sh --fg         # Run in foreground (tmux / screen / Docker)
#   ./start_paper_daemon.sh --status     # Check daemon PID + live Alpaca portfolio / KillSwitch / slippage
#   ./start_paper_daemon.sh --logs       # Follow live rotating log (logs/alpaca_macro_rp.log)
#   ./start_paper_daemon.sh --dry-run    # Run read-only blotter preview (zero orders)
#   ./start_paper_daemon.sh --stop       # Stop background daemon gracefully (SIGTERM)
#   ./start_paper_daemon.sh --restart    # Graceful restart
#
# Optional env overrides:
#   PRESET=m3|m1|m4           (default: m3 — Weekly BIL + 2% deadband)
#   CAPITAL_CAP_USD=1860      (default: 1860 ~= 3,400 NZD; set to "none" for 100% of paper account)
#   HEARTBEAT_MINUTES=15      (default: 15; set to 0 to disable heartbeat)
#   VERBOSE=1                 (default: 1 — logs per-position breakdown on each heartbeat)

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
RUNNER="$SCRIPT_DIR/scripts/alpaca_macro_runner.py"

mkdir -p "$SCRIPT_DIR/state" "$SCRIPT_DIR/logs"

resolve_python() {
    if [[ -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
        echo "$SCRIPT_DIR/.venv/bin/python"
        return 0
    fi
    if [[ -x "$SCRIPT_DIR/.venv/Scripts/python.exe" ]]; then
        echo "$SCRIPT_DIR/.venv/Scripts/python.exe"
        return 0
    fi
    echo "Creating Python virtual environment in .venv ..." >&2
    local py_bin="python3"
    command -v python3.11 >/dev/null 2>&1 && py_bin="python3.11"
    command -v "$py_bin" >/dev/null 2>&1 || py_bin="python"
    "$py_bin" -m venv "$SCRIPT_DIR/.venv"
    if [[ -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
        "$SCRIPT_DIR/.venv/bin/pip" install --quiet -e "$SCRIPT_DIR"
        echo "$SCRIPT_DIR/.venv/bin/python"
    else
        "$SCRIPT_DIR/.venv/Scripts/pip.exe" install --quiet -e "$SCRIPT_DIR"
        echo "$SCRIPT_DIR/.venv/Scripts/python.exe"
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
    nohup env PYTHONUNBUFFERED=1 "$py" "$RUNNER" --daemon --daemon-execute "${COMMON_ARGS[@]}" >/dev/null 2>&1 &
    local pid=$!
    echo "$pid" > "$PID_FILE"

    sleep 2
    if kill -0 "$pid" 2>/dev/null; then
        echo "Started cleanly (PID $pid)."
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
        echo "ERROR: Daemon exited immediately. Check $LOG_FILE for details." >&2
        [[ -f "$LOG_FILE" ]] && tail -n 20 "$LOG_FILE" >&2
        exit 1
    fi
}

ACTION="${1:---start}"
case "$ACTION" in
    --start|"")
        start_daemon 0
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
        exec "$py" "$RUNNER" --status --preset "$PRESET" --state "$STATE_FILE"
        ;;
    --dry-run)
        check_env
        py="$(resolve_python)"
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
        sed -n '2,18p' "$0"
        ;;
    *)
        echo "Unknown option: $ACTION (use --help for usage)" >&2
        exit 2
        ;;
esac
