"""Probe cTrader Open API — the decisive test for V20/V21.

Question: **is the cTrader Open API available to a BlackBull retail demo account?**

The whole thing hinges on one step: after authenticating the application, ask the
backend for the account list belonging to your access token. If account
`<your login>` comes back, the answer is yes.

This is a **hand-rolled JSON client** — no Twisted, no protobuf, no official SDK.
Reasons (see D-026): the SDK pins `protobuf==3.20.1` and downgrades `pyopenssl`,
which broke `service_identity` and degraded TLS verification in our venv. JSON over
port 5036 needs none of that, and the wire format is a 4-byte big-endian length
prefix plus a JSON body.

**Secrets are never printed.** The client secret and access token are masked in all
output, including echoed message payloads.

Setup (see `.env.example`):
    OPENAPI_CLIENT_ID=...        # from the Open API portal, after Spotware approves the app
    OPENAPI_CLIENT_SECRET=...
    OPENAPI_ACCESS_TOKEN=...     # from the OAuth code exchange

Usage:
    .venv/Scripts/python.exe scripts/openapi_probe.py
    .venv/Scripts/python.exe scripts/openapi_probe.py --exchange-code <CODE>
    .venv/Scripts/python.exe scripts/openapi_probe.py --framing newline
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import struct
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.fix_probe import load_env  # noqa: E402

# --- endpoints ------------------------------------------------------------- #
DEMO_HOST = "demo.ctraderapi.com"
JSON_PORT = 5036          # JSON only works on 5036
TOKEN_URL = "https://openapi.ctrader.com/apps/token"   # verify if the exchange 404s

# --- payload types (read from the official SDK's generated classes) --------- #
PAYLOAD_TYPE = {
    "ProtoHeartbeatEvent": 51,
    "ProtoOAApplicationAuthReq": 2100,
    "ProtoOAApplicationAuthRes": 2101,
    "ProtoOAAccountAuthReq": 2102,
    "ProtoOAAccountAuthRes": 2103,
    "ProtoOAErrorRes": 2142,
    "ProtoOAGetAccountListByAccessTokenReq": 2149,
    "ProtoOAGetAccountListByAccessTokenRes": 2150,
}
PAYLOAD_NAME = {v: k for k, v in PAYLOAD_TYPE.items()}

#: Keys whose values must never be rendered.
SECRET_KEYS = frozenset({"clientSecret", "accessToken", "refreshToken", "password", "code"})

MASK = "***"


def redact(obj):
    """Recursively mask secret values in a decoded message."""
    if isinstance(obj, dict):
        return {k: (MASK if k in SECRET_KEYS else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def send_message(sock, payload_type: int, payload: dict, framing: str) -> str:
    client_msg_id = str(uuid.uuid4())
    body = json.dumps(
        {"clientMsgId": client_msg_id, "payloadType": payload_type, "payload": payload}
    ).encode("utf-8")
    if framing == "length":
        sock.sendall(struct.pack(">I", len(body)) + body)
    else:
        sock.sendall(body + b"\n")
    return client_msg_id


def receive_messages(sock, framing: str, timeout: float) -> list[dict]:
    """Read whatever arrives within ``timeout``; returns decoded messages."""
    messages: list[dict] = []
    buffer = b""
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        sock.settimeout(max(0.1, deadline - time.monotonic()))
        try:
            chunk = sock.recv(65536)
        except (socket.timeout, TimeoutError):
            break
        except OSError:
            break
        if not chunk:
            break
        buffer += chunk

        while True:
            if framing == "length":
                if len(buffer) < 4:
                    break
                (size,) = struct.unpack(">I", buffer[:4])
                if len(buffer) < 4 + size:
                    break
                raw, buffer = buffer[4 : 4 + size], buffer[4 + size :]
            else:
                if b"\n" not in buffer:
                    break
                raw, buffer = buffer.split(b"\n", 1)

            try:
                messages.append(json.loads(raw.decode("utf-8")))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue

    return messages


def exchange_code(client_id: str, client_secret: str, code: str, redirect_uri: str) -> dict:
    """Swap an OAuth authorisation code for an access token.

    The code is valid for only ONE MINUTE, so this must run immediately.
    """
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
    parser = argparse.ArgumentParser(description="Probe cTrader Open API (JSON, port 5036).")
    parser.add_argument("--exchange-code", metavar="CODE", default=None,
                        help="OAuth authorisation code to exchange for an access token (valid 1 minute).")
    parser.add_argument("--redirect-uri", default=os.environ.get("OPENAPI_REDIRECT_URI", ""),
                        help="Redirect URI registered for the app (required for the code exchange).")
    parser.add_argument("--framing", choices=["length", "newline"], default="length",
                        help="TCP framing. 'length' = 4-byte big-endian prefix (default).")
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args()

    if not load_env():
        return 2

    client_id = os.environ.get("OPENAPI_CLIENT_ID", "")
    client_secret = os.environ.get("OPENAPI_CLIENT_SECRET", "")
    access_token = os.environ.get("OPENAPI_ACCESS_TOKEN", "")

    print("=== cTrader Open API probe (JSON, no SDK) ===")
    print(f"  endpoint      : {DEMO_HOST}:{JSON_PORT}")
    print(f"  clientId      : {client_id or 'MISSING'}")
    print(f"  clientSecret  : {'set' if client_secret else 'MISSING'}")
    print(f"  accessToken   : {'set' if access_token else 'MISSING'}")
    print(f"  framing       : {args.framing}")
    print()

    # --- optional: swap an authorisation code for a token ------------------ #
    if args.exchange_code:
        if not (client_id and client_secret and args.redirect_uri):
            print("  --exchange-code needs OPENAPI_CLIENT_ID, OPENAPI_CLIENT_SECRET and --redirect-uri")
            return 2
        print("  exchanging authorisation code for an access token ...")
        try:
            payload = exchange_code(client_id, client_secret, args.exchange_code, args.redirect_uri)
        except Exception as exc:  # noqa: BLE001
            print(f"  TOKEN EXCHANGE FAILED: {type(exc).__name__}: {exc}")
            print("  (If this 404s, verify TOKEN_URL in this script against the docs.)")
            return 1
        token = payload.get("accessToken", "")
        print(f"  token exchange OK. accessToken {'set' if token else 'MISSING'}")
        if token:
            print(f"  add this to .env (never share it): OPENAPI_ACCESS_TOKEN=<{len(token)} chars>")
            access_token = token

    if not (client_id and client_secret):
        print("  Cannot continue without OPENAPI_CLIENT_ID and OPENAPI_CLIENT_SECRET.")
        return 2

    # --- connect ----------------------------------------------------------- #
    context = ssl.create_default_context()
    try:
        raw = socket.create_connection((DEMO_HOST, JSON_PORT), timeout=args.timeout)
        sock = context.wrap_socket(raw, server_hostname=DEMO_HOST)
    except (OSError, ssl.SSLError) as exc:
        print(f"  CONNECT FAILED: {exc}")
        return 1
    print(f"  TLS connected ({sock.version()})")

    try:
        # 1. authenticate the application
        send_message(sock, PAYLOAD_TYPE["ProtoOAApplicationAuthReq"],
                     {"clientId": client_id, "clientSecret": client_secret}, args.framing)
        print("  -> ProtoOAApplicationAuthReq (2100)")

        responses = receive_messages(sock, args.framing, args.timeout)
        if not responses:
            print("  NO RESPONSE to the application auth.")
            print("  Likely the TCP framing differs from the assumption. Retry with --framing newline.")
            return 1

        app_auth_ok = False
        for message in responses:
            name = PAYLOAD_NAME.get(message.get("payloadType"), message.get("payloadType"))
            print(f"  <- {name}: {json.dumps(redact(message.get('payload')), sort_keys=True)[:300]}")
            if message.get("payloadType") == PAYLOAD_TYPE["ProtoOAApplicationAuthRes"]:
                app_auth_ok = True
            if message.get("payloadType") == PAYLOAD_TYPE["ProtoOAErrorRes"]:
                print(f"  APPLICATION AUTH REJECTED: {message.get('payload')}")
                return 1

        if not app_auth_ok:
            print("  No ProtoOAApplicationAuthRes received.")
            return 1
        print("  APPLICATION AUTHENTICATED")

        if not access_token:
            print("\n  No access token, so the account list cannot be requested.")
            print("  Complete the OAuth flow and set OPENAPI_ACCESS_TOKEN, then re-run.")
            return 0

        # 2. THE DECISIVE STEP: which accounts does this token cover?
        send_message(sock, PAYLOAD_TYPE["ProtoOAGetAccountListByAccessTokenReq"],
                     {"accessToken": access_token}, args.framing)
        print("\n  -> ProtoOAGetAccountListByAccessTokenReq (2149)")

        responses = receive_messages(sock, args.framing, args.timeout)
        if not responses:
            print("  NO RESPONSE to the account-list request.")
            return 1

        accounts: list = []
        for message in responses:
            name = PAYLOAD_NAME.get(message.get("payloadType"), message.get("payloadType"))
            print(f"  <- {name}")
            if message.get("payloadType") == PAYLOAD_TYPE["ProtoOAGetAccountListByAccessTokenRes"]:
                accounts = (message.get("payload") or {}).get("ctidTraderAccount", []) or []
            if message.get("payloadType") == PAYLOAD_TYPE["ProtoOAErrorRes"]:
                print(f"  ACCOUNT LIST REJECTED: {message.get('payload')}")
                return 1

        print(f"\n  accounts returned: {len(accounts)}")
        for account in accounts:
            print(f"    - ctidTraderAccountId={account.get('ctidTraderAccountId')} "
                  f"live={account.get('isLive')} "
                  f"traderLogin={account.get('traderLogin')} "
                  f"broker={account.get('brokerName') or account.get('brokerTitleShort')}")

        if accounts:
            print("\n  RESULT: Open API IS AVAILABLE for this account.")
            print("  This is the answer to V20/V21 — proceed with the Open API adapter.")
            return 0
        print("\n  RESULT: authenticated but no accounts returned. Unexpected — report this.")
        return 1
    finally:
        try:
            sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
