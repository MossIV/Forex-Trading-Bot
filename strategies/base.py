"""The `Strategy` contract.

Spec references:
  - R-8.1  one ABC; event-driven ``on_bar`` plus an optional vectorised path
  - R-8.2  every directional signal carries ``suggested_sl`` and ``suggested_tp``
  - R-7.3  one strategy's exception must not crash the engine or its peers
  - D-001  carried-forward lesson: a strategy that omits SL/TP produces ZERO trades,
           because the risk manager rejects it. That failure is silent — the engine
           looks healthy and simply never trades.

The SL/TP rule is enforced by the ``Signal`` contract itself, so a strategy cannot
forget it: constructing a directional signal without both raises immediately rather
than producing a silent no-trade bot.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Iterable, Mapping

from core.contracts import Candle, Direction, Signal, Timeframe, utcnow

__all__ = ["Strategy", "StrategyError", "StrategyContext"]


class StrategyError(RuntimeError):
    """A strategy is misconfigured or produced something unusable."""


class StrategyContext:
    """Read-only view of the world a strategy is allowed to see.

    Deliberately minimal: a strategy must not be able to place orders, read the
    account, or touch the broker (R-7.1). It sees candles and its own params.
    """

    def __init__(self, symbol: str, timeframe: Timeframe, params: Mapping[str, Any] | None = None) -> None:
        self.symbol = symbol
        self.timeframe = timeframe
        self.params = dict(params or {})


class Strategy(ABC):
    """Base class for every strategy.

    Subclasses implement :meth:`on_bar` and declare :meth:`get_required_history_length`.
    The engine guarantees ``len(history) >= get_required_history_length()`` before
    calling ``on_bar``, so implementations may index back without bounds checks —
    but the warm-up must still be handled explicitly when an indicator returns
    ``None``.
    """

    #: Registry identity. Must be unique.
    name: str = "unnamed"

    #: Symbols this instance trades. Set at construction.
    symbols: list[str]

    #: Bar size this instance works on.
    timeframe: Timeframe

    #: Strategy-specific configuration.
    params: dict[str, Any]

    def __init__(
        self,
        *,
        symbols: Iterable[str] | None = None,
        timeframe: Timeframe = Timeframe.H4,
        params: Mapping[str, Any] | None = None,
    ) -> None:
        self.symbols = [s.upper() for s in (symbols or [])]
        self.timeframe = timeframe
        self.params = dict(params or {})
        if not self.symbols:
            raise StrategyError(f"{type(self).__name__} requires at least one symbol")
        for key, value in self.params.items():
            if not hasattr(self, key):
                raise StrategyError(
                    f"{type(self).__name__}: unknown parameter {key!r}; "
                    f"declared params are {sorted(self.declared_params())}"
                )
            setattr(self, key, value)

    # ------------------------------------------------------------------ #
    # Contract
    # ------------------------------------------------------------------ #

    @classmethod
    def declared_params(cls) -> set[str]:
        """Parameter names the class defines as defaults on the class body."""
        return {
            name for name in vars(cls)
            if not name.startswith("_") and not callable(getattr(cls, name, None))
            and name not in {"name", "symbols", "timeframe", "params"}
        }

    @abstractmethod
    def on_bar(self, candle: Candle, history: list[Candle]) -> list[Signal]:
        """Return signals for the just-closed bar. ``history`` includes ``candle``."""

    def get_required_history_length(self) -> int:
        """Bars needed before ``on_bar`` is called. Override with the real warm-up."""
        return 2

    # ------------------------------------------------------------------ #
    # Optional hooks
    # ------------------------------------------------------------------ #

    def on_init(self, context: StrategyContext) -> None:
        """Called once before the first bar."""

    def on_position_closed(self, position: Any, result: Any) -> None:
        """Feedback hook. Default does nothing."""

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    def signal(
        self,
        *,
        symbol: str,
        direction: Direction,
        strength: float = 1.0,
        timestamp: Any = None,
        suggested_sl: float | None = None,
        suggested_tp: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Signal:
        """Build a Signal bound to this strategy's identity.

        Routed through here so ``strategy_id``, ``timeframe`` and timestamps are
        consistent, and so the R-8.2 check happens in one place.
        """
        from datetime import datetime

        moment = timestamp if isinstance(timestamp, datetime) else utcnow()
        return Signal(
            symbol=symbol,
            direction=direction,
            strength=max(0.0, min(1.0, strength)),
            timeframe=self.timeframe,
            strategy_id=self.name,
            timestamp=moment,
            suggested_sl=suggested_sl,
            suggested_tp=suggested_tp,
            metadata=dict(metadata or {}),
        )

    def __repr__(self) -> str:
        return (f"{type(self).__name__}(name={self.name!r}, symbols={self.symbols}, "
                f"timeframe={self.timeframe.value})")
