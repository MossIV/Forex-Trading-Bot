"""Authoritative .env loader (never echoes credential values)."""
from __future__ import annotations

import os
from pathlib import Path

__all__ = ["load_env"]


def load_env(path: Path = Path(".env"), *, quiet: bool = False) -> bool:
    """Populate ``os.environ`` from ``.env`` without ever echoing secret values.

    ``.env`` is authoritative: it overwrites ambient variables of the same name so a stale
    shell export cannot silently mask a rotated credential.
    """
    if not path.exists():
        if not quiet:
            print(f"ERROR: {path} not found. Copy .env.example to .env and fill it in.")
        return False

    loaded = 0
    overridden: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key or not value:
            continue
        if key in os.environ and os.environ[key] != value:
            overridden.append(key)
        os.environ[key] = value
        loaded += 1

    if not quiet:
        print(f"Loaded {loaded} setting(s) from {path} (values not shown).")
        if overridden:
            print(f"  overrode ambient env var(s): {', '.join(overridden)}")
    return True
