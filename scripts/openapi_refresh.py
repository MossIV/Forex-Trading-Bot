"""Renew the cTrader access token from the stored refresh token.

The access token expires; the refresh token does not. Renewing is **non-interactive**, which
matters because the alternative — the OAuth code exchange — needs a browser and a code that is
valid for one minute (V23), so it cannot be done unattended.

**Secrets discipline.** Nothing here prints a token, a prefix, or a length that would narrow a
guess beyond what the existing `.env` writer already does. The script reads the refresh token
from `.env`, exchanges it, and writes the results back. If it fails, the error message is
scrubbed before being shown.

    .venv/Scripts/python.exe scripts/openapi_refresh.py
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker.openapi_auth import OpenApiAuthError, refresh_access_token  # noqa: E402
from scripts.fix_probe import load_env  # noqa: E402

ENV_PATH = Path(".env")


def update_env_var(path: Path, key: str, value: str) -> None:
    """Set ``key=value`` in .env, preserving everything else. Prints nothing secret."""
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    replaced = False
    for index, line in enumerate(lines):
        if line.strip().startswith(f"{key}="):
            lines[index] = f"{key}={value}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def scrub(text: str) -> str:
    """Remove anything that looks like a credential before showing it.

    A failed token exchange can echo the request back, and the request contains the client
    secret. Errors are the easiest place to leak one by accident.
    """
    import re

    text = re.sub(r"(?i)(access_token|refresh_token|client_secret|authorization)"
                  r"[\"'=:\s]+[A-Za-z0-9._\-]+", r"\1=<redacted>", text)
    return re.sub(r"\b[A-Za-z0-9._\-]{40,}\b", "<redacted>", text)


def main() -> int:
    parser = argparse.ArgumentParser(description="Renew the cTrader access token.")
    parser.add_argument("--env", default=str(ENV_PATH))
    parser.add_argument("--dry-run", action="store_true",
                        help="exchange but do not write .env")
    args = parser.parse_args()

    if not load_env():
        print("could not load .env")
        return 2

    client_id = os.environ.get("OPENAPI_CLIENT_ID", "")
    client_secret = os.environ.get("OPENAPI_CLIENT_SECRET", "")
    refresh = os.environ.get("OPENAPI_REFRESH_TOKEN", "")
    missing = [name for name, value in (
        ("OPENAPI_CLIENT_ID", client_id),
        ("OPENAPI_CLIENT_SECRET", client_secret),
        ("OPENAPI_REFRESH_TOKEN", refresh),
    ) if not value]
    if missing:
        print(f"Missing in .env: {', '.join(missing)}")
        print("Run scripts/openapi_authorize.py once, interactively, to obtain them.")
        return 2

    print("Requesting a new access token...")
    try:
        payload = refresh_access_token(client_id, client_secret, refresh)
    except OpenApiAuthError as exc:
        print(f"refresh failed: {scrub(str(exc))}")
        print()
        print("If the refresh token has been revoked or rotated, the interactive flow is the")
        print("only way back: .venv/Scripts/python.exe scripts/openapi_authorize.py "
              "--scope trading")
        return 1

    access = payload.get("accessToken", "")
    new_refresh = payload.get("refreshToken", "")
    if not access:
        print("the exchange returned no access token")
        print(f"keys returned: {sorted(payload)}")
        return 1

    if args.dry_run:
        print("dry run — .env not written")
        return 0

    path = Path(args.env)
    update_env_var(path, "OPENAPI_ACCESS_TOKEN", access)
    if new_refresh:
        update_env_var(path, "OPENAPI_REFRESH_TOKEN", new_refresh)

    print(f"  accessToken  : written to {path} ({len(access)} chars)")
    if new_refresh:
        print(f"  refreshToken : written to {path} (rotated)")
    else:
        print("  refreshToken : unchanged (the exchange did not return a new one)")
    print("\nRestart anything holding the old token.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
