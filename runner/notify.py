"""NEEDS-NICK escalation emails through the Cloudflare Email Sending REST API.

Which escalations still need an email is decided in `loop.py` (`_send_escalation_emails`); this
module holds the settings, the message text and the one HTTP call.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from typing import Any

DEFAULT_FROM = "makerchecker@alerts.nickweseman.com"
DASHBOARD_NEEDS_NICK_URL = "https://makerchecker.nickweseman.com/#needs-nick"
API_URL = "https://api.cloudflare.com/client/v4/accounts/{account_id}/email/sending/send"
SEND_TIMEOUT_SECONDS = 15
MAX_TITLE_CHARS = 80
MAX_COMMENT_CHARS = 8000

_CHARTER_RE = re.compile(
    r"\b(outside|beyond|exceeds?|not (?:with)?in|not covered by)\b[^.\n]{0,80}\bcharter\b", re.IGNORECASE
)


class EmailError(Exception):
    """A failed send. Its text is safe to log: it never holds the token or the recipient."""


@dataclass(frozen=True)
class AlertConfig:
    token: str = field(default="", repr=False)
    account_id: str = ""
    to_email: str = field(default="", repr=False)
    from_email: str = DEFAULT_FROM
    turned_on: bool = True

    @property
    def disabled_reason(self) -> str:
        """Why no email is sent, or "" when email is enabled."""
        if not self.turned_on:
            return "MC_ALERT_EMAIL_ENABLED is off"
        missing = [
            name
            for name, value in (
                ("CLOUDFLARE_EMAIL_API_TOKEN", self.token),
                ("CLOUDFLARE_ACCOUNT_ID", self.account_id),
                ("MC_ALERT_TO_EMAIL", self.to_email),
            )
            if not value
        ]
        return f"not set: {', '.join(missing)}" if missing else ""


def take_config_from_env(env: MutableMapping[str, str] | None = None) -> AlertConfig:
    """Read the settings, and remove the token from the environment.

    Agent sessions and repo tests inherit this process's environment, and must not get the token.
    """
    env = os.environ if env is None else env

    def get(name: str) -> str:
        return env.get(name, "").strip()

    config = AlertConfig(
        token=get("CLOUDFLARE_EMAIL_API_TOKEN"),
        account_id=get("CLOUDFLARE_ACCOUNT_ID"),
        to_email=get("MC_ALERT_TO_EMAIL"),
        from_email=get("MC_ALERT_FROM_EMAIL") or DEFAULT_FROM,
        turned_on=get("MC_ALERT_EMAIL_ENABLED").lower() not in ("0", "false", "off", "no"),
    )
    env.pop("CLOUDFLARE_EMAIL_API_TOKEN", None)
    return config


def build_subject(repo: str, number: int, title: str) -> str:
    # Titles are untrusted: keep one line of printable text
    clean = " ".join("".join(c if c.isprintable() else " " for c in title).split())
    if len(clean) > MAX_TITLE_CHARS:
        clean = clean[: MAX_TITLE_CHARS - 3].rstrip() + "..."
    return f"[MC] NEEDS-NICK: {repo}#{number} {clean}".rstrip()


def build_body(repo: str, number: int, url: str, comments: list[dict[str, Any]]) -> str:
    """Runner's reason (if it is the newest word), then the newest comment from an agent or person."""

    def is_runner(comment: dict[str, Any]) -> bool:
        return str(comment.get("body") or "").startswith("Runner")

    asked_at = max((i for i, c in enumerate(comments) if not is_runner(c)), default=-1)
    question = comments[asked_at] if asked_at >= 0 else None
    notices = comments[asked_at + 1 :]

    parts = [
        f"{repo}#{number} needs a decision from you.",
        f"Dashboard (Needs Nick): {DASHBOARD_NEEDS_NICK_URL}",
        url,
    ]
    if notices:
        parts.append(f"Why it stopped:\n{_clip(notices[-1])}")
    if question:
        paragraphs = re.split(r"\r?\n\s*\r?\n", str(question.get("body") or ""))
        charter = next((p for p in paragraphs if _CHARTER_RE.search(p)), "")
        if charter:
            parts.append(f"Why the orchestrator could not handle it:\n{charter.strip()}")
        posted = str(question.get("createdAt") or "")
        parts.append(f"Question / latest comment{f' ({posted})' if posted else ''}:\n{_clip(question)}")
    if not comments:
        parts.append("No comment explains this escalation. Open the link for details.")
    return "\n\n".join(parts) + "\n"


def _clip(comment: dict[str, Any]) -> str:
    text = str(comment.get("body") or "").strip()
    if len(text) <= MAX_COMMENT_CHARS:
        return text
    return text[:MAX_COMMENT_CHARS].rstrip() + "\n[cut here; the rest is on GitHub]"


def send_email(config: AlertConfig, subject: str, text: str) -> str:
    """Send one email. Returns Cloudflare's message id, or raises EmailError."""
    try:
        request = urllib.request.Request(
            API_URL.format(account_id=urllib.parse.quote(config.account_id, safe="")),
            data=json.dumps(
                {"to": config.to_email, "from": config.from_email, "subject": subject, "text": text}
            ).encode(),
            headers={
                "Authorization": f"Bearer {config.token}",
                "Content-Type": "application/json",
                "User-Agent": "python-urllib",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=SEND_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise EmailError(_redact(config, f"HTTP {exc.code}: {_api_errors(exc)}")) from None
    except urllib.error.URLError as exc:
        raise EmailError(_redact(config, f"network error: {exc.reason}")) from None
    except Exception as exc:  # the text of e.g. a bad-header error can quote the token
        raise EmailError(type(exc).__name__) from None

    try:
        data = json.loads(raw)
        result = data.get("result") or {}
        rejected = data.get("success") is False or result.get("permanent_bounces") or result.get("suppressed_recipients")
        message_id = str(result.get("message_id") or "")
    except (ValueError, AttributeError):
        return ""  # accepted (HTTP 200), so sending again could duplicate it
    if rejected:
        raise EmailError("Cloudflare accepted the request, but the recipient bounced or is suppressed")
    return message_id


def _api_errors(exc: urllib.error.HTTPError) -> str:
    try:
        errors = json.loads(exc.read())["errors"]
        return "; ".join(f"{e.get('code')} {e.get('message')}" for e in errors)[:300]
    except Exception:
        return "no readable error body"


def _redact(config: AlertConfig, text: str) -> str:
    for secret in (config.token, config.to_email):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text
