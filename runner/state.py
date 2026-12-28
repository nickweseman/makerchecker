"""Runner state management, assignment resolution (persistent / round-robin), and crash recovery."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config import (
    RunnerConfig,
    atomic_write_json,
    get_state_path,
    is_pid_alive,
    read_json,
    utc_now_iso,
)


def default_state() -> dict[str, Any]:
    return {
        "runner": {
            "pid": os.getpid(),
            "status": "idle",
            "status_reason": "",
            "started_at": utc_now_iso(),
            "last_poll_at": None,
        },
        "in_flight": None,
        "last_assigned": None,
        "queue": [],
        "parked": {},
        "item_history": {},
        "last_seen_quotas": {},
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
            last_maker = last.get("maker")
            last_checker = last.get("checker")
            if {last_maker, last_checker} == {config.maker, config.checker}:
                return {"maker": str(last_checker), "checker": str(last_maker)}
    return {"maker": config.maker, "checker": config.checker}


def record_assignment(state: dict[str, Any], assignment: dict[str, str], key: str) -> None:
    """Persist last_assigned immediately when a new item is claimed (survives restarts)."""
    state["last_assigned"] = {
        "maker": assignment["maker"],
        "checker": assignment["checker"],
        "assigned_at": utc_now_iso(),
        "item": key,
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


def check_interrupted_in_flight(state: dict[str, Any]) -> str | None:
    """Detect whether an in-flight round was interrupted by a runner crash / PC sleep.

    Returns:
      - None: no interrupted in-flight item (either none, or PID is still alive)
      - "relaunch": first interruption -> caller should relaunch that round once
      - "escalate": second interruption of the same round -> caller should label needs-nick
    """
    in_flight = state.get("in_flight")
    if not isinstance(in_flight, dict):
        return None
    pid = int(in_flight.get("pid") or 0)
    if pid and is_pid_alive(pid):
        return None
    interruptions = int(in_flight.get("interruptions") or 0)
    if interruptions < 1:
        in_flight["interruptions"] = interruptions + 1
        in_flight["pid"] = None
        return "relaunch"
    return "escalate"
