"""Sample the spread profile quietly, for a scheduled no-agent job.

Companion to the rollover job. That one runs once a day and covers hours 20-21; on its own
it would leave 22 of 24 buckets empty and take weeks to fill. This samples every couple of
hours instead, so the profile builds in days rather than months.

Runs WITHOUT an agent — it is a script-only cron tick, so it costs no tokens. Output is a
single line, and the caller is expected to keep it local rather than deliver it, because a
message every two hours saying "nothing interesting" is noise, and noise is how a real
alert gets ignored.

Deliberately short (8 minutes) and deliberately dumb: it samples, writes to the store, and
prints one line. All the analysis happens later, from the accumulated store.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

#: Default sampling window. 8 minutes is long enough to build a bucket and short enough
#: that a two-hourly tick is not constantly holding a connection open.
DEFAULT_SECONDS = 480.0


def parse_seconds(argv: list[str] | None = None) -> float:
    """Read ``--seconds`` from argv.

    A first version ignored its own argv entirely and always used the constant, so a caller
    passing ``--seconds 120`` would have silently got 480. A knob that does nothing is
    worse than no knob, because it reads as working.
    """
    parser = argparse.ArgumentParser(description="One quiet spread sampling tick.")
    parser.add_argument("--seconds", type=float, default=DEFAULT_SECONDS)
    args, _unknown = parser.parse_known_args(argv)
    return float(args.seconds)


def main(argv: list[str] | None = None) -> int:
    seconds = parse_seconds(argv)
    # Read the store BEFORE sampling, so the run can report what IT collected. The
    # scheduled job summary otherwise says "ok" for a run that gathered nothing at all —
    # which is what a closed market looks like, and it would read as a healthy campaign
    # straight through a weekend.
    from costs.spread_profile import DEFAULT_PROFILE_PATH, SpreadProfile

    before = 0
    try:
        with SpreadProfile(DEFAULT_PROFILE_PATH) as store:
            before = store.total_samples()
    except Exception:  # noqa: BLE001
        pass

    # Drive the existing sampler rather than duplicating its event handling. Reusing it
    # means the encoding traps it already handles (the fixed x100000 spot scale, and
    # relative events) stay handled in exactly one place.
    from scripts.profile_spread import main as sampler_main

    argv_saved = sys.argv
    sys.argv = ["profile_spread.py", "--seconds", str(seconds)]
    try:
        sampler_main()
    except SystemExit as exc:
        if exc.code not in (0, None):
            print(f"spread tick failed with exit {exc.code}")
            return int(exc.code or 1)
    finally:
        sys.argv = argv_saved

    # One line. The store is the deliverable; this is just proof the tick ran.
    try:
        with SpreadProfile(DEFAULT_PROFILE_PATH) as store:
            _first, last, hours = store.coverage()
            total = store.total_samples()
            gathered = total - before
            verdict = "collected" if gathered else "COLLECTED NOTHING (market closed?)"
            # ``coverage()`` returns ``last=None`` for an empty store, and an empty store is
            # exactly the state a host is in on its first tick (and on a weekend). Formatting
            # None raises TypeError, and the blanket ``except`` below converts the one line
            # this job exists to print into a misleading "store summary failed" — so the
            # closed-market verdict, the thing a reader is told to wait for, never appears.
            through = f"{last:%Y-%m-%d %H:%M} UTC" if last is not None else "no samples yet"
            print(f"spread tick: {verdict} — {gathered} samples this run, "
                  f"{total} total, {len(hours)}/24 hours covered, "
                  f"through {through}")
    except Exception as exc:  # noqa: BLE001
        print(f"spread tick: sampled, but the store summary failed: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())