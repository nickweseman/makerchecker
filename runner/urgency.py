"""Quota urgency: how fast an account must be used so its weekly quota is not lost at the deadline.

Only the weekly window counts. A 5h or session window always needs about 20%/hour even when idle, so
it would hide every weekly window; those windows only decide whether an account may be claimed.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from .config import ACCOUNT_EXPIRES_ON
from .quota import snapshot_age_seconds

STALE_SECONDS = 60 * 60

# Claude reports local wall-clock text: "Jan 3, 2027, 9am", "Dec 27, 6:50pm", "2pm"
_TEXT_TIME_RE = re.compile(
    r"^(?:(?P<mon>[A-Za-z]{3})[a-z]*\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?(?:,|\s+at)?\s+)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap])m$",
    re.IGNORECASE,
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def parse_reset_time(text: str, checked_at: datetime) -> datetime | None:
    """Reset time as an aware datetime. Missing year or day means the next one after the check."""
    text = str(text or "").strip()
    if re.match(r"^\d{4}-", text):
        try:
            iso = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return iso if iso.tzinfo else iso.replace(tzinfo=timezone.utc)
    m = _TEXT_TIME_RE.match(text)
    if not m:
        return None
    local = checked_at.astimezone().replace(tzinfo=None)
    try:
        hour = int(m["h"])
        if not 1 <= hour <= 12:
            return None
        at = time(hour % 12 + (12 if m["ap"].lower() == "p" else 0), int(m["m"] or 0))
        if not m["mon"]:
            when = datetime.combine(local.date(), at)
            if when < local:
                when += timedelta(days=1)
        else:
            month = _MONTHS.index(m["mon"].lower()) + 1
            when = datetime.combine(date(int(m["year"] or local.year), month, int(m["day"])), at)
            if not m["year"] and when < local - timedelta(days=1):
                when = when.replace(year=when.year + 1)
    except ValueError:
        return None
    return when.astimezone()


def compute_urgency(
    agent: str,
    snap: dict[str, Any] | None,
    warn_pct_per_hour: float,
    now: datetime | None = None,
    expires_on: str | None = None,
) -> dict[str, Any] | None:
    """Required burn rate = remaining % / hours to min(weekly reset, account expiry).

    None when it cannot be known: no figures, unreadable reset time, or the reset has already passed.
    """
    now = now or datetime.now(timezone.utc)
    age = snapshot_age_seconds(snap, now)
    if age is None:
        return None
    window = next((w for w in snap.get("windows") or [] if w.get("name") == "weekly"), None)
    if not window:
        return None
    checked_at = datetime.fromisoformat(str(snap["checked_at"]).replace("Z", "+00:00"))
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    deadline = parse_reset_time(window.get("reset_time", ""), checked_at)
    if not deadline or deadline <= now:
        return None
    kind = "reset"
    expires_on = expires_on or ACCOUNT_EXPIRES_ON.get(agent)
    if expires_on:  # counted from the start of that day; a past expiry no longer limits anything
        expiry = datetime.combine(date.fromisoformat(expires_on), time()).astimezone()
        if now < expiry < deadline:
            deadline, kind = expiry, "expiry"
    hours = (deadline - now).total_seconds() / 3600
    remaining = float(window["remaining_pct"])
    rate = remaining / hours
    out = {
        "window": "weekly",
        "remaining_pct": remaining,
        "deadline": deadline.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "deadline_kind": kind,
        "hours_left": round(hours, 2),
        "pct_per_hour": round(rate, 4),
        "pct_per_day": round(rate * 24, 2) if hours > 24 else None,
        "warning": rate > warn_pct_per_hour,
        "stale": age > STALE_SECONDS,
    }
    left = f"{hours:.0f}h" if hours >= 1 else f"{hours * 60:.0f} min"
    per_day = f" ({out['pct_per_day']:.0f}%/day)" if out["pct_per_day"] is not None else ""
    out["text"] = f"Burn {rate:.1f}%/hr{per_day} or lose it — {'resets' if kind == 'reset' else 'account expires'} in {left}"
    return out


def rate_of(urgency: dict[str, Any] | None) -> float:
    """Sort value; accounts whose urgency is unknown rank below every known one."""
    return urgency["pct_per_hour"] if urgency else -1.0


def describe_claim(urgency: dict[str, Any] | None) -> str:
    if not urgency:
        return "urgency unknown"
    return (
        f"urgency {urgency['pct_per_hour']:.2f}%/hr: {urgency['remaining_pct']:.1f}% weekly left, "
        f"{urgency['deadline_kind']} in {urgency['hours_left']:.1f}h"
    )
