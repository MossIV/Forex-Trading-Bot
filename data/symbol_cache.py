"""Broker symbol records, stored on disk so a backtest does not need a live token.

**Why this exists.** A backtest reads its bars from the cache — but it was still opening a
broker connection to fetch symbol records (spread, commission, swap, digits, lot size) and a
few recent prices for the FX table. Those are **account facts that do not change**, and needing
a valid access token to recompute them means an expired token blocks work that has nothing to
do with trading. That is exactly what happened: the refresh token was revoked and the trend
filter measurement could not run, despite every bar it needed being on disk.

**The rule this follows:** a backtest should run from stored data alone. The cache is
populated opportunistically whenever a live connection succeeds, and read when one does not.

**Staleness is a real risk and is surfaced rather than hidden.** A symbol record carries the
broker's spread, commission and swap values; if the broker changes them, a stale cache would
quietly keep costing trades at the old rates. :meth:`SymbolRecordCache.describe` reports when
it was written, and callers are expected to refresh it when they can.

**No secrets.** Symbol records contain no credentials — no client secret, no token. Only the
catalogue fields.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

__all__ = ["SymbolRecordCache", "DEFAULT_SYMBOL_CACHE_PATH"]

#: Sits beside the bar cache. Gitignored with the rest of the data — these are account facts,
#: not source.
DEFAULT_SYMBOL_CACHE_PATH = Path("reports/symbol_records.json")

#: Fields kept. Deliberately an allow-list rather than "everything the broker sent": the
#: record also carries ids and trading-session blobs that are noise here, and copying whatever
#: arrives is how a cache silently grows a dependency on an undocumented schema.
KEPT_FIELDS = (
    "symbolName", "symbolId", "baseAsset", "quoteAsset", "digits", "pipPosition", "lotSize",
    "measurementUnits", "minVolume", "maxVolume", "stepVolume", "commissionType",
    "preciseTradingCommissionRate", "preciseMinCommission", "minCommissionType",
    "swapCalculationType", "swapLong", "swapShort", "swapRollover3Days", "swapTime",
    "swapPeriod", "chargeSwapAtWeekends", "leverageId", "tradingMode", "scheduleTimeZone",
)


class SymbolRecordCache:
    """A JSON store of broker symbol records, keyed by symbol name."""

    def __init__(self, path: str | Path = DEFAULT_SYMBOL_CACHE_PATH) -> None:
        self.path = Path(path)

    # ------------------------------------------------------------------ #
    def save(self, records: Mapping[str, Mapping[str, Any]],
             fx_rates: Mapping[str, float] | None = None) -> int:
        """Write records, keeping only the fields this project actually uses.

        ``fx_rates`` is stored alongside because the account-currency table is derived from
        live prices, and without it an offline run cannot convert a trade's P&L into the
        account currency at all. Unlike the symbol records, **these are prices and they drift**
        — see the module docstring. The timestamp is recorded so the staleness is visible.
        """
        trimmed = {
            name.upper(): {k: v for k, v in record.items() if k in KEPT_FIELDS}
            for name, record in records.items()
        }
        payload: dict[str, Any] = {
            "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "symbols": trimmed,
        }
        if fx_rates is not None:
            payload["fx_rates"] = {k.upper(): float(v) for k, v in fx_rates.items()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        return len(trimmed)

    def _payload(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def load(self) -> dict[str, dict[str, Any]]:
        """Every stored record, or ``{}`` if there is no usable cache."""
        symbols = self._payload().get("symbols")
        return dict(symbols) if isinstance(symbols, dict) else {}

    def load_fx(self) -> dict[str, float]:
        """The stored FX table, or ``{}``. Empty means the caller must supply its own."""
        rates = self._payload().get("fx_rates")
        return {k: float(v) for k, v in rates.items()} if isinstance(rates, dict) else {}

    def get(self, symbol: str) -> dict[str, Any] | None:
        return self.load().get(symbol.upper())

    def written_at(self) -> datetime | None:
        payload = self._payload()
        try:
            return datetime.fromisoformat(payload["written_at"])
        except (KeyError, ValueError):
            return None

    def covers(self, symbols: list[str]) -> bool:
        """Whether every requested symbol is present. The check callers should make before
        deciding they can run offline."""
        stored = self.load()
        return all(s.upper() in stored for s in symbols)

    def describe(self) -> str:
        stored = self.load()
        if not stored:
            return f"SymbolRecordCache({self.path}: empty)"
        when = self.written_at()
        age = ""
        if when is not None:
            hours = (datetime.now(timezone.utc) - when).total_seconds() / 3600
            age = f", written {hours:.0f}h ago"
        return (f"SymbolRecordCache({self.path}: {len(stored)} symbols{age})")
