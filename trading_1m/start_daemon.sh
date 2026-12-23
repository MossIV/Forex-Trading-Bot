#!/usr/bin/env bash
# Unattended launcher for the SPY 1-Minute VWAP/RVOL Options Trading Bot (trading_1m).
# Supports Linux (Ubuntu/Debian/Oracle Linux), macOS, and Windows Git Bash.
#
# Usage:
#   ./trading_1m/start_daemon.sh              # Start background daemon (nohup + PID file)
#   ./trading_1m/start_daemon.sh --check      # Preflight check (Python >= 3.11, deps, tzdata, .env, Alpaca clock/account)
#   ./trading_1m/start_daemon.sh --dry-run    # Run read-only dry-run mode in foreground (zero orders)
#   ./trading_1m/start_daemon.sh --fg         # Run in foreground (tmux / screen / Docker / systemd)
#   ./trading_1m/start_daemon.sh --status     # Check daemon PID, health.json, SQLite journal, RiskState, and live Alpaca status
#   ./trading_1m/start_daemon.sh --logs       # Follow rotating log (trading_1m/logs/trading_1m.log)
#   ./trading_1m/start_daemon.sh --stop       # Stop background daemon gracefully (SIGINT so open orders cancel & journal drains)
#   ./trading_1m/start_daemon.sh --restart    # Graceful restart
#   ./trading_1m/start_daemon.sh --env-file /path/to/.env --start
#
# Optional env overrides:
#   PYTHON_BIN=/opt/forex-trading-bot/.venv/bin/python
#   ENV_FILE=/opt/forex-trading-bot/trading_1m/.env

set -euo pipefail

BOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$BOT_DIR/.." && pwd)"
cd "$ROOT_DIR"

ENV_FILE="${ENV_FILE:-$BOT_DIR/.env}"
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

STATE_DIR="$BOT_DIR/state"
LOG_DIR="$BOT_DIR/logs"
PID_FILE="$STATE_DIR/trading_1m.pid"
HEALTH_FILE="$STATE_DIR/health.json"
JOURNAL_DB="$STATE_DIR/trades.db"
DEFAULT_LOG_FILE="$LOG_DIR/trading_1m.log"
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

    echo "ERROR: Python >= 3.11 is required. Install deps via 'pip install -r trading_1m/requirements.txt'." >&2
    exit 2
}

verify_runtime() {
    local py="$1"
    if ! "$py" -c '
import dotenv, pydantic, requests, alpaca.trading.client
from zoneinfo import ZoneInfo
ZoneInfo("America/New_York")
' 2>/dev/null; then
        echo "ERROR: Python dependency preflight failed (requires alpaca-py, pydantic, python-dotenv, requests, tzdata)." >&2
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
    echo "Deps     : OK (alpaca-py, pydantic, python-dotenv, requests, America/New_York tzdata)"
    check_env
    echo "Env file : OK ($ENV_FILE)"
    "$py" - "$ENV_FILE" <<'PY'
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
opt_level = getattr(acct, "options_approved_level", getattr(acct, "options_trading_level", "N/A"))
bw_list = [f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')}" for s, e in cfg.strategy.macro_blackout_windows_et]
bw_str = ",".join(bw_list) if bw_list else "none"
print(
    f"Alpaca   : OK (paper={cfg.broker.paper}, feed={cfg.broker.data_feed.value}, "
    f"exclusive={cfg.broker.exclusive_target_control}, status={acct.status}, "
    f"options_level={opt_level}, market_open={clk.is_open}, "
    f"equity=${float(acct.equity):,.2f}, buying_power=${float(acct.buying_power):,.2f}, "
    f"sizing={cfg.risk.sizing_mode}, risk_per_trade=${cfg.risk.risk_per_trade_usd:.2f}, "
    f"blackout_windows={bw_str})"
)
PY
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
    local log_file
    log_file="$(resolve_log_file "$py")"

    local cmd=("$py" "-m" "trading_1m.main" "--env-file" "$ENV_FILE")
    if [[ "$dry_run" == "1" ]]; then
        cmd+=("--dry-run")
        echo "Launching trading_1m in DRY-RUN foreground mode (env=$ENV_FILE; zero orders)..."
        exec env PYTHONUNBUFFERED=1 "${cmd[@]}"
    fi

    if is_running; then
        echo "trading_1m daemon is already running (PID $(cat "$PID_FILE"))."
        echo "Use './trading_1m/start_daemon.sh --status' or './trading_1m/start_daemon.sh --logs'."
        return 0
    fi

    if [[ "$foreground" == "1" ]]; then
        echo "Launching trading_1m in foreground (env=$ENV_FILE, Ctrl+C to stop)..."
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
        echo "Log file : $log_file"
        echo "Health   : $HEALTH_FILE"
        echo "Journal  : $JOURNAL_DB"
        echo "Watch    : ./trading_1m/start_daemon.sh --logs"
        echo "Status   : ./trading_1m/start_daemon.sh --status"
        echo "Stop     : ./trading_1m/start_daemon.sh --stop"
        if [[ -f "$log_file" ]]; then
            echo "--- Initial log ---"
            tail -n 5 "$log_file"
        fi
    else
        rm -f "$PID_FILE"
        echo "ERROR: Daemon exited immediately. Inspect logs below:" >&2
        [[ -s "$OUT_LOG" ]] && cat "$OUT_LOG" >&2
        [[ -f "$log_file" ]] && tail -n 20 "$log_file" >&2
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
    "$py" - "$HEALTH_FILE" "$JOURNAL_DB" "$ENV_FILE" <<'PY'
import json
import sqlite3
import sys
from pathlib import Path

health_path = Path(sys.argv[1])
journal_path = Path(sys.argv[2])
env_path = Path(sys.argv[3])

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

if env_path.is_file():
    cfg = None
    try:
        from trading_1m.config import load_config
        from trading_1m.risk_manager import RiskManager, build_state_context

        cfg = load_config(str(env_path), require_credentials=True)
        rm = RiskManager(
            risk_config=cfg.risk,
            session_config=cfg.session,
            state_context=build_state_context(cfg.broker),
        )
        print(
            f"RiskState      : session={rm.session_date} realized_pnl=${rm.realized_pnl_usd:,.2f} "
            f"flattened={rm.flattened_today} kill_switch={rm.kill_switch_active} "
            f"unresolved={len(rm.unresolved_orders)} active_intents={len(rm.active_order_identities)}"
        )
        if rm.kill_switch_reason:
            print(f"KillReason     : {rm.kill_switch_reason}")
    except Exception as exc:
        print(f"RiskState      : unavailable ({exc})")

    if cfg is not None:
        try:
            from alpaca.trading.client import TradingClient
            from alpaca.trading.enums import QueryOrderStatus
            from alpaca.trading.requests import GetOrdersRequest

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
                f"Account        : status={acct.status} equity=${float(acct.equity):,.2f} "
                f"cash=${float(acct.cash):,.2f} market_open={clk.is_open} "
                f"open_orders={len(open_orders)} target_positions={len(opt_positions)}"
            )
            for p in opt_positions:
                print(
                    f"  POS {p.symbol} qty={p.qty} avg_entry={p.avg_entry_price} "
                    f"unrealized_pl={p.unrealized_pl}"
                )
            for o in open_orders:
                print(
                    f"  ORD {o.id} {o.symbol} {o.side} qty={o.qty} "
                    f"limit={o.limit_price} status={o.status}"
                )
        except Exception as exc:
            print(f"Account        : unavailable ({exc})")
PY
}

case "$ACTION" in
    --start)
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
        py="$(resolve_python)"
        log_file="$(resolve_log_file "$py")"
        if [[ ! -f "$log_file" ]]; then
            echo "No log file yet at $log_file. Start the daemon first."
            exit 1
        fi
        exec tail -n 40 -f "$log_file"
        ;;
    -h|--help)
        sed -n '2,20p' "$0"
        ;;
esac
