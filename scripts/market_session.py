"""Load the live market facts every analysis script needs, in one place.

Symbol records, an FX table, and cached bars. Extracted because `rollover_impact.py` and
`policy_robustness.py` both need it, and two copies of "how do we build the cost model" is
exactly how two analyses end up silently measuring different things.

The symbol records and the FX table come from the broker's own symbol list — the spreads,
commissions, and swap values are the account's, not assumptions. The bars come from the
cache, which was filled from the broker (D-037), so the grid matches.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.contracts import Candle, Timeframe  # noqa: E402
from costs.measured_spread import MeasuredSpreadLookup  # noqa: E402
from costs.model import CostModel, FxRates  # noqa: E402
from costs.symbol_costs import SymbolCosts  # noqa: E402
from data.cache import DEFAULT_CACHE_PATH, OHLCVCache  # noqa: E402

#: The D-016 universe.
UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "EURJPY"]

#: The pivot currency every rate is expressed against.
ACCOUNT_CURRENCY = "NZD"

#: Where the NAS spread profile lives by default. Absent → flat model, which is the
#: pre-D-048 behaviour and remains the default everywhere.
DEFAULT_PROFILE_PATH = os.environ.get(
    "SPREAD_PROFILE_PATH",
    r"Y:\Ben\hermes\data\home\Forex-Trading-Bot\reports\spread_profile.sqlite",
)


def load_env() -> bool:
    from scripts.fix_probe import load_env as _load
    return _load()


def load_market(
    *, preset: str, cache_path: str | Path = DEFAULT_CACHE_PATH,
    profile_path: str | Path | None = DEFAULT_PROFILE_PATH, bars: int = 8000,
    min_samples: int = 5,
) -> tuple[CostModel, CostModel, dict[str, list[Candle]]]:
    """Return ``(flat_model, measured_model, bars_by_symbol)``.

    ``measured_model`` has the time-aware spread attached; ``flat_model`` does not. Returning
    both is deliberate — every comparison should show what changed and by how much, and
    having the two side by side is what made D-048's 53% discrepancy visible.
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

    symbol_costs: dict[str, SymbolCosts] = {}
    latest: dict[str, float] = {}
    try:
        for symbol in UNIVERSE + ["NZDUSD"]:
            symbol_costs[symbol] = SymbolCosts.from_symbol_record(adapter._symbol_record(symbol))
            recent = adapter.get_ohlcv(symbol, Timeframe.H4, count=3)
            if recent:
                latest[symbol] = recent[-1].close
    finally:
        adapter.disconnect()

    # Every rate expressed as units of ACCOUNT_CURRENCY per unit of the currency, which is
    # the direction FxRates.convert expects.
    nzd_per_usd = 1.0 / latest["NZDUSD"]
    rates: dict[str, float] = {"NZD": 1.0, "USD": nzd_per_usd}
    for code, pair in (("JPY", "USDJPY"), ("CAD", "USDCAD")):
        if pair in latest:
            rates[code] = nzd_per_usd / latest[pair]
    for code, pair in (("EUR", "EURUSD"), ("GBP", "GBPUSD"), ("AUD", "AUDUSD")):
        if pair in latest:
            rates[code] = latest[pair] * nzd_per_usd

    symbols = {s: symbol_costs[s] for s in UNIVERSE}
    flat = CostModel(symbols, preset, FxRates(ACCOUNT_CURRENCY, rates))

    lookup = None
    if profile_path and Path(profile_path).exists():
        lookup = MeasuredSpreadLookup.from_store(profile_path, min_samples=min_samples)
    measured = CostModel(symbols, preset, FxRates(ACCOUNT_CURRENCY, rates),
                         spread_lookup=lookup)

    with OHLCVCache(cache_path) as cache:
        bars_by_symbol: dict[str, list[Candle]] = {}
        for symbol in UNIVERSE:
            rows = cache.read(symbol, Timeframe.H4)
            if rows:
                bars_by_symbol[symbol] = rows[-bars:]

    return flat, measured, bars_by_symbol
