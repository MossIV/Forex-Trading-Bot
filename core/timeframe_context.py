"""Aligning a higher timeframe to an execution timeframe, without reading the future.

**The one rule.** A bar is usable at time ``t`` only if it had already **closed** by ``t``.
``Candle.timestamp`` is the bar's *opening* time, so a D1 bar stamped 21:00 Monday covers
Monday 21:00 -> Tuesday 21:00 and is **not** available on Tuesday morning. Getting this wrong
is how multi-timeframe backtests manufacture edge: the filter "knows" today's daily close
while trading intraday, the equity curve looks excellent, and nothing about it is real.

Everything here is written against **close** times rather than stamps, for that reason.

**How conservative this is, stated plainly.** With D1 bars on the broker's 21:00 grid and H4
execution, the newest usable daily bar is up to 21 hours old. That lag is real and it is the
price of not cheating. A filter built this way will look worse than one that reads the
in-progress daily bar — and the second one is a fiction, so the comparison is not close.

The alternative some practitioners use — feeding the *partial* higher-timeframe bar as it
forms — is also defensible, but only if the partial bar contains strictly information already
available at ``t``. That is a harder property to guarantee and is deliberately not attempted
here; closed bars only.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

from core.contracts import Candle, Timeframe

__all__ = ["HigherTimeframeSeries", "closes_at"]


def closes_at(bar: Candle, timeframe: Timeframe) -> datetime:
    """The moment ``bar`` finished. ``Candle.timestamp`` is the OPEN time, so this adds
    the bar's length — the distinction the whole module exists to make."""
    return bar.timestamp + timedelta(seconds=timeframe.seconds)


@dataclass
class HigherTimeframeSeries:
    """A higher timeframe indexed by when each bar **closed**.

    Built once per symbol and reused across every execution bar, because the lookup is a
    binary search and rebuilding would be pointless work.
    """

    timeframe: Timeframe
    bars: Sequence[Candle] = field(default_factory=tuple)
    _closes: list[datetime] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        ordered = sorted(self.bars, key=lambda bar: bar.timestamp)
        self.bars = tuple(ordered)
        self._closes = [closes_at(bar, self.timeframe) for bar in ordered]

        # Duplicate stamps, not out-of-order closes. Sorting already guarantees the closes are
        # monotonic, so an ordering check *after* the sort could never fire — a safeguard that
        # cannot fail is worse than none, because it implies protection that is not there.
        # Two bars opening at the same instant is a genuine data fault, and it would make
        # `as_of` silently pick one of them at random.
        stamps = [bar.timestamp for bar in ordered]
        if len(set(stamps)) != len(stamps):
            duplicate = next(s for s in stamps if stamps.count(s) > 1)
            raise ValueError(
                f"higher-timeframe series has duplicate bar stamps ({duplicate}); "
                f"`as_of` would be ambiguous"
            )

    @classmethod
    def build(cls, bars: Iterable[Candle], timeframe: Timeframe) -> "HigherTimeframeSeries":
        return cls(timeframe=timeframe, bars=tuple(bars))

    # ------------------------------------------------------------------ #
    def count_closed_by(self, when: datetime) -> int:
        """How many bars had closed at or before ``when``."""
        moment = when.astimezone(timezone.utc)
        return bisect_right(self._closes, moment)

    def as_of(self, when: datetime) -> Candle | None:
        """The most recent bar that had closed by ``when``, or ``None`` if none had.

        ``None`` is a real answer, not an error: it is the correct state at the very start of
        a backtest, before any higher-timeframe bar has completed. A filter must treat it as
        "no opinion" rather than defaulting to a trend.
        """
        index = self.count_closed_by(when) - 1
        return self.bars[index] if index >= 0 else None

    def closes_up_to(self, when: datetime) -> list[Candle]:
        """Every bar that had closed by ``when`` — the history an indicator needs.

        The last element is what :meth:`as_of` returns, so an indicator computed over this
        list is computed entirely from information available at ``when``.
        """
        return list(self.bars[: self.count_closed_by(when)])

    def __len__(self) -> int:
        return len(self.bars)

    def describe(self) -> str:
        if not self.bars:
            return f"HigherTimeframeSeries({self.timeframe.value}: empty)"
        return (
            f"HigherTimeframeSeries({self.timeframe.value}: {len(self.bars)} bars, "
            f"{self.bars[0].timestamp:%Y-%m-%d} -> {self.bars[-1].timestamp:%Y-%m-%d}, "
            f"closes {self._closes[0]:%Y-%m-%d %H:%M} -> {self._closes[-1]:%Y-%m-%d %H:%M})"
        )
