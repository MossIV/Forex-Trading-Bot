"""OAuth helper for cTrader Open API — removes the 60-second code race.

The authorisation code is valid for **one minute**. Copy-pasting it by hand is a
race you will sometimes lose. This runs a loopback HTTP server on the port of your
registered redirect URI, catches the callback, and exchanges the code immediately.

Prerequisites:
  1. App approved by Spotware.
  2. A redirect URI registered in the portal (Edit app -> Redirect URIs).
     Pick something like ``http://localhost:8080/callback`` and register the
     EXACT string you put in ``OPENAPI_REDIRECT_URI`` -- they must match.
  3. ``OPENAPI_CLIENT_ID``, ``OPENAPI_CLIENT_SECRET``, ``OPENAPI_REDIRECT_URI``
     set in ``.env``.

Usage:
    .venv/Scripts/python.exe scripts/openapi_authorize.py
    .venv/Scripts/python.exe scripts/openapi_authorize.py --scope trading

On success the access and refresh tokens are written into ``.env`` (gitignored).
Only masked confirmations are printed; token values are never echoed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.fix_probe import load_env  # noqa: E402

AUTH_URL = "https://id.ctrader.com/my/settings/openapi/grantingaccess/"
TOKEN_URL = "https://openapi.ctrader.com/apps/token"   # verify if the exchange 404s
ENV_PATH = Path(".env")

SUCCESS_PAGE = (
    b"<!doctype html><html><head><meta charset='utf-8'><title>Authorised</title>"
    b"<style>body{font-family:system-ui;margin:4rem;line-height:1.5}</style></head>"
    b"<body><h2>Authorised</h2><p>You can close this tab and return to the terminal.</p>"
    b"</body></html>"
)

_result: dict[str, str] = {}


class CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)
        if "code" in params:
            _result["code"] = params["code"][0]
        if "error" in params:
            _result["error"] = params["error"][0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(SUCCESS_PAGE)

    def log_message(self, *args) -> None:  # silence the default stderr noise
        return


def update_env_var(path: Path, key: str, value: str) -> None:
    """Set ``key=value`` in .env, preserving everything else. Prints nothing secret."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    prefix = f"{key}="
    for index, line in enumerate(lines):
        if line.strip().startswith(prefix):
            lines[index] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def exchange_code(client_id: str, client_secret: str, code: str, redirect_uri: str) -> dict:
    form = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode()
    request = urllib.request.Request(
        TOKEN_URL, data=form, headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode())


def main() -> int:
    parser = argparse.ArgumentParser(description="cTrader Open API OAuth helper.")
    parser.add_argument("--scope", choices=["accounts", "trading"], default="accounts",
                        help="'accounts' = view only (enough to list accounts). "
                             "'trading' = full access. Default: accounts.")
    parser.add_argument("--no-browser", action="store_true", help="Do not try to open a browser.")
    parser.add_argument("--timeout", type=float, default=300.0,
                        help="Seconds to wait for the callback (default 300).")
    args = parser.parse_args()

    if not load_env():
        return 2

    client_id = os.environ.get("OPENAPI_CLIENT_ID", "")
    client_secret = os.environ.get("OPENAPI_CLIENT_SECRET", "")
    redirect_uri = os.environ.get("OPENAPI_REDIRECT_URI", "")

    missing = [k for k, v in {
        "OPENAPI_CLIENT_ID": client_id,
        "OPENAPI_CLIENT_SECRET": client_secret,
        "OPENAPI_REDIRECT_URI": redirect_uri,
    }.items() if not v]
    if missing:
        print(f"Missing in .env: {', '.join(missing)}")
        return 2

    parsed = urllib.parse.urlparse(redirect_uri)
    if not parsed.hostname or not parsed.port:
        print(f"OPENAPI_REDIRECT_URI must include a host and port to run the loopback "
              f"server; got {redirect_uri!r}")
        print("Register something like http://localhost:8080/callback in the portal.")
        return 2

    scope = args.scope
    auth_url = (
        f"{AUTH_URL}?client_id={urllib.parse.quote(client_id)}"
        f"&redirect_uri={urllib.parse.quote(redirect_uri, safe='')}"
        f"&scope={scope}&product=web"
    )

    print("=== cTrader Open API authorization ===")
    print(f"  clientId     : {client_id}")
    print(f"  redirectUri  : {redirect_uri}")
    print(f"  scope        : {scope}"
          + ("  (view only -- enough to list accounts)" if scope == "accounts" else "  (FULL trading access)"))
    print(f"  awaiting callback on port {parsed.port} ...")
    print()
    print("Open this URL and press Allow access:")
    print(f"  {auth_url}")
    print()

    if not args.no_browser:
        try:
            webbrowser.open(auth_url)
        except Exception:  # noqa: BLE001 - browser opening is best-effort
            pass

    try:
        server = HTTPServer((parsed.hostname, parsed.port), CallbackHandler)
    except OSError as exc:
        print(f"  Cannot bind {parsed.hostname}:{parsed.port} -- {exc}")
        print("  Something else is using that port. Either free it, or register a")
        print("  different redirect URI in the portal and change OPENAPI_REDIRECT_URI to match.")
        return 1

    server.timeout = args.timeout
    print(f"  listening on {parsed.hostname}:{parsed.port} ...")
    while not _result:
        server.handle_request()
    server.server_close()

    if _result.get("error"):
        print(f"  AUTHORIZATION DENIED: {_result['error']}")
        return 1
    code = _result.get("code")
    if not code:
        print("  No code received (timed out).")
        return 1

    print(f"  received authorisation code ({len(code)} chars) -- exchanging immediately")
    try:
        payload = exchange_code(client_id, client_secret, code, redirect_uri)
    except Exception as exc:  # noqa: BLE001 - a helper reports anything
        print(f"  TOKEN EXCHANGE FAILED: {type(exc).__name__}: {exc}")
        print("  If this 404s, verify TOKEN_URL in this script against the docs.")
        return 1

    access = payload.get("accessToken", "")
    refresh = payload.get("refreshToken", "")
    if not access:
        print(f"  No accessToken in the response. Keys received: {sorted(payload)}")
        return 1

    update_env_var(ENV_PATH, "OPENAPI_ACCESS_TOKEN", access)
    if refresh:
        update_env_var(ENV_PATH, "OPENAPI_REFRESH_TOKEN", refresh)

    print("  TOKEN OK")
    print(f"    accessToken  : written to .env ({len(access)} chars)")
    if refresh:
        print(f"    refreshToken : written to .env ({len(refresh)} chars, no expiry)")
    print()
    print("  Next:  .venv/Scripts/python.exe scripts/openapi_probe.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
