"""Runner state management, assignment resolution (persistent / round-robin), and crash recovery."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config import (
    RunnerConfig,
    atomic_write_json,
    get_state_path,
    read_json,
    utc_now_iso,
)


MAX_INTERRUPTIONS = 3  # rounds cut off by a crash, a restart or sleep, in a row


def default_state() -> dict[str, Any]:
    return {
        "runner": {
            "pid": os.getpid(),
            "status": "idle",
            "status_reason": "",
            "started_at": utc_now_iso(),
            "last_poll_at": None,
        },
        "slots": {},  # slot id ("1".."N") -> running agent session
        "in_flight": None,  # first entry of `slots`, kept for older readers
        "ci_pending": {},  # item key -> CI runs the runner is watching (holds no slot)
        "repo_served": {},  # repo -> dispatch sequence number, for round-robin fairness
        "last_assigned": None,
        "queue": [],
        "needs_nick": [],  # open needs-nick items across watched repos, surfaced at top of dashboard & get_queue
        "parked": {},
        "item_history": {},
        "last_seen_quotas": {},
        "quota_refresh": {},  # last refresh-all: started_at, completed_at, pending accounts, restore_to
        "audit": {},  # last check that nothing is lost: when, what it found, what it repaired
        "merged": {},  # merged PRs whose checks on the default branch are still watched, or failed
        "completed": None,  # last merged items, newest first; None until filled once from the audit log
        "attention": [],  # open items that are stuck, lost or set aside, shown on the dashboard
        "alerts": {},  # reminder and post-merge emails already sent
        "escalation_emails": {},  # enabled_since, and per item: which needs-nick labeling was emailed
        "log_tail": [],
    }


def load_state(home: Path | None = None) -> dict[str, Any]:
    path = get_state_path(home)
    raw = read_json(path)
    if not isinstance(raw, dict):
        return default_state()
    base = default_state()
    for k, v in raw.items():
        base[k] = v
    return base


def save_state(state: dict[str, Any], home: Path | None = None) -> None:
    path = get_state_path(home)
    atomic_write_json(path, state)


def item_key(repo: str, issue_or_pr: int) -> str:
    return f"{repo}#{issue_or_pr}"


def choose_next_assignment(config: RunnerConfig, state: dict[str, Any]) -> dict[str, str]:
    """Compute maker/checker assignment for the NEXT PR without mutating state.

    - persistent: always (config.maker, config.checker).
    - round_robin: if last_assigned used the exact same unordered pair {config.maker, config.checker},
      swap roles relative to last_assigned; otherwise start with (config.maker, config.checker).
    """
    if config.mode == "round_robin":
        last = state.get("last_assigned")
        if isinstance(last, dict):
            # Swap relative to the pair that was due, even if quota made the runner pick another account
            last = last.get("due") or last
            last_maker = last.get("maker")
            last_checker = last.get("checker")
            if {last_maker, last_checker} == {config.maker, config.checker}:
                return {"maker": str(last_checker), "checker": str(last_maker)}
    return {"maker": config.maker, "checker": config.checker}


def record_assignment(
    state: dict[str, Any], assignment: dict[str, str], key: str, due: dict[str, str] | None = None
) -> None:
    """Persist last_assigned immediately when a new item is claimed (survives restarts)."""
    state["last_assigned"] = {
        "maker": assignment["maker"],
        "checker": assignment["checker"],
        "assigned_at": utc_now_iso(),
        "item": key,
        "due": dict(due or assignment),
    }


def apply_reassign_requests(config: RunnerConfig, state: dict[str, Any]) -> list[str]:
    """Apply dashboard-written reassign_requests to parked items (does not mutate config.json)."""
    applied: list[str] = []
    parked = state.get("parked", {})
    history = state.get("item_history", {})
    for key, req in config.reassign_requests.items():
        if not isinstance(req, dict):
            continue
        maker = req.get("maker")
        checker = req.get("checker")
        requested_at = req.get("requested_at", "")
        if not maker or not checker or maker == checker:
            continue
        if key in parked:
            prev_applied = parked[key].get("reassign_applied_at", "")
            if requested_at and requested_at == prev_applied:
                continue
            parked[key]["locked_assignment"] = {"maker": maker, "checker": checker}
            parked[key]["reassign_applied_at"] = requested_at or utc_now_iso()
            parked[key]["reset_time"] = None  # allow immediate re-preflight
            if key in history:
                history[key]["locked_assignment"] = {"maker": maker, "checker": checker}
            applied.append(key)
    return applied


def apply_extra_round_grants(config: RunnerConfig, state: dict[str, Any]) -> list[str]:
    """Apply Muse/dashboard-written extra_round_grants to item_history (does not mutate config.json)."""
    applied: list[str] = []
    parked = state.get("parked", {})
    history = state.setdefault("item_history", {})
    for key, grant in (config.extra_round_grants or {}).items():
        if not isinstance(grant, dict):
            continue
        extra = int(grant.get("extra_rounds") or 0)
        granted_at = str(grant.get("granted_at") or "")
        if extra <= 0:
            continue
        hist = history.setdefault(key, {})
        prev_applied = str(hist.get("extra_rounds_applied_at") or "")
        if granted_at and granted_at == prev_applied:
            continue
        hist["extra_rounds"] = int(hist.get("extra_rounds") or 0) + extra
        hist["extra_rounds_applied_at"] = granted_at or utc_now_iso()
        hist["last_ci_capacity_blocker"] = False
        if key in parked and parked[key].get("kind") == "ci_blocked":
            del parked[key]
        applied.append(key)
    return applied


def register_interruption(entry: dict[str, Any]) -> str:
    """Count an interrupted round: "relaunch" twice, then "escalate"."""
    interruptions = int(entry.get("interruptions") or 0)
    if interruptions < MAX_INTERRUPTIONS - 1:
        entry["interruptions"] = interruptions + 1
        entry["pid"] = None
        return "relaunch"
    return "escalate"
