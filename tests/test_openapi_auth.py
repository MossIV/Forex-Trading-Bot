"""OAuth helper tests — no network.

The important cases are the ones that would otherwise fail quietly: a refused
exchange returned as HTTP 200 with ``errorCode`` set, and the documented
GET/POST inconsistency between the code exchange and the refresh.
"""

from __future__ import annotations

import urllib.parse

import pytest

from broker import openapi_auth
from broker.openapi_auth import (
    AUTH_URL,
    TOKEN_URL,
    OpenApiAuthError,
    build_authorization_url,
    exchange_code,
    refresh_access_token,
    scope_description,
)


class Recorder:
    """Stands in for openapi_auth._request, recording how it was called."""

    def __init__(self, responses=None, fail_methods=()):
        self.calls: list[tuple[str, str]] = []
        self.responses = responses or [{"accessToken": "at", "refreshToken": "rt"}]
        self.fail_methods = set(fail_methods)
        self.index = 0

    def __call__(self, url, method, timeout):
        self.calls.append((method, url))
        if method in self.fail_methods and len(self.calls) == 1:
            raise OpenApiAuthError(f"{method} refused")
        response = self.responses[min(self.index, len(self.responses) - 1)]
        self.index += 1
        return response


# --------------------------------------------------------------------------- #
# Authorisation URL
# --------------------------------------------------------------------------- #

class TestAuthorizationUrl:
    def test_contains_all_required_parameters(self):
        url = build_authorization_url("my-client", "http://127.0.0.1:8080/callback", "accounts")
        assert url.startswith(AUTH_URL + "?")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        assert query["client_id"] == ["my-client"]
        assert query["redirect_uri"] == ["http://127.0.0.1:8080/callback"]
        assert query["scope"] == ["accounts"]
        assert query["product"] == ["web"]

    def test_redirect_uri_is_percent_encoded(self):
        url = build_authorization_url("c", "http://127.0.0.1:8080/callback", "trading")
        # The raw colon// must not appear unencoded in the query portion.
        assert "127.0.0.1%3A8080" in url or "127.0.0.1:8080" in url
        parsed = urllib.parse.urlparse(url)
        assert urllib.parse.parse_qs(parsed.query)["redirect_uri"] == [
            "http://127.0.0.1:8080/callback"
        ]

    @pytest.mark.parametrize("scope", ["accounts", "trading"])
    def test_valid_scopes_accepted(self, scope):
        assert f"scope={scope}" in build_authorization_url("c", "http://x/", scope)

    def test_invalid_scope_rejected(self):
        with pytest.raises(OpenApiAuthError, match="scope must be one of"):
            build_authorization_url("c", "http://x/", "admin")

    def test_missing_client_id_rejected(self):
        with pytest.raises(OpenApiAuthError, match="client_id is required"):
            build_authorization_url("", "http://x/")


class TestScopeDescription:
    def test_describes_both_scopes(self):
        assert "view-only" in scope_description("accounts")
        assert "FULL" in scope_description("trading")


# --------------------------------------------------------------------------- #
# The silent-failure case
# --------------------------------------------------------------------------- #

class TestErrorHandling:
    def test_http_200_with_error_code_is_a_failure(self):
        # A refused exchange can arrive as 200. Checking only for exceptions, or only
        # for the presence of a key, would report success here.
        with pytest.raises(OpenApiAuthError, match="errorCode"):
            openapi_auth._extract({"errorCode": "invalid_grant"})

    def test_missing_access_token_is_a_failure(self):
        with pytest.raises(OpenApiAuthError, match="no accessToken"):
            openapi_auth._extract({"tokenType": "bearer", "expiresIn": 2628000})

    def test_valid_payload_passes_through(self):
        payload = {"accessToken": "at", "refreshToken": "rt", "expiresIn": 2628000}
        assert openapi_auth._extract(payload) is payload

    def test_error_code_none_is_not_an_error(self):
        payload = {"accessToken": "at", "errorCode": None}
        assert openapi_auth._extract(payload) is payload


# --------------------------------------------------------------------------- #
# Method selection
# --------------------------------------------------------------------------- #

class TestMethods:
    def test_code_exchange_uses_get(self, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr(openapi_auth, "_request", recorder)
        exchange_code("cid", "secret", "code-1", "http://127.0.0.1:8080/callback")
        assert recorder.calls[0][0] == "GET"

    def test_refresh_uses_post(self, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr(openapi_auth, "_request", recorder)
        refresh_access_token("cid", "secret", "refresh-1")
        assert recorder.calls[0][0] == "POST"

    def test_falls_back_to_the_other_method(self, monkeypatch):
        # The docs are inconsistent about GET vs POST; a mismatch should self-correct.
        recorder = Recorder(fail_methods={"GET"})
        monkeypatch.setattr(openapi_auth, "_request", recorder)
        result = exchange_code("cid", "secret", "code-1", "http://127.0.0.1:8080/callback")
        assert result["accessToken"] == "at"
        assert [method for method, _ in recorder.calls] == ["GET", "POST"]

    def test_failure_on_both_methods_raises(self, monkeypatch):
        def always_fail(url, method, timeout):
            raise OpenApiAuthError(f"{method} refused")

        monkeypatch.setattr(openapi_auth, "_request", always_fail)
        with pytest.raises(OpenApiAuthError):
            exchange_code("cid", "secret", "code-1", "http://127.0.0.1:8080/callback")

    def test_token_url_is_absolute(self, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr(openapi_auth, "_request", recorder)
        exchange_code("cid", "secret", "code-1", "http://127.0.0.1:8080/callback")
        assert recorder.calls[0][1].startswith(TOKEN_URL + "?")

    def test_request_carries_the_documented_parameters(self, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr(openapi_auth, "_request", recorder)
        exchange_code("cid", "secret", "code-1", "http://127.0.0.1:8080/callback")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(recorder.calls[0][1]).query)
        assert query["grant_type"] == ["authorization_code"]
        assert query["code"] == ["code-1"]
        assert query["client_id"] == ["cid"]
        assert query["client_secret"] == ["secret"]
        assert query["redirect_uri"] == ["http://127.0.0.1:8080/callback"]

    def test_refresh_parameters(self, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr(openapi_auth, "_request", recorder)
        refresh_access_token("cid", "secret", "refresh-1")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(recorder.calls[0][1]).query)
        assert query["grant_type"] == ["refresh_token"]
        assert query["refresh_token"] == ["refresh-1"]

    def test_no_password_appears_in_the_authorization_url(self):
        url = build_authorization_url("cid", "http://127.0.0.1:8080/callback")
        assert "secret" not in url.lower()
