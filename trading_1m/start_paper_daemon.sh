#!/usr/bin/env bash
# Dedicated paper-account launcher for the SPY 1-Minute VWAP/RVOL Options Trading Bot (trading_1m).
# Uses its own isolated `.env` (trading_1m/.env by default) so it never collides with the root bot's account.
#
# Usage:
#   ./trading_1m/start_paper_daemon.sh              # Start 24/7 background paper daemon
#   ./trading_1m/start_paper_daemon.sh --check      # Preflight check (Python >= 3.11, alpaca-py, .env, paper account)
#   ./trading_1m/start_paper_daemon.sh --fg         # Run in foreground (tmux / screen / Docker / systemd)
#   ./trading_1m/start_paper_daemon.sh --dry-run    # Stream live bars & log signals without submitting orders
#   ./trading_1m/start_paper_daemon.sh --status     # Show daemon PID, RiskManager state, and live Alpaca paper status
#   ./trading_1m/start_paper_daemon.sh --logs       # Follow live rotating log (trading_1m/logs/trading_1m.log)
#   ./trading_1m/start_paper_daemon.sh --stop       # Stop background daemon gracefully (SIGTERM)
#   ./trading_1m/start_paper_daemon.sh --restart    # Graceful restart
#   ./trading_1m/start_paper_daemon.sh --env-file /path/to/paper_1m.env --start
#
# Optional env overrides:
#   PYTHON_BIN=/path/to/python3    (optional explicit Python >= 3.11 path)
#   ENV_FILE=/path/to/trading_1m/.env

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/.env}"
ACTION="--start"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --env-file)
            if [[ $# -lt 2 ]]; then
                echo "ERROR: --env-file requires a path argument." >&2
                exit 2
            fi
            ENV_FILE="$2"
            shift 2
            ;;
        --env-file=*)
            ENV_FILE="${1#*=}"
            shift
            ;;
        --start|--check|--preflight|--fg|--foreground|--dry-run|--status|--logs|--stop|--restart|-h|--help)
            ACTION="$1"
            shift
            ;;
        *)
            echo "Unknown option: $1 (use --help for usage)" >&2
            exit 2
            ;;
    esac
done

PID_FILE="$SCRIPT_DIR/state/trading_1m.pid"
DEFAULT_LOG_FILE="$SCRIPT_DIR/logs/trading_1m.log"
ERR_LOG="$SCRIPT_DIR/logs/daemon_stderr.log"

mkdir -p "$SCRIPT_DIR/state" "$SCRIPT_DIR/logs"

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
        "$REPO_ROOT/.venv/bin/python"
        "$REPO_ROOT/.venv/Scripts/python.exe"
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

    echo "ERROR: Python >= 3.11 is required." >&2
    exit 2
}

verify_runtime() {
    local py="$1"
    if ! "$py" -c '
import alpaca, dotenv, pydantic
from zoneinfo import ZoneInfo
ZoneInfo("America/New_York")
' 2>/dev/null; then
        echo "ERROR: Runtime check failed (requires alpaca-py, pydantic, python-dotenv, and America/New_York tzdata)." >&2
        echo "Install with: uv pip install -r trading_1m/requirements.txt" >&2
        exit 2
    fi
}

check_env() {
    local py="$1"
    if [[ ! -f "$ENV_FILE" ]]; then
        echo "ERROR: $ENV_FILE not found." >&2
        echo "Create an isolated paper-account env file:" >&2
        echo "  cp trading_1m/.env.example trading_1m/.env" >&2
        echo "and populate APCA_API_KEY_ID / APCA_API_SECRET_KEY for your dedicated 1m paper account." >&2
        exit 2
    fi
    "$py" - "$ENV_FILE" <<'PY'
import sys
from trading_1m.config import load_config

env_file = sys.argv[1]
try:
    cfg = load_config(env_file, require_credentials=True)
except Exception as exc:
    print(f"ERROR: Invalid trading_1m configuration in {env_file}: {exc}", file=sys.stderr)
    raise SystemExit(2)

if not cfg.broker.paper:
    print(
        f"ERROR: Refusing to launch {env_file} with start_paper_daemon.sh because PAPER=false. "
        "Run live mode explicitly after verification.",
        file=sys.stderr,
    )
    raise SystemExit(2)
PY
}

resolve_log_file() {
    local py="$1"
    if [[ -f "$ENV_FILE" ]]; then
        "$py" - "$ENV_FILE" "$DEFAULT_LOG_FILE" <<'PY'
import sys
from trading_1m.config import load_config

try:
    cfg = load_config(sys.argv[1], require_credentials=False)
    print(cfg.logging.log_file or sys.argv[2])
except Exception:
    print(sys.argv[2])
PY
    else
        echo "$DEFAULT_LOG_FILE"
    fi
}

is_running() {
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(cat "$PID_FILE" 2>/dev/null || true)"
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            if [[ -r "/proc/$pid/cmdline" ]]; then
                if tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "trading_1m.main"; then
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
    echo "Packages : OK (alpaca-py, pydantic, python-dotenv, America/New_York tzdata)"
    check_env "$py"
    echo "Env file : OK ($ENV_FILE; PAPER=true; credentials redacted)"
    "$py" - "$ENV_FILE" <<'PY'
import sys
from alpaca.trading.client import TradingClient
from trading_1m.config import load_config

cfg = load_config(sys.argv[1], require_credentials=True)
client = TradingClient(
    api_key=cfg.broker.api_key_id.get_secret_value(),
    secret_key=cfg.broker.api_secret_key.get_secret_value(),
    paper=cfg.broker.paper,
)
clk = client.get_clock()
acct = client.get_account()
opt_level = getattr(acct, "options_approved_level", getattr(acct, "options_trading_level", "N/A"))
print(
    f"Alpaca   : OK (paper={cfg.broker.paper}, feed={cfg.broker.data_feed.value}, "
    f"exclusive={cfg.broker.exclusive_target_control}, status={acct.status}, "
    f"options_level={opt_level}, market_open={clk.is_open}, "
    f"equity=${float(acct.equity):,.2f}, buying_power=${float(acct.buying_power):,.2f})"
)
PY
    echo "Preflight: ALL CHECKS PASSED."
}

print_status() {
    if is_running; then
        echo "Daemon process: RUNNING (PID $(cat "$PID_FILE"))"
    else
        echo "Daemon process: STOPPED"
    fi
    local py
    py="$(resolve_python)"
    verify_runtime "$py"
    check_env "$py"
    "$py" - "$ENV_FILE" <<'PY'
import sys
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import QueryOrderStatus
from alpaca.trading.requests import GetOrdersRequest
from trading_1m.config import load_config
from trading_1m.risk_manager import RiskManager, build_state_context

cfg = load_config(sys.argv[1], require_credentials=True)
rm = RiskManager(
    risk_config=cfg.risk,
    session_config=cfg.session,
    state_context=build_state_context(cfg.broker),
)
print(
    f"RiskState: session={rm.session_date} realized_pnl=${rm.realized_pnl_usd:,.2f} "
    f"flattened={rm.flattened_today} kill_switch={rm.kill_switch_active} "
    f"unresolved={len(rm.unresolved_orders)} active_intents={len(rm.active_order_identities)}"
)
if rm.kill_switch_reason:
    print(f"KillReason: {rm.kill_switch_reason}")

client = TradingClient(
    api_key=cfg.broker.api_key_id.get_secret_value(),
    secret_key=cfg.broker.api_secret_key.get_secret_value(),
    paper=cfg.broker.paper,
)
acct = client.get_account()
clk = client.get_clock()
positions = client.get_all_positions()
open_orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))
target_sym = cfg.broker.symbol.upper()
opt_positions = [
    p for p in positions
    if str(getattr(p, "underlying_symbol", "") or "").upper() == target_sym
    or str(getattr(p, "symbol", "")).upper().startswith(target_sym)
]
print(
    f"Account  : status={acct.status} equity=${float(acct.equity):,.2f} "
    f"cash=${float(acct.cash):,.2f} market_open={clk.is_open} "
    f"open_orders={len(open_orders)} target_positions={len(opt_positions)}"
)
for p in opt_positions:
    print(f"  POS {p.symbol} qty={p.qty} avg_entry={p.avg_entry_price} unrealized_pl={p.unrealized_pl}")
for o in open_orders:
    print(f"  ORD {o.id} {o.symbol} {o.side} qty={o.qty} limit={o.limit_price} status={o.status}")
PY
}

stop_daemon() {
    if ! is_running; then
        echo "Daemon is not running."
        rm -f "$PID_FILE"
        return 0
    fi
    local pid
    pid="$(cat "$PID_FILE")"
    echo "Sending SIGTERM to trading_1m paper daemon (PID $pid)..."
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PID_FILE"
            echo "Daemon stopped cleanly."
            return 0
        fi
        sleep 1
    done
    echo "WARNING: Daemon did not exit within 20s; sending SIGKILL." >&2
    kill -KILL "$pid" 2>/dev/null || true
    rm -f "$PID_FILE"
}

start_daemon() {
    local foreground="${1:-0}"
    local py
    py="$(resolve_python)"
    verify_runtime "$py"
    check_env "$py"
    local log_file
    log_file="$(resolve_log_file "$py")"

    if [[ "$foreground" == "1" ]]; then
        if is_running; then
            echo "trading_1m paper daemon is already running (PID $(cat "$PID_FILE")). Stop it before --fg." >&2
            exit 1
        fi
        echo "Launching trading_1m SPY paper daemon in foreground (env=$ENV_FILE, Ctrl+C to stop)..."
        exec env PYTHONUNBUFFERED=1 "$py" -m trading_1m.main --env-file "$ENV_FILE"
    fi

    if is_running; then
        echo "trading_1m paper daemon is already running (PID $(cat "$PID_FILE"))."
        echo "Use './trading_1m/start_paper_daemon.sh --status' or './trading_1m/start_paper_daemon.sh --logs'."
        return 0
    fi

    echo "Starting trading_1m SPY paper daemon (env=$ENV_FILE)..."
    : > "$ERR_LOG"
    nohup env PYTHONUNBUFFERED=1 "$py" -m trading_1m.main --env-file "$ENV_FILE" </dev/null >/dev/null 2>>"$ERR_LOG" &
    local pid=$!
    disown "$pid" 2>/dev/null || true
    echo "$pid" > "$PID_FILE"

    sleep 2
    if is_running; then
        echo "Started cleanly (PID $pid, Python: $py)."
        echo "Log file : $log_file"
        echo "Watch    : ./trading_1m/start_paper_daemon.sh --logs"
        echo "Status   : ./trading_1m/start_paper_daemon.sh --status"
        echo "Stop     : ./trading_1m/start_paper_daemon.sh --stop"
        if [[ -f "$log_file" ]]; then
            echo "--- Initial log ---"
            tail -n 5 "$log_file"
        fi
    else
        rm -f "$PID_FILE"
        echo "ERROR: Daemon exited immediately. Inspect logs below:" >&2
        [[ -s "$ERR_LOG" ]] && cat "$ERR_LOG" >&2
        [[ -f "$log_file" ]] && tail -n 20 "$log_file" >&2
        exit 1
    fi
}

case "$ACTION" in
    --start)
        start_daemon 0
        ;;
    --check|--preflight)
        run_preflight
        ;;
    --fg|--foreground)
        start_daemon 1
        ;;
    --dry-run)
        py="$(resolve_python)"
        verify_runtime "$py"
        check_env "$py"
        echo "Launching trading_1m in DRY-RUN mode (env=$ENV_FILE; zero orders submitted)..."
        exec env PYTHONUNBUFFERED=1 "$py" -m trading_1m.main --env-file "$ENV_FILE" --dry-run
        ;;
    --stop)
        stop_daemon
        ;;
    --restart)
        stop_daemon
        start_daemon 0
        ;;
    --status)
        print_status
        ;;
    --logs)
        py="$(resolve_python)"
        log_file="$(resolve_log_file "$py")"
        if [[ ! -f "$log_file" ]]; then
            echo "No log file yet at $log_file. Start the daemon first."
            exit 1
        fi
        exec tail -n 40 -f "$log_file"
        ;;
    -h|--help)
        sed -n '2,19p' "$0"
        ;;
esac
