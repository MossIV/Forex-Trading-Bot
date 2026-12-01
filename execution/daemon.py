"""24/7 scheduler loop for unattended Alpaca paper/live execution."""
from __future__ import annotations

import signal
import time
from datetime import date, datetime, timezone
from typing import Any, Callable

from broker.alpaca_client import AlpacaClient
from core.alerts import send_alert
from execution.rebalancer import (
    execute_rebalance_cycle,
    reconcile_pending_orders,
    reconcile_sleeve_dividends,
    run_snapshot,
)
from execution.reporting import NY, format_heartbeat, logger
from risk.alpaca_state import AlpacaStateStore, rebalance_period_key
from strategies.macro_risk_parity import MacroRiskParityConfig

SPREAD_RETRY_COOLDOWN_S = 15.0 * 60.0
MAX_ERROR_RETRIES = 3
ERROR_RETRY_COOLDOWN_S = 15.0 * 60.0
DIVIDEND_SYNC_COOLDOWN_S = 60.0 * 60.0

__all__ = [
    "SPREAD_RETRY_COOLDOWN_S",
    "MAX_ERROR_RETRIES",
    "ERROR_RETRY_COOLDOWN_S",
    "DIVIDEND_SYNC_COOLDOWN_S",
    "run_daemon",
]


def run_daemon(
    client: AlpacaClient,
    store: AlpacaStateStore,
    cfg: MacroRiskParityConfig,
    *,
    execute: bool,
    capital_cap_usd: float | None,
    feed: str,
    heartbeat_minutes: float = 15.0,
    verbose: bool = False,
    poll_seconds: float = 60.0,
    spread_cooldown_s: float = SPREAD_RETRY_COOLDOWN_S,
    error_cooldown_s: float = ERROR_RETRY_COOLDOWN_S,
    max_ticks: int | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> int:
    """24/7 Linux-friendly scheduler loop: daily 16:05 NY snapshot + weekly/biweekly 09:35 NY rebalance."""
    stop_requested = False

    def _handle_stop(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        logger.info("DAEMON SHUTDOWN requested by signal %s; exiting cleanly after current tick.", signum)

    prev_handlers: dict[int, Any] = {}
    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                prev_handlers[int(sig)] = signal.getsignal(sig)
                signal.signal(sig, _handle_stop)
            except ValueError:  # non-main thread during tests
                pass

    mode_str = "PAPER_EXEC" if (execute and client.is_paper) else ("LIVE_EXEC" if execute else "DRY_RUN")
    logger.info(
        "DAEMON START | mode=%s preset=%s cadence=%s cap=%s heartbeat=%gm verbose=%s",
        mode_str,
        cfg.preset,
        cfg.rebalance_cadence,
        f"${capital_cap_usd:,.2f}" if capital_cap_usd else "100%_equity",
        heartbeat_minutes,
        verbose,
    )

    started_mono = time.monotonic()
    last_hb_mono = -1e9
    last_div_sync_mono = -1e9
    next_rebalance_retry_mono = -1e9
    last_err_alert_mono = -1e9
    last_pause_alert_mono = -1e9
    hb_interval_s = max(0.0, float(heartbeat_minutes) * 60.0)
    last_snapshot_date: date | None = None
    last_kill_state: str | None = None
    dry_run_failures: dict[str, int] = {}
    ticks = 0

    def _notify_paused(pkey: str, err_count: int, detail: str) -> None:
        nonlocal last_pause_alert_mono
        if store.period_error_alert_sent(pkey, cfg.preset):
            return
        now_m = time.monotonic()
        if (now_m - last_pause_alert_mono) < 1800.0:
            return
        last_pause_alert_mono = now_m
        delivered = send_alert(
            f"[{mode_str}] Rebalance PAUSED ({pkey})",
            f"Reached {err_count}/{MAX_ERROR_RETRIES} failures ({detail}) for {pkey} ({cfg.preset}).\n"
            "Automatic retries paused for this period; inspect logs and run --force if appropriate.",
            level="error",
        )
        if delivered:
            store.mark_period_error_alert_sent(pkey, cfg.preset)

    try:
        while not stop_requested:
            try:
                now_utc = now_fn() if now_fn is not None else datetime.now(timezone.utc)
                ny_now = now_utc.astimezone(NY)
                now_mono = time.monotonic()
                clock = client.get_clock()
                pkey = rebalance_period_key(ny_now.date(), cfg.rebalance_cadence)
                period_done = store.has_completed_period(pkey, cfg.preset)
                error_retries = (
                    store.failure_retry_count(pkey, cfg.preset)
                    if execute
                    else dry_run_failures.get(pkey, 0)
                )
                error_paused = error_retries >= MAX_ERROR_RETRIES

                if execute and error_paused and not period_done:
                    _notify_paused(pkey, error_retries, "previously paused")

                # 1. Rebalance window: first open market day of the period, >= 09:35 NY (5m auction settle)
                if (
                    clock.is_open
                    and (9, 35) <= (ny_now.hour, ny_now.minute) < (15, 45)
                    and not period_done
                    and not error_paused
                    and now_mono >= next_rebalance_retry_mono
                ):
                    logger.info("REBALANCE TRIGGER | ny=%s period=%s preset=%s", ny_now.strftime("%Y-%m-%d %H:%M %Z"), pkey, cfg.preset)
                    try:
                        rc, _ = execute_rebalance_cycle(
                            client, store, cfg,
                            dry_run=not execute,
                            capital_cap_usd=capital_cap_usd,
                            feed=feed,
                            now_utc=now_utc,
                        )
                    except Exception as exc:  # noqa: BLE001 - route rebalance exceptions through backoff & retry cap
                        logger.error("REBALANCE EXCEPTION | period=%s %s: %s", pkey, type(exc).__name__, exc)
                        next_rebalance_retry_mono = time.monotonic() + error_cooldown_s
                        if execute:
                            store.record_safety_block(pkey, cfg.preset)
                            new_err_count = store.failure_retry_count(pkey, cfg.preset)
                            if new_err_count >= MAX_ERROR_RETRIES:
                                logger.error(
                                    "REBALANCE PAUSED | period=%s preset=%s hit max error retries (%d); manual --force required.",
                                    pkey, cfg.preset, MAX_ERROR_RETRIES,
                                )
                                _notify_paused(pkey, new_err_count, f"last={type(exc).__name__}")
                        else:
                            dry_run_failures[pkey] = dry_run_failures.get(pkey, 0) + 1
                    else:
                        logger.info("REBALANCE RESULT | period=%s exit_code=%d", pkey, rc)
                        if rc == 6:
                            next_rebalance_retry_mono = time.monotonic() + spread_cooldown_s
                        elif rc in (3, 5):
                            next_rebalance_retry_mono = time.monotonic() + error_cooldown_s
                            if execute:
                                if rc == 3:
                                    store.record_safety_block(pkey, cfg.preset)
                                new_err_count = store.failure_retry_count(pkey, cfg.preset)
                                if new_err_count >= MAX_ERROR_RETRIES:
                                    logger.error(
                                        "REBALANCE PAUSED | period=%s preset=%s hit max error retries (%d); manual --force required.",
                                        pkey, cfg.preset, MAX_ERROR_RETRIES,
                                    )
                                    _notify_paused(pkey, new_err_count, f"last rc={rc}")
                            else:
                                dry_run_failures[pkey] = dry_run_failures.get(pkey, 0) + 1
                    period_done = store.has_completed_period(pkey, cfg.preset)

                # 2. Daily EOD MTM snapshot at >= 16:05 NY on weekdays (execution mode only)
                if (
                    execute
                    and ny_now.weekday() < 5
                    and (ny_now.hour, ny_now.minute) >= (16, 5)
                    and last_snapshot_date != ny_now.date()
                ):
                    snap_rc = run_snapshot(client, store, cfg, capital_cap_usd)
                    if snap_rc == 0:
                        last_snapshot_date = ny_now.date()
                        logger.info("EOD SNAPSHOT recorded for %s", ny_now.date().isoformat())
                    else:
                        logger.warning("EOD SNAPSHOT deferred (rc=%d) for %s", snap_rc, ny_now.date().isoformat())

                # 3. Lightweight verbose heartbeat
                now_mono = time.monotonic()
                if hb_interval_s > 0.0 and (now_mono - last_hb_mono) >= hb_interval_s:
                    if execute:
                        reconcile_pending_orders(client, store, capital_cap_usd, symbols=cfg.all_symbols)
                        if (now_mono - last_div_sync_mono) >= DIVIDEND_SYNC_COOLDOWN_S:
                            reconcile_sleeve_dividends(client, store, cfg, capital_cap_usd)
                            last_div_sync_mono = now_mono
                    open_orders = [o for o in client.list_open_orders() if o.symbol in cfg.all_symbols]
                    still_pending = store.unreconciled_orders(
                        include_sleeve=(capital_cap_usd is not None),
                        symbols=cfg.all_symbols,
                    )
                    if open_orders or still_pending:
                        logger.info(
                            "HEARTBEAT | mode=%s period=%s | reconciliation pending: %d unresolved managed order(s) (%d open broker)",
                            mode_str, pkey, len(still_pending), len(open_orders),
                        )
                    else:
                        sleeve_cash_before = store.get_kv("sleeve_cash_usd") if capital_cap_usd is not None else None
                        account = client.get_account()
                        positions = client.list_positions()
                        sleeve_cash_after = store.get_kv("sleeve_cash_usd") if capital_cap_usd is not None else None
                        if capital_cap_usd is not None and sleeve_cash_before != sleeve_cash_after:
                            logger.info(
                                "HEARTBEAT | mode=%s period=%s | deferred: sleeve cash changed during position read",
                                mode_str, pkey,
                            )
                        else:
                            managed_val = sum(p.market_value for s, p in positions.items() if s in cfg.all_symbols)
                            tracked_eq, _ = store.compute_tracked_equity(
                                account_equity=account.equity,
                                managed_pos_val=managed_val,
                                capital_cap_usd=capital_cap_usd,
                                persist=False,
                            )
                            _, kd, ks_dd = store.build_kill_switch(tracked_eq, advance_period=False, persist=False)
                            peak = max(tracked_eq, store.peak_equity_usd() or tracked_eq)
                            if last_kill_state is not None and kd.state.value != last_kill_state:
                                send_alert(
                                    f"[{mode_str}] KillSwitch -> {kd.state.value.upper()}",
                                    f"Transition: {last_kill_state} -> {kd.state.value}\n"
                                    f"Equity: ${tracked_eq:,.2f} | Peak: ${peak:,.2f} | DD: {ks_dd:.2%}",
                                    level="error" if kd.state.value != "normal" else "info",
                                )
                            last_kill_state = kd.state.value
                            hb = format_heartbeat(
                                mode=mode_str,
                                cfg=cfg,
                                clock=clock,
                                equity_usd=tracked_eq,
                                peak_usd=peak,
                                drawdown_pct=ks_dd,
                                kill_state=kd.state.value,
                                period_key=pkey,
                                period_done=period_done,
                                positions=positions,
                                uptime_seconds=now_mono - started_mono,
                                verbose=verbose,
                            )
                            logger.info("%s", hb)
                    last_hb_mono = now_mono
            except Exception as exc:  # noqa: BLE001 - daemon logs loud error and retries next tick
                logger.error("DAEMON TICK ERROR: %s", exc)
                if (time.monotonic() - last_err_alert_mono) >= 1800.0:
                    send_alert(
                        f"[{mode_str}] Daemon Tick Error",
                        f"{type(exc).__name__}: {exc}",
                        level="error",
                    )
                    last_err_alert_mono = time.monotonic()

            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break

            sleep_end = time.monotonic() + poll_seconds
            while not stop_requested and time.monotonic() < sleep_end:
                time.sleep(min(1.0, max(0.05, sleep_end - time.monotonic())))
    finally:
        for sig_num, handler in prev_handlers.items():
            try:
                signal.signal(sig_num, handler)
            except ValueError:
                pass

    logger.info("DAEMON STOPPED cleanly.")
    return 0
