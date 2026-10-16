"""Signal logging — Phase 2's observable output.

Phase 2 is deliberately **signal generation only, no execution** (spec §6). The
strategies run over real history and record what they *would* do; nothing is sent
to a broker, and no risk decision is made yet.

Writes JSON lines so the output is greppable, appendable, and machine-checkable —
which is what lets the Phase 2 gate be verified by counting rather than by reading.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from core.contracts import Signal

__all__ = ["SignalLog", "SignalRunSummary"]


@dataclass
class SignalRunSummary:
    """What a run produced, in a shape that can be asserted on."""

    bars_processed: int = 0
    signals_emitted: int = 0
    by_strategy: dict[str, int] = field(default_factory=dict)
    by_direction: dict[str, int] = field(default_factory=dict)

    #: Signals missing SL or TP. Must always be empty — the Phase 2 gate.
    missing_stops: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.missing_stops

    def describe(self) -> str:
        parts = [f"{self.bars_processed} bars", f"{self.signals_emitted} signals"]
        if self.by_strategy:
            parts.append("by strategy: " + ", ".join(
                f"{k}={v}" for k, v in sorted(self.by_strategy.items())))
        if self.by_direction:
            parts.append("by direction: " + ", ".join(
                f"{k}={v}" for k, v in sorted(self.by_direction.items())))
        return "; ".join(parts)


class SignalLog:
    """Append-only JSON-lines record of emitted signals."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if self.path.parent != Path(""):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("w", encoding="utf-8")
        self.summary = SignalRunSummary()

    def __enter__(self) -> "SignalLog":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def record(self, signal: Signal, *, bar_index: int | None = None) -> None:
        self.summary.signals_emitted += 1
        self.summary.by_strategy[signal.strategy_id] = (
            self.summary.by_strategy.get(signal.strategy_id, 0) + 1
        )
        direction = signal.direction.value
        self.summary.by_direction[direction] = self.summary.by_direction.get(direction, 0) + 1

        # The Phase 2 gate, checked as signals are written rather than afterwards.
        if signal.direction.value != "flat" and (
            signal.suggested_sl is None or signal.suggested_tp is None
        ):
            self.summary.missing_stops.append(
                f"{signal.strategy_id} {signal.symbol} {signal.timestamp.isoformat()}"
            )

        self._handle.write(json.dumps(self.to_dict(signal, bar_index=bar_index), sort_keys=True) + "\n")

    @staticmethod
    def to_dict(signal: Signal, *, bar_index: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "strategy_id": signal.strategy_id,
            "symbol": signal.symbol,
            "timeframe": signal.timeframe.value,
            "direction": signal.direction.value,
            "strength": round(signal.strength, 6),
            "timestamp": signal.timestamp.isoformat(),
            "suggested_sl": signal.suggested_sl,
            "suggested_tp": signal.suggested_tp,
            "metadata": dict(signal.metadata),
        }
        if bar_index is not None:
            payload["bar_index"] = bar_index
        return payload

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.flush()
            self._handle.close()

    def read_back(self) -> list[dict[str, Any]]:
        """Re-read what was written, so a run can verify its own output.

        Must work after ``close()`` — the run script closes the log and *then*
        checks its own output, and flushing a closed handle raises.
        """
        if not self._handle.closed:
            self._handle.flush()
        if not self.path.exists():
            return []
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


def summarise(signals: Iterable[Signal]) -> SignalRunSummary:
    """Summary for an in-memory batch, without writing anything."""
    summary = SignalRunSummary()
    for signal in signals:
        summary.signals_emitted += 1
        summary.by_strategy[signal.strategy_id] = summary.by_strategy.get(signal.strategy_id, 0) + 1
        direction = signal.direction.value
        summary.by_direction[direction] = summary.by_direction.get(direction, 0) + 1
        if direction != "flat" and (signal.suggested_sl is None or signal.suggested_tp is None):
            summary.missing_stops.append(f"{signal.strategy_id} {signal.symbol}")
    return summary
