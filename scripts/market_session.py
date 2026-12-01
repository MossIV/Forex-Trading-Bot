"""Load the live market facts every analysis script needs, in one place.

Symbol records, an FX table, and cached bars. Extracted because `rollover_impact.py` and
`policy_robustness.py` both need it, and two copies of "how do we build the cost model" is
exactly how two analyses end up silently measuring different things.

The symbol records and the FX table come from the broker's own symbol list â€” the spreads,
commissions, and swap values are the account's, not assumptions. The bars come from the
cache, which was filled from the broker (D-037), so the grid matches.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import Candle, Timeframe  # noqa: E402
from costs.measured_spread import MeasuredSpreadLookup  # noqa: E402
from costs.model import CostModel, FxRates  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402
from data.symbol_cache import DEFAULT_SYMBOL_CACHE_PATH, SymbolRecordCache  # noqa: E402

#: The D-016 universe.
UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: The pivot currency every rate is expressed against.
ACCOUNT_CURRENCY = "NZD"

#: Where the NAS spread profile lives by default. Absent â†’ flat model, which is the
#: pre-D-048 behaviour and remains the default everywhere.
DEFAULT_PROFILE_PATH = os.environ.get(
    "SPREAD_PROFILE_PATH",
    r"Y:\Ben\hermes\data\home\Forex-Trading-Bot\reports\spread_profile.sqlite",
)


def load_env() -> bool:
    from core.env import load_env as _load
    return _load()


def _fetch_live(preset: str, bars: int) -> tuple[dict[str, dict], dict[str, float]]:
    """Connect, read the symbol records and enough prices to build the FX table.

    Kept separate so :func:`load_market` can treat the whole thing as optional â€” a live
    broker is a convenience for refreshing facts, not a requirement for a backtest.
    """
    import os as _os

    from broker.openapi_adapter import OpenApiAdapter

    adapter = OpenApiAdapter(
        host=_os.environ.get("OPENAPI_HOST", "demo.ctraderapi.com"),
        port=int(_os.environ.get("OPENAPI_PORT", "5036")),
        client_id=_os.environ["OPENAPI_CLIENT_ID"],
        client_secret=_os.environ["OPENAPI_CLIENT_SECRET"],
        access_token=_os.environ["OPENAPI_ACCESS_TOKEN"],
        preload_symbols=UNIVERSE + ["NZDUSD"],
    )
    if not adapter.connect():
        raise RuntimeError("could not connect to the broker for symbol records")

    records: dict[str, dict] = {}
    latest: dict[str, float] = {}
    try:
        for symbol in UNIVERSE + ["NZDUSD"]:
            records[symbol] = adapter._symbol_record(symbol)
            recent = adapter.get_ohlcv(symbol, Timeframe.H4, count=3)
            if recent:
                latest[symbol] = recent[-1].close
    finally:
        adapter.disconnect()

    return records, _rates_from(latest)


def _rates_from(latest: dict[str, float]) -> dict[str, float]:
    """Every rate as units of ACCOUNT_CURRENCY per unit of the currency, which is the
    direction ``FxRates.convert`` expects."""
    if "NZDUSD" not in latest:
        raise RuntimeError("cannot build the FX table without NZDUSD")
    nzd_per_usd = 1.0 / latest["NZDUSD"]
    rates: dict[str, float] = {"NZD": 1.0, "USD": nzd_per_usd}
    for code, pair in (("JPY", "USDJPY"), ("CAD", "USDCAD")):
        if pair in latest:
            rates[code] = nzd_per_usd / latest[pair]
    for code, pair in (("EUR", "EURUSD"), ("GBP", "GBPUSD"), ("AUD", "AUDUSD")):
        if pair in latest:
            rates[code] = latest[pair] * nzd_per_usd
    return rates


def load_market(
    *, preset: str, cache_path: str | Path = DEFAULT_CACHE_PATH,
    profile_path: str | Path | None = DEFAULT_PROFILE_PATH, bars: int = 8000,
    min_samples: int = 5,
    symbol_cache_path: str | Path = DEFAULT_SYMBOL_CACHE_PATH,
    offline: bool = False, quiet: bool = False,
    timeframe: Timeframe = Timeframe.H4,
) -> tuple[CostModel, CostModel, dict[str, list[Candle]]]:
    """Return ``(flat_model, measured_model, bars_by_symbol)``.

    ``measured_model`` has the time-aware spread attached; ``flat_model`` does not. Returning
    both is deliberate â€” every comparison should show what changed and by how much, and having
    the two side by side is what made D-048's 53% discrepancy visible.

    **A live broker is optional.** Symbol records and the FX table are account facts that do
    not change, so they are cached (``data/symbol_cache.py``) and the run proceeds offline when
    the broker is unavailable â€” which is what an expired token used to block, for no good
    reason. Set ``offline=True`` to skip the connection attempt entirely.

    ``timeframe`` selects which cached series to replay. It defaults to H4, so every existing
    caller is unaffected; M15 is available for the resolution work (D-053).
    """
    store = SymbolRecordCache(symbol_cache_path)
    records: dict[str, dict] = {}
    rates: dict[str, float] = {}

    if not offline:
        try:
            records, rates = _fetch_live(preset, bars)
            store.save(records, rates)          # refresh the cache opportunistically
            if not quiet:
                print(f"  live symbol records refreshed ({store.describe()})")
        except Exception as exc:                # noqa: BLE001 â€” any failure means "go offline"
            if not quiet:
                print(f"  live broker unavailable ({type(exc).__name__}); using the cache")

    if not records:
        records, rates = store.load(), store.load_fx()
        if not records:
            raise RuntimeError(
                f"no symbol records available: the broker is unreachable and "
                f"{symbol_cache_path} is empty. Run once with a valid token to populate it, "
                f"or renew the token with scripts/openapi_refresh.py"
            )
        if not quiet:
            print(f"  offline: {store.describe()}")
            when = store.written_at()
            if when is not None:
                hours = (datetime.now(timezone.utc) - when).total_seconds() / 3600
                if hours > 72:
                    print(f"  WARNING: symbol records are {hours / 24:.0f} days old; "
                          f"spread and swap values may have moved")
        if not rates:
            raise RuntimeError(
                "the symbol cache has no FX table, so P&L cannot be converted into "
                f"{ACCOUNT_CURRENCY}. Re-run once with a live broker to store it."
            )

    symbols = {s: SymbolCosts.from_symbol_record(records[s]) for s in UNIVERSE}
    fx = FxRates(ACCOUNT_CURRENCY, rates)
    flat = CostModel(symbols, preset, fx)

    lookup = None
    if profile_path and Path(profile_path).exists():
        lookup = MeasuredSpreadLookup.from_store(profile_path, min_samples=min_samples)
    measured = CostModel(symbols, preset, fx, spread_lookup=lookup)

    with OHLCVCache(cache_path) as cache:
        bars_by_symbol: dict[str, list[Candle]] = {}
        for symbol in UNIVERSE:
            rows = cache.read(symbol, timeframe)
            if rows:
                bars_by_symbol[symbol] = rows[-bars:]

    # **Say so when the measured model is inert.** A run labelled "measured" that silently
    # falls back to the flat preset on every bar is not measured at all, and that happened on
    # the whole D1 history without a word (D-057). A label that names the wrong thing is the
    # defect this project keeps finding; this is the check that stops it here.
    if lookup is not None and bars_by_symbol and not quiet:
        worst = min(
            lookup.coverage_over(symbol, [b.timestamp for b in rows])
            for symbol, rows in bars_by_symbol.items()
        )
        if worst < 0.05:
            print(f"  WARNING: the spread profile covers only {worst:.1%} of this period â€” the "
                  f"measured model is effectively INERT here, so these are FLAT (optimistic) "
                  f"costs, not measured ones.")

    return flat, measured, bars_by_symbol
