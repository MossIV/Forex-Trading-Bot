"""Platform-neutral entry point for the spread sampling tick.

**Why this exists.** The scheduled sampler was invoked by a launcher that hardcoded
``D:/github/Forex-Trading-Bot`` and ``.venv/Scripts/python.exe``. Both are Windows-only, so
the job could not run anywhere else — which blocks moving it to the NAS gateway.

This resolves everything from its own location instead:

* **The repo** is wherever this file lives (``__file__``), never a fixed drive letter.
* **The interpreter** is discovered per platform — ``.venv/Scripts/python.exe`` on Windows,
  ``.venv/bin/python`` on POSIX.

If no virtualenv is found it falls back to the *current* interpreter rather than failing,
because "the venv is somewhere else" is not a reason to collect no data — but it says so
loudly, since a missing venv on a new host usually means the dependencies are missing too.

Cron invokes this through a tiny shim in the Hermes profile's ``scripts/`` directory. That
shim is necessarily host-specific (the profile dir is per-host by design); everything that
can be portable lives here.

    python scripts/spread_tick.py
    python scripts/spread_tick.py --seconds 120
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

#: Where a virtualenv keeps its interpreter, per platform. Order matters: the Windows and
#: POSIX layouts are mutually exclusive, so whichever exists wins.
VENV_INTERPRETERS = (
    Path(".venv") / "Scripts" / "python.exe",   # Windows
    Path(".venv") / "bin" / "python",           # POSIX
    Path(".venv") / "bin" / "python3",          # POSIX, some builds
)

DEFAULT_SECONDS = 480.0


def repo_root(here: Path | None = None) -> Path:
    """The repository containing this file — never a fixed path."""
    return (here or Path(__file__).resolve()).parents[1]


def find_venv_python(repo: Path) -> Path | None:
    """The repo's virtualenv interpreter, or ``None`` if there is not one.

    Returns ``None`` rather than raising so the caller can decide whether to fall back or
    stop. A missing venv is a *configuration* fact, not an error.
    """
    for relative in VENV_INTERPRETERS:
        candidate = repo / relative
        if candidate.exists():
            return candidate
    return None


def describe_platform() -> str:
    return f"{sys.platform} ({'Windows' if sys.platform.startswith('win') else 'POSIX'})"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one spread sampling tick.")
    parser.add_argument("--seconds", type=float, default=DEFAULT_SECONDS)
    parser.add_argument("--repo", default=None,
                        help="override the repo root (default: this file's parent)")
    args = parser.parse_args()

    repo = Path(args.repo).resolve() if args.repo else repo_root()
    sampler = repo / "scripts" / "sample_spread_quiet.py"
    if not sampler.exists():
        print(f"spread tick FAILED: sampler missing at {sampler}")
        return 1

    interpreter = find_venv_python(repo)
    if interpreter is None:
        # Loud, because on a fresh host a missing venv almost always means the dependencies
        # are missing too — and the failure would otherwise surface as an import error from
        # deep inside the sampler.
        print(f"spread tick WARNING: no virtualenv found under {repo} on "
              f"{describe_platform()}; falling back to {sys.executable}")
        interpreter = Path(sys.executable)

    try:
        completed = subprocess.run(
            [str(interpreter), "-u", str(sampler), "--seconds", str(args.seconds)],
            cwd=str(repo), capture_output=True, text=True, timeout=max(120.0, args.seconds + 300),
        )
    except subprocess.TimeoutExpired:
        print("spread tick FAILED: the sampler did not finish inside its timeout")
        return 1

    lines = [line for line in (completed.stdout or "").splitlines() if line.strip()]
    if completed.returncode != 0:
        tail = (completed.stderr or "").strip().splitlines()[-1:] or ["no stderr captured"]
        print(f"spread tick FAILED (exit {completed.returncode}): {tail[0]}")
        return completed.returncode

    # One line is the contract: the quiet job runs every two hours and a verbose report
    # every time would be noise.
    print(lines[-1] if lines else "spread tick: sampler produced no output")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
