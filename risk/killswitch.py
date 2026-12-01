"""The graduated kill-switch.

Spec references:
  - D-010  10% soft / 15% hard drawdown halts
  - D-014  conservative leverage
  - R-6.x  a kill-switch that is gradual, not binary

**Why graduated and why hysteretic.**

A binary switch at a single threshold does one of two bad things: it fires too late to
protect anything, or it fires so often it is ignored. So there are tiers, and each tier
*reduces* exposure before the next one stops it.

**Hysteresis is the load-bearing part.** Without it, an account sitting exactly at the soft
threshold oscillates in and out of the halted state on every trade — sometimes trading,
sometimes not, depending on rounding. Recovery therefore requires the drawdown to fall
*meaningfully* below the level that triggered the halt, and a cooldown to elapse. A
kill-switch that can un-halt itself immediately is not a kill-switch.

Recovery also requires that the drawdown actually *fell*, which cannot happen by waiting —
it requires the book to be flat or winning. So the re-arm condition is deliberately
demanding.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

__all__ = ["KillState", "KillSwitchConfig", "KillSwitch", "KillDecision"]


class KillState(str, Enum):
    NORMAL = "normal"
    CAUTION = "caution"        # reduce size
    REDUCED = "reduced"        # no new entries, manage what is open
    HALTED = "halted"          # flatten everything, stop


@dataclass(frozen=True)
class KillSwitchConfig:
    """Thresholds, all as positive drawdown fractions from the equity peak."""

    caution_drawdown: float = 0.05
    reduced_drawdown: float = 0.10      # D-010 soft
    halted_drawdown: float = 0.15       # D-010 hard
    #: Size multiplier applied in each tier.
    caution_size_factor: float = 0.75
    reduced_size_factor: float = 0.50
    halted_size_factor: float = 0.0
    #: How far the drawdown must recover BELOW the triggering tier before re-arming.
    recovery_margin: float = 0.02
    #: Minimum trades after a halt before trading may resume.
    cooldown_trades: int = 20

    def __post_init__(self) -> None:
        levels = (self.caution_drawdown, self.reduced_drawdown, self.halted_drawdown)
        if list(levels) != sorted(levels):
            raise ValueError(f"kill-switch thresholds must increase: {levels}")
        if self.caution_drawdown <= 0:
            raise ValueError("caution_drawdown must be positive")


@dataclass(frozen=True)
class KillDecision:
    state: KillState
    size_factor: float
    allow_new_entries: bool
    flatten: bool
    reason: str

    def describe(self) -> str:
        return (f"[{self.state.value:<8}] size x{self.size_factor:.2f} "
                f"entries={'yes' if self.allow_new_entries else 'no '} "
                f"flatten={'yes' if self.flatten else 'no '} — {self.reason}")


class KillSwitch:
    """Tracks peak equity and decides the current tier."""

    def __init__(self, config: KillSwitchConfig | None = None, *, initial_equity: float = 0.0) -> None:
        self.config = config or KillSwitchConfig()
        self.peak_equity = initial_equity
        self.trades_since_halt = 0
        self.halted_at_drawdown: float | None = None

    # ------------------------------------------------------------------ #
    # Observation
    # ------------------------------------------------------------------ #

    def drawdown(self, equity: float) -> float:
        """Current drawdown from the running peak, as a positive fraction."""
        self.peak_equity = max(self.peak_equity, equity)
        if self.peak_equity <= 0:
            return 0.0
        return (self.peak_equity - equity) / self.peak_equity

    def evaluate(self, equity: float, *, advance_cooldown: bool = True) -> KillDecision:
        """The current tier. Call before every entry and after every close.

        Pass ``advance_cooldown=False`` for read-only checks (such as heartbeats or
        status queries) so they never burn through a halt cooldown.
        """
        dd = self.drawdown(equity)
        cfg = self.config

        # --- re-arm logic, checked first so recovery is possible at all --- #
        if self.halted_at_drawdown is not None:
            if advance_cooldown:
                self.trades_since_halt += 1
            recovered = dd < (self.halted_at_drawdown - cfg.recovery_margin)
            cooled = self.trades_since_halt >= cfg.cooldown_trades
            if recovered and cooled:
                self.halted_at_drawdown = None
                # Fall through to the normal tier logic rather than assuming NORMAL.
            else:
                still = (f"drawdown {dd:.2%} has not recovered below "
                         f"{self.halted_at_drawdown - cfg.recovery_margin:.2%}")
                waiting = (f", and only {self.trades_since_halt}/{cfg.cooldown_trades} "
                           f"trades have passed") if not cooled else ""
                return KillDecision(KillState.HALTED, 0.0, False, True, still + waiting)

        if dd >= cfg.halted_drawdown:
            self.halted_at_drawdown = dd
            self.trades_since_halt = 0
            return KillDecision(
                KillState.HALTED, cfg.halted_size_factor, False, True,
                f"drawdown {dd:.2%} at or beyond the {cfg.halted_drawdown:.0%} hard limit",
            )
        if dd >= cfg.reduced_drawdown:
            return KillDecision(
                KillState.REDUCED, cfg.reduced_size_factor, False, False,
                f"drawdown {dd:.2%} at or beyond the {cfg.reduced_drawdown:.0%} soft limit "
                f"— managing what is open, opening nothing new",
            )
        if dd >= cfg.caution_drawdown:
            return KillDecision(
                KillState.CAUTION, cfg.caution_size_factor, True, False,
                f"drawdown {dd:.2%} at or beyond the {cfg.caution_drawdown:.0%} caution level",
            )
        return KillDecision(KillState.NORMAL, 1.0, True, False,
                            f"drawdown {dd:.2%}")
