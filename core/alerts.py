"""Zero-dependency webhook alerting for unattended 24/7 Alpaca paper/live execution.

Supports optional ``ALERT_WEBHOOK_URL`` in ``.env`` using 100% Python 3.11+ stdlib:
  - Discord webhooks (``discord.com/api/webhooks/...``)
  - Slack incoming webhooks (``hooks.slack.com/...``)
  - ntfy.sh / generic plain-text webhooks (e.g. ``https://ntfy.sh/<your-private-topic>``)

Safety invariants:
  - Silent no-op if ``ALERT_WEBHOOK_URL`` is unset (zero overhead, zero config required).
  - Never echoes or logs the full webhook URL or embedded tokens.
  - Never raises out of ``send_alert``: alert delivery errors are logged as warnings so
    trading execution and KillSwitch state updates are never interrupted.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

__all__ = ["send_alert"]

logger = logging.getLogger("alpaca_macro_rp")


def _build_payload(url: str, title: str, body: str, level: str) -> tuple[bytes, dict[str, str]]:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host.endswith("discord.com") or host.endswith("discordapp.com"):
        text = f"**{title}**\n{body}"
        if len(text) > 1900:
            text = text[:1897] + "..."
        return (
            json.dumps({"content": text}).encode("utf-8"),
            {"Content-Type": "application/json", "User-Agent": "alpaca-macro-rp/1.0"},
        )
    if host == "hooks.slack.com":
        text = f"*{title}*\n{body}"
        return (
            json.dumps({"text": text}).encode("utf-8"),
            {"Content-Type": "application/json", "User-Agent": "alpaca-macro-rp/1.0"},
        )
    # ntfy.sh & generic plain-text endpoints
    priority = "4" if level in ("error", "critical") else ("3" if level == "warning" else "3")
    headers = {
        "Content-Type": "text/plain; charset=utf-8",
        "Title": title[:120],
        "Priority": priority,
        "User-Agent": "alpaca-macro-rp/1.0",
    }
    return body.encode("utf-8"), headers


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects that downgrade an HTTPS webhook to cleartext HTTP."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urllib.parse.urlparse(newurl).scheme.lower() != "https":
            raise urllib.error.URLError("refusing redirect to non-HTTPS webhook destination")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def send_alert(
    title: str,
    body: str,
    *,
    webhook_url: str | None = None,
    level: str = "info",
    timeout: float = 10.0,
) -> bool:
    """Deliver a concise notification to ``ALERT_WEBHOOK_URL`` if configured.

    Requires ``https://`` (and rejects redirects to non-HTTPS destinations) so webhook
    tokens and portfolio alert details are never transmitted in cleartext.
    Returns ``True`` if delivered (HTTP 2xx), ``False`` if unconfigured or failed.
    """
    url = (webhook_url if webhook_url is not None else os.environ.get("ALERT_WEBHOOK_URL", "")).strip()
    if not url:
        return False

    parsed = urllib.parse.urlparse(url)
    safe_host = parsed.hostname or "<invalid-host>"
    if parsed.scheme.lower() != "https":
        logger.warning("ALERT SKIPPED: HTTPS required for webhook host %s", safe_host)
        return False

    data, headers = _build_payload(url, title, body, level)
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            ok = 200 <= getattr(resp, "status", 200) < 300
            if not ok:
                logger.warning("ALERT FAILED: HTTP %s from %s", getattr(resp, "status", "?"), safe_host)
            return ok
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Never include `url` (which holds the webhook secret token) in logs
        reason = getattr(exc, "code", None) or type(exc).__name__
        logger.warning("ALERT FAILED (%s) to %s", reason, safe_host)
        return False
