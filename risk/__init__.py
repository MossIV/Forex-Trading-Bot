"""Risk: sizing, limits, the kill-switch, and ruin.

Spec references:
  - R-6.x  sizing from a risk budget; correlated-book heat; a graduated kill-switch
  - D-010  10% soft / 15% hard drawdown halts
  - D-014  conservative leverage; margin <= 25% of equity

This is the only layer permitted to approve an order. Strategies propose; risk disposes.
"""

from risk.killswitch import KillDecision, KillState, KillSwitch, KillSwitchConfig
from risk.manager import (
    DEFAULT_CORRELATIONS,
    Approval,
    OpenPosition,
    RiskLimits,
    RiskManager,
    VetoCode,
)
from risk.ruin import RuinRow, losses_to_ruin, ruin_probability, ruin_table
from risk.sizing import RiskBudget, SizingDecision, size_position

__all__ = [
    "RiskBudget",
    "SizingDecision",
    "size_position",
    "KillState",
    "KillSwitch",
    "KillSwitchConfig",
    "KillDecision",
    "RiskManager",
    "RiskLimits",
    "Approval",
    "OpenPosition",
    "VetoCode",
    "DEFAULT_CORRELATIONS",
    "ruin_probability",
    "ruin_table",
    "losses_to_ruin",
    "RuinRow",
]
