"""Quota readers and preflight threshold checks for agy, Claude, and Grok."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .accounts import (
    detect_antigravity_gui,
    get_active_agy_account,
    restore_agy_account_if_safe,
    switch_agy_headless,
)
from .config import NO_WINDOW, agy_email, get_log_path, is_agy_agent, utc_now_iso

# Spec thresholds (Nick, Dec 27, 2026)
AGY_MIN_5H_PCT = 20.0
AGY_MIN_WEEKLY_PCT = 15.0
CLAUDE_MIN_SESSION_PCT = 15.0
CLAUDE_MIN_WEEKLY_PCT = 10.0
GROK_MIN_WEEKLY_PCT = 15.0

GROK_USAGE_TIMEOUT_SECONDS = 60
GROK_USAGE_ATTEMPTS = 2  # a second one only after a timeout
GROK_DEBUG_LOGS_KEPT = 10

CLAIM_MAX_AGE_SECONDS = 15 * 60  # an account is never claimed on quota older than this

_CLAUDE_USAGE_LINE_RE = re.compile(
    r"^\W*(?P<label>[^:]+):\s*(?P<used>\d+(?:\.\d+)?)% used\b(?P<rest>.*)$"
)
_CLAUDE_RESET_RE = re.compile(r"resets\s+(?P<at>.+?)\s*(?:\([^)]*\))?\s*$")


@dataclass
class QuotaWindow:
    name: str
    remaining_pct: float
    reset_time: str = ""
    threshold_pct: float = 0.0

    @property
    def ok(self) -> bool:
        return self.remaining_pct >= self.threshold_pct

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "remaining_pct": round(self.remaining_pct, 2),
            "threshold_pct": self.threshold_pct,
            "reset_time": self.reset_time,
            "ok": self.ok,
        }


@dataclass
class QuotaCheckResult:
    agent: str
    ok: bool
    checked_at: str = field(default_factory=utc_now_iso)
    windows: list[QuotaWindow] = field(default_factory=list)
    reset_time: str = ""
    error: str = ""
    deferred_gui: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "ok": self.ok,
            "checked_at": self.checked_at,
            "windows": [w.to_dict() for w in self.windows],
            "reset_time": self.reset_time,
            "error": self.error,
            "deferred_gui": self.deferred_gui,
        }


def merge_snapshot(prev: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """Fold a check result into the stored snapshot. A failed check keeps the last good figures and
    their checked_at, and records the error beside them."""
    if not new.get("error"):
        return {**new, "last_error": "", "last_error_at": None}
    base = dict(prev or {})
    if not base.get("windows") or base.get("error"):  # no good figures yet
        base = {"agent": new.get("agent"), "ok": False, "checked_at": None, "windows": [], "reset_time": ""}
    base.update({"error": "", "deferred_gui": False})
    base.update({"last_error": new["error"], "last_error_at": new.get("checked_at") or utc_now_iso()})
    return base


def snapshot_age_seconds(snap: dict[str, Any] | None, now: datetime | None = None) -> int | None:
    """Seconds since the last good figures; None if there are none."""
    if not snap or snap.get("error") or not snap.get("checked_at"):
        return None
    try:
        checked = datetime.fromisoformat(str(snap["checked_at"]).replace("Z", "+00:00"))
    except ValueError:
        return None
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    return max(0, int(((now or datetime.now(timezone.utc)) - checked).total_seconds()))


def find_agy_exe() -> Path | None:
    which = shutil.which("agy")
    if which:
        return Path(which)
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        candidate = Path(local_app_data) / "agy" / "bin" / "agy.exe"
        if candidate.exists():
            return candidate
    return None


def find_claude_exe() -> Path | None:
    which = shutil.which("claude")
    if which:
        return Path(which)
    local_bin = Path.home() / ".local" / "bin" / "claude.exe"
    if local_bin.exists():
        return local_bin
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        claude_data = Path(local_app_data) / "Claude-Data"
        if claude_data.exists():
            matches = sorted(
                claude_data.glob("*/claude-code/*/*/claude.exe"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if matches:
                return matches[0]
    return None


def clean_claude_env() -> dict[str, str]:
    """Return process env with ANTHROPIC_API_KEY unset so Claude bills the Pro subscription."""
    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)
    return env


def find_grok_exe() -> Path | None:
    which = shutil.which("grok")
    if which:
        return Path(which)
    candidate = Path.home() / ".grok" / "bin" / "grok.exe"
    if candidate.exists():
        return candidate
    return None


def clean_grok_env() -> dict[str, str]:
    """Return process env with XAI_API_KEY unset so Grok bills the trial/Premium subscription pool."""
    env = os.environ.copy()
    env.pop("XAI_API_KEY", None)
    return env


def parse_grok_usage_json(raw_text: str) -> QuotaCheckResult:
    """Parse `grok usage --json` output and apply threshold (weekly >= 15%)."""
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        return QuotaCheckResult(agent="grok", ok=False, error="grok usage JSON was not an object")
    if data.get("status") != "ok":
        err = data.get("error") or data.get("message") or f"status={data.get('status')}"
        return QuotaCheckResult(agent="grok", ok=False, error=f"grok usage error: {err}")
    used = data.get("usedPercent")
    if used is None or isinstance(used, bool) or not isinstance(used, (int, float)):
        return QuotaCheckResult(agent="grok", ok=False, error="Missing numeric usedPercent in grok usage JSON")
    remaining = max(0.0, min(100.0, 100.0 - float(used)))
    reset = str(data.get("resetsAt") or "")
    qw = QuotaWindow(
        name="weekly",
        remaining_pct=remaining,
        reset_time=reset,
        threshold_pct=GROK_MIN_WEEKLY_PCT,
    )
    return QuotaCheckResult(
        agent="grok",
        ok=qw.ok,
        windows=[qw],
        reset_time="" if qw.ok else reset,
    )


def _keep_grok_debug(debug_file: Path, note: str) -> str:
    """Keep the debug log of a failed check in the runner's logs folder. Returns its path, or ""."""
    try:
        logs = get_log_path().parent
        logs.mkdir(parents=True, exist_ok=True)
        text = debug_file.read_text(encoding="utf-8", errors="replace") if debug_file.exists() else ""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        kept = logs / f"grok-usage-failed-{stamp}.log"
        kept.write_text(f"{note}\n\n{text}", encoding="utf-8")
        for old in sorted(logs.glob("grok-usage-failed-*.log"))[:-GROK_DEBUG_LOGS_KEPT]:
            old.unlink(missing_ok=True)
        return str(kept)
    except OSError:
        return ""


def check_grok_quota(timeout: int = GROK_USAGE_TIMEOUT_SECONDS) -> QuotaCheckResult:
    """Run `grok usage`, which first has to start Grok's background helper. On some runs the helper
    never comes up, so a timed-out check is tried once more, and a failure keeps its debug log."""
    exe = find_grok_exe()
    if not exe:
        return QuotaCheckResult(agent="grok", ok=False, error="grok.exe not found")
    result = QuotaCheckResult(agent="grok", ok=False, error="grok usage was not run")
    with tempfile.TemporaryDirectory(prefix="grok-usage-", ignore_cleanup_errors=True) as tmp:
        for attempt in range(1, GROK_USAGE_ATTEMPTS + 1):
            debug_file = Path(tmp) / f"debug-{attempt}.log"
            timed_out = False
            try:
                proc = subprocess.run(
                    [str(exe), "usage", "--json", "--debug-file", str(debug_file)],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=clean_grok_env(),
                    stdin=subprocess.DEVNULL,
                    creationflags=NO_WINDOW,
                )
                if proc.returncode != 0 and not proc.stdout.strip():
                    error = f"grok usage failed ({proc.returncode}): {proc.stderr.strip()}"
                    result = QuotaCheckResult(agent="grok", ok=False, error=error)
                else:
                    result = parse_grok_usage_json(proc.stdout)
            except subprocess.TimeoutExpired:
                timed_out = True
                error = f"grok usage gave no answer within {timeout} seconds (attempt {attempt} of {GROK_USAGE_ATTEMPTS})"
                result = QuotaCheckResult(agent="grok", ok=False, error=error)
            except Exception as exc:
                result = QuotaCheckResult(agent="grok", ok=False, error=str(exc))
            if not result.error:
                return result
            kept = _keep_grok_debug(debug_file, f"{utc_now_iso()} attempt {attempt}: {result.error}")
            if kept:
                result.error += f"; debug log: {Path(kept).name}"
            if not timed_out:
                break
    return result


def parse_agy_usage_json(raw_text: str, agent: str) -> QuotaCheckResult:
    """Parse `agy usage --json` output and apply agy thresholds (5h >= 20%, weekly >= 15%)."""
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        return QuotaCheckResult(agent=agent, ok=False, error="agy usage JSON was not an object")
    if data.get("status") != "SUCCESS":
        return QuotaCheckResult(
            agent=agent,
            ok=False,
            error=f"agy usage returned status={data.get('status')}",
        )
    groups = data.get("command", {}).get("data", {}).get("groups", [])
    gemini_group = next((g for g in groups if g.get("name") == "Gemini Models"), None)
    if not gemini_group:
        return QuotaCheckResult(agent=agent, ok=False, error="No 'Gemini Models' group in agy usage JSON")

    windows: list[QuotaWindow] = []
    failing_resets: list[str] = []
    found_5h = False
    found_weekly = False

    for b in gemini_group.get("buckets", []):
        window = b.get("window", "")
        frac = b.get("remaining_fraction")
        reset = str(b.get("reset_time") or "")
        if frac is None:
            continue
        pct = float(frac) * 100.0
        if window == "5h":
            found_5h = True
            qw = QuotaWindow(name="5h", remaining_pct=pct, reset_time=reset, threshold_pct=AGY_MIN_5H_PCT)
            windows.append(qw)
            if not qw.ok and reset:
                failing_resets.append(reset)
        elif window == "weekly":
            found_weekly = True
            qw = QuotaWindow(name="weekly", remaining_pct=pct, reset_time=reset, threshold_pct=AGY_MIN_WEEKLY_PCT)
            windows.append(qw)
            if not qw.ok and reset:
                failing_resets.append(reset)

    if not (found_5h and found_weekly):
        return QuotaCheckResult(
            agent=agent,
            ok=False,
            windows=windows,
            error="Missing 5h or weekly bucket in agy usage JSON",
        )

    all_ok = all(w.ok for w in windows)
    reset_time = max(failing_resets) if failing_resets else ""
    return QuotaCheckResult(agent=agent, ok=all_ok, windows=windows, reset_time=reset_time)


def parse_claude_usage_json(raw_text: str) -> QuotaCheckResult:
    """Parse `claude -p "/usage" --output-format json` and apply thresholds (session >= 15%, weekly >= 10%)."""
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        return QuotaCheckResult(agent="claude", ok=False, error="Claude usage JSON was not an object")
    if data.get("is_error"):
        err = data.get("api_error") or data.get("result") or "unknown error"
        return QuotaCheckResult(agent="claude", ok=False, error=f"Claude usage error: {err}")
    usage = data.get("usage") or {}
    if int(usage.get("output_tokens") or 0) > 0:
        return QuotaCheckResult(
            agent="claude",
            ok=False,
            error="Claude /usage consumed output tokens instead of answering locally",
        )

    result_text = str(data.get("result") or "")
    windows: list[QuotaWindow] = []
    failing_resets: list[str] = []
    found_session = False
    found_weekly = False

    for line in result_text.splitlines():
        m = _CLAUDE_USAGE_LINE_RE.match(line)
        if not m:
            continue
        label = m.group("label").strip()
        used = float(m.group("used"))
        left = float(max(0, math.floor(100.0 - used)))
        rest = m.group("rest") or ""
        rm = _CLAUDE_RESET_RE.search(rest)
        reset = rm.group("at").strip() if rm else ""

        lower = label.lower()
        if "session" in lower:
            found_session = True
            qw = QuotaWindow(
                name="session",
                remaining_pct=left,
                reset_time=reset,
                threshold_pct=CLAUDE_MIN_SESSION_PCT,
            )
            windows.append(qw)
            if not qw.ok and reset:
                failing_resets.append(reset)
        elif "week" in lower:
            found_weekly = True
            qw = QuotaWindow(
                name="weekly",
                remaining_pct=left,
                reset_time=reset,
                threshold_pct=CLAUDE_MIN_WEEKLY_PCT,
            )
            windows.append(qw)
            if not qw.ok and reset:
                failing_resets.append(reset)

    if not windows:
        if "Estimated cost" in result_text:
            return QuotaCheckResult(agent="claude", ok=False, error="Claude Code is not signed in to a plan")
        return QuotaCheckResult(agent="claude", ok=False, error="Claude /usage returned no parseable usage lines")

    if not (found_session and found_weekly):
        return QuotaCheckResult(
            agent="claude",
            ok=False,
            windows=windows,
            error="Missing session or weekly line in Claude /usage output",
        )

    all_ok = all(w.ok for w in windows)
    weekly_reset = next((w.reset_time for w in windows if w.name == "weekly" and not w.ok and w.reset_time), "")
    reset_time = weekly_reset or (failing_resets[0] if failing_resets else "")
    return QuotaCheckResult(agent="claude", ok=all_ok, windows=windows, reset_time=reset_time)


def check_claude_quota(timeout: int = 30) -> QuotaCheckResult:
    exe = find_claude_exe()
    if not exe:
        return QuotaCheckResult(agent="claude", ok=False, error="claude.exe not found")
    try:
        proc = subprocess.run(
            [
                str(exe),
                "-p",
                "/usage",
                "--output-format",
                "json",
                "--no-session-persistence",
                "--strict-mcp-config",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=clean_claude_env(),
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
        if proc.returncode != 0 and not proc.stdout.strip():
            return QuotaCheckResult(
                agent="claude",
                ok=False,
                error=f"claude /usage failed ({proc.returncode}): {proc.stderr.strip()}",
            )
        return parse_claude_usage_json(proc.stdout)
    except Exception as exc:
        return QuotaCheckResult(agent="claude", ok=False, error=str(exc))


def check_agy_quota(agent: str, allow_switch: bool = True, timeout: int = 30) -> QuotaCheckResult:
    """Check agy quota for the given agy:<email> agent.

    If the target account is not currently active:
    - When allow_switch is False, returns an error without switching.
    - When Antigravity GUI is running, defers (deferred_gui=True) without switching.
    - Otherwise switches headless, runs `agy usage --json`, and restores the previous account.
    """
    exe = find_agy_exe()
    if not exe:
        return QuotaCheckResult(agent=agent, ok=False, error="agy.exe not found")

    target_email = agy_email(agent)
    active = get_active_agy_account()
    switched_from: str | None = None

    if not active or active.lower() != target_email.lower():
        if not allow_switch:
            return QuotaCheckResult(
                agent=agent,
                ok=False,
                error=f"Account {target_email} is inactive (active: {active}); switching disallowed",
            )
        gui = detect_antigravity_gui()
        if gui.running:
            return QuotaCheckResult(
                agent=agent,
                ok=False,
                deferred_gui=True,
                error=f"Deferred: Antigravity GUI is running ({gui.process_count} process(es)); cannot switch to {target_email}",
            )
        try:
            switched_from = switch_agy_headless(target_email)
        except Exception as exc:
            return QuotaCheckResult(agent=agent, ok=False, error=str(exc))

    try:
        proc = subprocess.run(
            [str(exe), "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
        if proc.returncode != 0 and not proc.stdout.strip():
            return QuotaCheckResult(
                agent=agent,
                ok=False,
                error=f"agy usage failed ({proc.returncode}): {proc.stderr.strip()}",
            )
        now_active = get_active_agy_account()
        if not now_active or now_active.lower() != target_email.lower():
            # The figures could belong to either account, so they are not usable
            return QuotaCheckResult(
                agent=agent, ok=False, error=f"agy login changed to {now_active} during the check; result discarded"
            )
        return parse_agy_usage_json(proc.stdout, agent=agent)
    except Exception as exc:
        return QuotaCheckResult(agent=agent, ok=False, error=str(exc))
    finally:
        if switched_from:
            try:
                restore_agy_account_if_safe(switched_from)
            except Exception:
                pass


def check_agent_quota(agent: str, allow_switch: bool = True) -> QuotaCheckResult:
    if agent == "claude":
        return check_claude_quota()
    if agent == "grok":
        return check_grok_quota()
    if is_agy_agent(agent):
        return check_agy_quota(agent, allow_switch=allow_switch)
    return QuotaCheckResult(agent=agent, ok=False, error=f"Unknown agent: {agent}")
