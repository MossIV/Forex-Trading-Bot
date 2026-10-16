"""The trial ledger: every configuration tried, recorded permanently.

**This is not bookkeeping.** The deflated Sharpe ratio needs to know how many
configurations were tried, and the whole failure mode this project exists to avoid is
the one where that number is quietly forgotten. Research doc 04: **7 independent
configurations** can manufacture an in-sample Sharpe of 1.0 against a true out-of-sample
Sharpe of zero.

So the rule is: **if a configuration was run, it is in the ledger**, including the ones
that looked bad and especially the ones that were abandoned. A ledger that only holds the
survivors is worse than no ledger, because it produces a *confident* wrong answer.

Persisted to JSON so trials accumulate across sessions. You cannot un-try a
configuration, and a ledger that resets each run would let you forget you had.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

__all__ = ["Trial", "TrialLedger", "DEFAULT_LEDGER_PATH"]

DEFAULT_LEDGER_PATH = "reports/trial_ledger.json"


@dataclass(frozen=True)
class Trial:
    """One configuration, and what it scored in-sample."""

    strategy: str
    params: Mapping[str, Any]
    symbols: tuple[str, ...]
    in_sample_sharpe: float
    in_sample_net: float
    in_sample_trades: int
    recorded_at: str = ""

    @property
    def key(self) -> str:
        """Identity of the configuration — params are part of it, not decoration."""
        params = ",".join(f"{k}={self.params[k]}" for k in sorted(self.params))
        return f"{self.strategy}[{params}]/{'+'.join(sorted(self.symbols))}"


class TrialLedger:
    """Append-only record of every configuration tried."""

    def __init__(self, path: str | Path = DEFAULT_LEDGER_PATH) -> None:
        self.path = Path(path)
        self.trials: list[Trial] = []
        if self.path.exists():
            self._load()

    # ------------------------------------------------------------------ #
    # Persistence
    # ------------------------------------------------------------------ #

    def _load(self) -> None:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.trials = [
            Trial(
                strategy=item["strategy"],
                params=item["params"],
                symbols=tuple(item["symbols"]),
                in_sample_sharpe=float(item["in_sample_sharpe"]),
                in_sample_net=float(item["in_sample_net"]),
                in_sample_trades=int(item["in_sample_trades"]),
                recorded_at=item.get("recorded_at", ""),
            )
            for item in raw.get("trials", [])
        ]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "note": (
                "Every configuration tried, including abandoned ones. The deflated "
                "Sharpe ratio depends on this count; a ledger holding only survivors "
                "produces a confident wrong answer."
            ),
            "n_trials": len(self.trials),
            "trials": [asdict(t) for t in self.trials],
        }
        self.path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    # ------------------------------------------------------------------ #
    # Recording
    # ------------------------------------------------------------------ #

    def record(
        self, *, strategy: str, params: Mapping[str, Any], symbols: list[str] | tuple[str, ...],
        in_sample_sharpe: float, in_sample_net: float, in_sample_trades: int,
    ) -> Trial:
        trial = Trial(
            strategy=strategy,
            params=dict(params),
            symbols=tuple(symbols),
            in_sample_sharpe=float(in_sample_sharpe),
            in_sample_net=float(in_sample_net),
            in_sample_trades=int(in_sample_trades),
            recorded_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        self.trials.append(trial)
        return trial

    # ------------------------------------------------------------------ #
    # What the deflation needs
    # ------------------------------------------------------------------ #

    def __len__(self) -> int:
        return len(self.trials)

    @property
    def n_trials(self) -> int:
        return len(self.trials)

    @property
    def sharpes(self) -> list[float]:
        return [t.in_sample_sharpe for t in self.trials if not _isnan(t.in_sample_sharpe)]

    @property
    def variance_of_sharpe(self) -> float:
        """Across-trial Sharpe variance — the spread of the selection distribution."""
        values = self.sharpes
        if len(values) < 2:
            return 0.0
        return statistics.variance(values)

    @property
    def best(self) -> Trial | None:
        usable = [t for t in self.trials if not _isnan(t.in_sample_sharpe)]
        return max(usable, key=lambda t: t.in_sample_sharpe) if usable else None

    def describe(self) -> str:
        if not self.trials:
            return "trial ledger: empty (no configurations tried)"
        values = self.sharpes
        return (
            f"trial ledger: {len(self.trials)} configurations, "
            f"Sharpe mean {statistics.mean(values):.3f}, "
            f"sd {statistics.pstdev(values):.3f}, "
            f"best {max(values):.3f}" if values else "trial ledger: no usable Sharpes"
        )


def _isnan(value: float) -> bool:
    return value != value
