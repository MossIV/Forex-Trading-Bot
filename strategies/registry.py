"""Strategy discovery and construction.

Spec references:
  - R-8.3  strategies are loaded by **module path** with automatic subclass
           discovery — never by parsing a class name out of a dotted path.

That rule exists because of a real bug in the prior project (D-001 lesson 1): the
loader split ``strategies.ma_crossover`` into module ``strategies`` and class
``ma_crossover``, which could never resolve. Discovery removes the possibility.
"""

from __future__ import annotations

import importlib
import inspect
from typing import Any, Iterable, Mapping

from core.contracts import Timeframe
from strategies.base import Strategy, StrategyError

__all__ = ["StrategyRegistry", "load_strategy", "build_strategies"]


class StrategyRegistry:
    """Resolves a module path to a concrete ``Strategy`` subclass."""

    @staticmethod
    def discover(module_path: str) -> list[type[Strategy]]:
        """Every concrete Strategy subclass **defined in** that module."""
        try:
            module = importlib.import_module(module_path)
        except ImportError as exc:
            raise StrategyError(f"cannot import strategy module {module_path!r}: {exc}") from exc

        found: list[type[Strategy]] = []
        for _, candidate in inspect.getmembers(module, inspect.isclass):
            if not issubclass(candidate, Strategy) or candidate is Strategy:
                continue
            # Only classes DEFINED here, so imported base/helper classes are ignored.
            if candidate.__module__ != module.__name__:
                continue
            if inspect.isabstract(candidate):
                continue
            found.append(candidate)
        return found

    @classmethod
    def load(cls, module_path: str) -> type[Strategy]:
        """Resolve ``module_path`` to exactly one strategy class."""
        found = cls.discover(module_path)
        if not found:
            raise StrategyError(
                f"no concrete Strategy subclass found in {module_path!r} — "
                f"check the module path points at the strategy's own file"
            )
        if len(found) == 1:
            return found[0]

        # More than one: prefer the one whose registry name matches the module's
        # leaf, so `strategies.ma_crossover` resolves MaCrossover naturally.
        leaf = module_path.rsplit(".", 1)[-1]
        matches = [c for c in found if c.name == leaf]
        if len(matches) == 1:
            return matches[0]

        names = ", ".join(sorted(c.__name__ for c in found))
        raise StrategyError(
            f"{module_path!r} defines several strategies ({names}) and none is named "
            f"{leaf!r}; move each to its own module"
        )

    @classmethod
    def instantiate(
        cls,
        module_path: str,
        *,
        symbols: Iterable[str],
        timeframe: Timeframe,
        params: Mapping[str, Any] | None = None,
    ) -> Strategy:
        return cls.load(module_path)(symbols=symbols, timeframe=timeframe, params=params)


def load_strategy(module_path: str) -> type[Strategy]:
    """Module-level convenience mirroring the registry API."""
    return StrategyRegistry.load(module_path)


def build_strategies(entries: Iterable[Mapping[str, Any]]) -> list[Strategy]:
    """Instantiate strategies from config entries.

    Each entry: ``{module: str, symbols: [...], timeframe: str, params: {...}}``.
    A bad entry raises rather than being skipped — a silently missing strategy is a
    silently missing edge, which is the worst possible failure mode here.
    """
    built: list[Strategy] = []
    for index, entry in enumerate(entries):
        module_path = entry.get("module")
        symbol_list = entry.get("symbols") or []
        if not module_path:
            raise StrategyError(f"strategy entry {index} has no 'module'")
        if not symbol_list:
            raise StrategyError(f"strategy entry {index} ({module_path}) has no 'symbols'")
        raw_timeframe = entry.get("timeframe", Timeframe.H4)
        try:
            timeframe = raw_timeframe if isinstance(raw_timeframe, Timeframe) else Timeframe(str(raw_timeframe))
        except ValueError as exc:
            raise StrategyError(
                f"strategy entry {index} ({module_path}): unknown timeframe {raw_timeframe!r}"
            ) from exc
        built.append(StrategyRegistry.instantiate(
            str(module_path),
            symbols=symbol_list,
            timeframe=timeframe,
            params=entry.get("params"),
        ))
    return built
