"""Technical indicators — pure functions over lists of floats.

Design rules, both learned the hard way in the prior project (D-001 lessons):

1. **Precompute over the whole series, never inside a per-bar loop.** Recomputing an
   indicator for a growing slice each bar is O(n^2) and turned multi-year backtests
   into multi-hour ones.
2. **Warm-up positions return ``None``, not a number.** An indicator that reports a
   value before it has enough history is silently wrong, and every strategy built on
   it inherits the error. ``None`` makes the warm-up visible so a strategy can gate
   on it.

All functions take plain lists so they are testable without pandas and usable from
both the event-driven and vectorised paths.
"""

from __future__ import annotations

import math

__all__ = [
    "sma",
    "ema",
    "true_range",
    "atr",
    "bollinger_bands",
    "rsi",
    "standard_deviation",
]


def _require(values: list[float], period: int, name: str) -> None:
    if period < 1:
        raise ValueError(f"{name}: period must be >= 1, got {period}")
    if len(values) < period:
        raise ValueError(f"{name}: need at least {period} values, got {len(values)}")


def sma(values: list[float], period: int) -> list[float | None]:
    """Simple moving average. First ``period - 1`` entries are ``None``."""
    _require(values, period, "sma")
    out: list[float | None] = [None] * (period - 1)
    window = sum(values[:period])
    out.append(window / period)
    for index in range(period, len(values)):
        window += values[index] - values[index - period]
        out.append(window / period)
    return out


def ema(values: list[float], period: int) -> list[float | None]:
    """Exponential moving average, seeded with the SMA of the first ``period`` values."""
    _require(values, period, "ema")
    out: list[float | None] = [None] * (period - 1)
    seed = sum(values[:period]) / period
    out.append(seed)
    multiplier = 2.0 / (period + 1)
    previous = seed
    for index in range(period, len(values)):
        previous = (values[index] - previous) * multiplier + previous
        out.append(previous)
    return out


def true_range(highs: list[float], lows: list[float], closes: list[float]) -> list[float | None]:
    """True range. The first bar has no previous close, so it is ``None``.

    Omitting the extra bar for the previous close is the classic off-by-one that
    raises ``IndexError`` on the first bar of a backtest.
    """
    if not (len(highs) == len(lows) == len(closes)):
        raise ValueError("true_range: highs, lows and closes must be the same length")
    out: list[float | None] = [None]
    for index in range(1, len(highs)):
        previous_close = closes[index - 1]
        out.append(max(
            highs[index] - lows[index],
            abs(highs[index] - previous_close),
            abs(lows[index] - previous_close),
        ))
    return out


def atr(highs: list[float], lows: list[float], closes: list[float], period: int) -> list[float | None]:
    """Wilder's Average True Range.

    Needs ``period + 1`` bars: the first true range requires a previous close.
    """
    if period < 1:
        raise ValueError(f"atr: period must be >= 1, got {period}")
    ranges = true_range(highs, lows, closes)
    if len(ranges) < period + 1:
        raise ValueError(f"atr: need at least {period + 1} bars, got {len(ranges)}")

    out: list[float | None] = [None] * period
    seed = sum(ranges[1: period + 1]) / period        # type: ignore[misc]
    out.append(seed)
    previous = seed
    for index in range(period + 1, len(ranges)):
        previous = (previous * (period - 1) + ranges[index]) / period   # type: ignore[operator]
        out.append(previous)
    return out


def standard_deviation(values: list[float], period: int) -> list[float | None]:
    """Rolling population standard deviation (the usual Bollinger convention)."""
    _require(values, period, "standard_deviation")
    out: list[float | None] = [None] * (period - 1)
    for index in range(period - 1, len(values)):
        window = values[index - period + 1: index + 1]
        mean = sum(window) / period
        variance = sum((value - mean) ** 2 for value in window) / period
        out.append(math.sqrt(variance))
    return out


def bollinger_bands(
    values: list[float], period: int = 20, num_std: float = 2.0
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """Return ``(upper, middle, lower)``."""
    middle = sma(values, period)
    deviation = standard_deviation(values, period)
    upper: list[float | None] = []
    lower: list[float | None] = []
    for mid, dev in zip(middle, deviation):
        if mid is None or dev is None:
            upper.append(None)
            lower.append(None)
        else:
            upper.append(mid + num_std * dev)
            lower.append(mid - num_std * dev)
    return upper, middle, lower


def rsi(values: list[float], period: int = 14) -> list[float | None]:
    """Wilder's RSI. Needs ``period + 1`` values."""
    if period < 1:
        raise ValueError(f"rsi: period must be >= 1, got {period}")
    if len(values) < period + 1:
        raise ValueError(f"rsi: need at least {period + 1} values, got {len(values)}")

    gains: list[float] = []
    losses: list[float] = []
    for index in range(1, len(values)):
        change = values[index] - values[index - 1]
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))

    out: list[float | None] = [None] * period
    average_gain = sum(gains[:period]) / period
    average_loss = sum(losses[:period]) / period
    out.append(100.0 if average_loss == 0 else 100.0 - 100.0 / (1 + average_gain / average_loss))

    for index in range(period, len(gains)):
        average_gain = (average_gain * (period - 1) + gains[index]) / period
        average_loss = (average_loss * (period - 1) + losses[index]) / period
        out.append(100.0 if average_loss == 0 else 100.0 - 100.0 / (1 + average_gain / average_loss))
    return out
