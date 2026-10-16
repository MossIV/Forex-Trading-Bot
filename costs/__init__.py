"""Cost model: what a trade actually costs, before any edge is claimed.

Spec references:
  - R-4.1  spread, commission per side twice, swap as cash including triple-swap Wednesday
  - R-4.2  swap must be modelled, not ignored — it was ~8x a trade's spread+commission
           on a cited carry-negative EURUSD hold

Nothing here defaults a spread or an account type. Both are modelling assumptions that
change the answer to "is this strategy viable", and an undocumented one becomes an
unearned edge.
"""

from costs.model import PRESETS, AccountPreset, CostModel, FxRates, UnknownCurrency
from costs.spread_profile import (
    DEFAULT_PROFILE_PATH,
    HourProfile,
    SpreadProfile,
    SpreadSample,
)
from costs.symbol_costs import (
    CommissionType,
    DayOfWeek,
    SwapCalculationType,
    SymbolCosts,
)

__all__ = [
    "SymbolCosts",
    "CommissionType",
    "SwapCalculationType",
    "DayOfWeek",
    "CostModel",
    "AccountPreset",
    "FxRates",
    "UnknownCurrency",
    "PRESETS",
    "SpreadProfile",
    "SpreadSample",
    "HourProfile",
    "DEFAULT_PROFILE_PATH",
]
