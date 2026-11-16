"""Move spread samples between stores as a portable file.

**Why a file and not a link.** Two machines holding a live store each is the coupling that
must be avoided — it means a recurring merge and permanent coordination. A one-time export
followed by a one-time import is a *data transfer*: the machines never talk to each other,
and nothing has to exist on both sides afterwards.

Format is JSON Lines, one sample per line, so the file is greppable, diffable, and
inspectable before it is trusted:

    {"symbol": "EURUSD", "ts": 1792131295, "hour": 7, "weekday": 4, "pips": 1.1}

Imports are **idempotent** — the store keys on ``(symbol, ts)`` — so re-importing is safe and
the export can deliberately include rows the target already has. That self-heals a lost or
partial store rather than only filling gaps, and it removes any need to reason about which
rows are new.

    python scripts/spread_transfer.py export --source reports/spread_profile.sqlite --out x.jsonl
    python scripts/spread_transfer.py import --source x.jsonl --target reports/spread_profile.sqlite
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from costs.spread_profile import SpreadProfile, SpreadSample  # noqa: E402

__all__ = ["export_samples", "import_samples", "write_jsonl", "read_jsonl"]

FIELDS = ("symbol", "ts", "hour", "weekday", "pips")

#: Bucketing columns added by the New York migration (D-052). **Optional on read**: an export
#: written before the migration does not have them, and `SpreadProfile.record` re-derives them
#: from `ts` — which is a pure function, so a re-derivation is exact rather than a guess.
OPTIONAL_FIELDS = ("ny_hour", "ny_weekday")


@dataclass(frozen=True)
class Sample:
    symbol: str
    ts: int
    hour: int            # UTC, legacy
    weekday: int         # UTC, legacy
    pips: float
    ny_hour: int = -1
    ny_weekday: int = -1

    def to_dict(self) -> dict:
        return {"symbol": self.symbol, "ts": self.ts, "hour": self.hour,
                "weekday": self.weekday, "pips": self.pips,
                "ny_hour": self.ny_hour, "ny_weekday": self.ny_weekday}

    @classmethod
    def from_dict(cls, raw: dict) -> "Sample":
        missing = [f for f in FIELDS if f not in raw]
        if missing:
            raise ValueError(f"sample is missing {missing}")
        return cls(symbol=str(raw["symbol"]).upper(), ts=int(raw["ts"]),
                   hour=int(raw["hour"]), weekday=int(raw["weekday"]),
                   pips=float(raw["pips"]),
                   ny_hour=int(raw.get("ny_hour", -1)),
                   ny_weekday=int(raw.get("ny_weekday", -1)))


def export_samples(source: Path) -> list[Sample]:
    """Every sample in a store, oldest first."""
    with SpreadProfile(source) as store:
        rows = store._conn.execute(
            "SELECT symbol, ts, hour, weekday, pips, ny_hour, ny_weekday "
            "FROM spread_samples ORDER BY ts, symbol"
        ).fetchall()
    return [Sample(*row) for row in rows]


def write_jsonl(samples: list[Sample], out: Path) -> int:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as handle:
        for sample in samples:
            handle.write(json.dumps(sample.to_dict(), sort_keys=True) + "\n")
    return len(samples)


def read_jsonl(path: Path) -> list[Sample]:
    out: list[Sample] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            out.append(Sample.from_dict(json.loads(line)))
        except (ValueError, json.JSONDecodeError) as exc:
            # Name the line: a bad row in a 1,300-line file is otherwise a needle.
            raise ValueError(f"{path}:{number}: {exc}") from exc
    return out


def import_samples(samples: list[Sample], target: Path) -> tuple[int, int]:
    """Record samples into a store. Returns ``(before, after)`` row counts.

    Idempotent on ``(symbol, ts)``, so importing the same file twice changes nothing the
    second time — which is what makes it safe to re-run without thinking about it.
    """
    with SpreadProfile(target) as store:
        before = store.total_samples()
        store.record([
            SpreadSample(symbol=s.symbol, ts=s.ts, hour=s.hour, weekday=s.weekday, pips=s.pips,
                         ny_hour=s.ny_hour, ny_weekday=s.ny_weekday)
            for s in samples
        ])
        after = store.total_samples()
    return before, after


def main() -> int:
    parser = argparse.ArgumentParser(description="Export or import spread samples.")
    sub = parser.add_subparsers(dest="command", required=True)

    exp = sub.add_parser("export", help="store -> jsonl")
    exp.add_argument("--source", required=True)
    exp.add_argument("--out", required=True)

    imp = sub.add_parser("import", help="jsonl -> store")
    imp.add_argument("--source", required=True)
    imp.add_argument("--target", required=True)

    args = parser.parse_args()

    if args.command == "export":
        samples = export_samples(Path(args.source))
        if not samples:
            print(f"nothing to export: {args.source} is empty")
            return 1
        written = write_jsonl(samples, Path(args.out))
        hours = sorted({s.ny_hour for s in samples if s.ny_hour >= 0})
        print(f"exported {written} samples from {args.source}")
        print(f"  -> {args.out}")
        print(f"  hours (New York, the bucket key): {hours}")
        return 0

    samples = read_jsonl(Path(args.source))
    before, after = import_samples(samples, Path(args.target))
    added = after - before
    print(f"read {len(samples)} samples from {args.source}")
    print(f"  target {args.target}: {before} -> {after} rows (+{added} new, "
          f"{len(samples) - added} already present)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
