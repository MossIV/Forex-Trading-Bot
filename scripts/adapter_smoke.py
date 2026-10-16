"""Broker-agnostic adapter smoke test — the G-1 gate.

Exercises the `BrokerAdapter` contract against a live adapter, so it works for any
implementation (Open API now, `PaperBrokerAdapter` later). It is the check that
answers: *does this adapter actually satisfy the interface it claims to?*

Read-only: it connects, reads, and disconnects. **It places no orders.**

    .venv/Scripts/python.exe scripts/adapter_smoke.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.base_adapter import BrokerAdapter  # noqa: E402
from broker.openapi_adapter import OpenApiAdapter  # noqa: E402
from core.contracts import Timeframe  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    mark = "ok  " if condition else "FAIL"
    print(f"  [{mark}] {label}" + (f"  -- {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def main() -> int:
    if not load_env():
        return 2

    adapter = OpenApiAdapter(
        host=os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(os.environ.get("OPENAPI_PORT", "5036")),
        client_id=os.environ.get("OPENAPI_CLIENT_ID", ""),
        client_secret=os.environ.get("OPENAPI_CLIENT_SECRET", ""),
        access_token=os.environ.get("OPENAPI_ACCESS_TOKEN", ""),
        preload_symbols=UNIVERSE,      # one batched detail request, not a lazy per-symbol fetch
    )

    print("=== interface ===")
    check("adapter is a BrokerAdapter", isinstance(adapter, BrokerAdapter))
    check("adapter declares a name", bool(adapter.name), adapter.name)

    print("\n=== connect (G-1) ===")
    if not adapter.connect():
        print("  connect() returned False — cannot continue")
        return 1
    check("connect() returned True", True)
    check("is_connected()", adapter.is_connected())
    check("health() is usable", adapter.health().is_usable, adapter.health().message)

    try:
        print("\n=== account ===")
        state = adapter.get_account_state()
        print(f"  balance={state.balance:.2f} {state.currency}  equity={state.equity:.2f}  "
              f"margin={state.margin:.2f}  free={state.free_margin:.2f}  "
              f"margin_level={state.margin_level}")
        check("balance is positive", state.balance > 0)
        check("equity >= balance - margin", state.equity >= state.balance - state.margin)
        check("currency is set", bool(state.currency), state.currency)

        print("\n=== symbol info (R-10.12 / V7) ===")
        infos = {}
        for name in UNIVERSE:
            try:
                info = adapter.get_symbol_info(name)
            except Exception as exc:  # noqa: BLE001
                check(f"{name} symbol info", False, str(exc))
                continue
            infos[name] = info
            print(f"  {name:<8} digits={info.digits}  pip={info.pip_size:g}  "
                  f"min_lot={info.min_lot:g}  step={info.lot_step:g}  "
                  f"max_lot={info.max_lot:g}  contract={info.contract_size:g}  "
                  f"quote={info.quote_currency}")
        check("all universe symbols resolved", len(infos) == len(UNIVERSE),
              f"{len(infos)}/{len(UNIVERSE)}")
        if infos:
            check("min_lot is 0.01 on every pair",
                  all(abs(i.min_lot - 0.01) < 1e-9 for i in infos.values()))
            check("lot_step is 0.01 on every pair",
                  all(abs(i.lot_step - 0.01) < 1e-9 for i in infos.values()))
            check("min_lot is tradeable size", all(i.is_tradeable_size(i.min_lot) for i in infos.values()))

        print("\n=== historical candles through the adapter (G-1) ===")
        for timeframe in (Timeframe.H4, Timeframe.D1):
            try:
                candles = adapter.get_ohlcv("EURUSD", timeframe, count=100)
            except Exception as exc:  # noqa: BLE001
                check(f"{timeframe.value} candles", False, str(exc))
                continue
            check(f"{timeframe.value} candles returned", len(candles) > 0, f"{len(candles)} bars")
            if candles:
                last = candles[-1]
                print(f"  {timeframe.value}: {candles[0].timestamp.date()} .. "
                      f"{last.timestamp.date()}  last close {last.close:.5f}")
                check(f"{timeframe.value} bars are time-ordered",
                      all(a.timestamp <= b.timestamp for a, b in zip(candles, candles[1:])))
                check(f"{timeframe.value} OHLC is coherent",
                      all(c.high >= c.low and c.high >= c.open and c.high >= c.close
                          and c.low <= c.open and c.low <= c.close for c in candles))

        print("\n=== open positions ===")
        positions = adapter.get_open_positions()
        print(f"  {len(positions)} open position(s)")
        for p in positions:
            print(f"    ticket={p.ticket} {p.symbol} {p.direction.value} size={p.size} "
                  f"open={p.open_price} sl={p.sl} tp={p.tp}")
        check("get_open_positions() returned a list", isinstance(positions, list))

        print("\n=== reconciliation (R-12.3) ===")
        positions, issues = adapter.reconcile()
        print(f"  {len(positions)} position(s), {len(issues)} issue(s)")
        for issue in issues:
            print(f"    ! {issue}")
        check("startup reconciliation is clean", not issues)
    finally:
        adapter.disconnect()

    print("\n=== G-1 ===")
    if failures:
        print(f"  {len(failures)} check(s) FAILED:")
        for item in failures:
            print(f"    - {item}")
        return 1
    print("  All adapter contract checks passed against the live broker.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
