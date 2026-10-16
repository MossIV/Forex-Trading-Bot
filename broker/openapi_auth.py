"""cTrader Open API OAuth helpers.

Spec references:
  - D-027   hand-rolled JSON transport; no SDK
  - the OAuth flow is documented at help.ctrader.com/open-api/account-authentication

Three things here are easy to get wrong, and all three were verified against the
documentation rather than assumed:

1. **The token endpoint is a ``GET`` with query parameters**, not a POST with a form
   body. The docs' own curl example is
   ``curl -X GET 'https://openapi.ctrader.com/apps/token?grant_type=...&code=...'``.

2. **The URL is relative to** ``https://openapi.ctrader.com`` — so the full path is
   ``https://openapi.ctrader.com/apps/token``.

3. **A failure can arrive as HTTP 200** with an ``errorCode`` key set, rather than an
   HTTP error status. Checking only for exceptions would report success on a refused
   exchange, so :func:`_extract` inspects ``errorCode`` explicitly.

The docs are internally inconsistent about the *refresh* call — the endpoint table says
GET, but the refresh curl example uses POST. This module follows each example: GET for
the code exchange, POST for the refresh, with a fallback to the other method so a
mismatch self-corrects instead of failing opaquely.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

__all__ = [
    "AUTH_URL",
    "TOKEN_URL",
    "OpenApiAuthError",
    "build_authorization_url",
    "exchange_code",
    "refresh_access_token",
    "scope_description",
]

#: Where the user grants access.
AUTH_URL = "https://id.ctrader.com/my/settings/openapi/grantingaccess/"

#: Token endpoint. The docs give this as relative to https://openapi.ctrader.com.
TOKEN_URL = "https://openapi.ctrader.com/apps/token"

VALID_SCOPES = ("accounts", "trading")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class OpenApiAuthError(RuntimeError):
    """The OAuth exchange failed, with the server's own reason where available."""


def scope_description(scope: str) -> str:
    """Human wording for a scope, so the caller can tell the user what they grant."""
    return {
        "accounts": "view-only access (account info and statistics; no trading)",
        "trading": "FULL access, including placing, modifying and closing orders",
    }.get(scope, scope)


def build_authorization_url(client_id: str, redirect_uri: str, scope: str = "accounts") -> str:
    """Build the URL the user visits to grant access."""
    if not client_id:
        raise OpenApiAuthError("client_id is required")
    if scope not in VALID_SCOPES:
        raise OpenApiAuthError(f"scope must be one of {VALID_SCOPES}, got {scope!r}")
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "product": "web",
        }
    )
    return f"{AUTH_URL}?{query}"


def _extract(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a token response.

    A refused exchange can come back as HTTP 200 with ``errorCode`` populated, so
    presence of ``accessToken`` alone is not enough — check the error key too.
    """
    error_code = payload.get("errorCode")
    if error_code:
        raise OpenApiAuthError(f"server returned errorCode={error_code!r}")
    if not payload.get("accessToken"):
        raise OpenApiAuthError(
            f"no accessToken in response; keys received: {sorted(payload)}"
        )
    return payload


def _request(url: str, method: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        method=method,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:300]
        raise OpenApiAuthError(f"HTTP {exc.code} from the token endpoint: {body}") from exc
    except urllib.error.URLError as exc:
        raise OpenApiAuthError(f"could not reach the token endpoint: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise OpenApiAuthError(f"token endpoint did not return JSON: {exc}") from exc


def _call(params: dict[str, str], preferred_method: str, timeout: float) -> dict[str, Any]:
    """Call the token endpoint, falling back to the other method on failure.

    The docs use GET for the code exchange and POST for the refresh. Trying the other
    method on failure costs one request and removes a whole class of "why does this
    not work" from the table.
    """
    url = f"{TOKEN_URL}?{urllib.parse.urlencode(params)}"
    methods = (preferred_method, "POST" if preferred_method == "GET" else "GET")
    last_error: Exception | None = None
    for method in methods:
        try:
            return _request(url, method, timeout)
        except OpenApiAuthError as exc:
            last_error = exc
    raise last_error if last_error else OpenApiAuthError("token request failed")


def exchange_code(
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Swap an authorisation code for tokens.

    The code is valid for **one minute**, so call this the instant it arrives.
    """
    return _extract(
        _call(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
            },
            preferred_method="GET",
            timeout=timeout,
        )
    )


def refresh_access_token(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Renew an expired access token. The old access token is invalidated."""
    return _extract(
        _call(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
            preferred_method="POST",
            timeout=timeout,
        )
    )
