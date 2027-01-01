"""Text search over what the runner already tracks. Read-only, and it never starts a slow check."""

from __future__ import annotations

from typing import Any

MAX_RESULTS = 50


def _first(item: dict[str, Any], *keys: str) -> Any:
    return next((item[k] for k in keys if item.get(k)), None)


def _work_item(status: str, item: Any, key: str = "") -> dict[str, Any] | None:
    """One issue or PR, whichever list it is in. Dict-shaped lists are keyed 'owner/repo#number'."""
    if not isinstance(item, dict):
        return None
    key_repo, _, key_number = key.partition("#")
    repo = str(item.get("repo") or (key_repo if key_number else ""))
    number = _first(item, "number", "pr_number", "issue_number") or key_number
    if not repo or not number:
        return None
    ref = f"{repo}#{number}"
    people = [f"{role} {item[role]}" for role in ("maker", "checker") if isinstance(item.get(role), str) and item[role]]
    notes = [item[k] for k in ("reason", "question", "waiting_reason", "checks") if isinstance(item.get(k), str) and item[k]]
    return {
        "id": ref,
        "type": "item",
        "title": str(item.get("title") or ref),
        "date": _first(item, "merged_at", "parked_at", "since", "started_at", "updated_at", "created_at"),
        "status": status,
        "text": " · ".join([ref, *people, *notes]),
        # GitHub sends /issues/N to the pull request when N is one
        "url": str(item.get("url") or f"https://github.com/{repo}/issues/{number}"),
    }


def _rows(state: dict[str, Any], repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any] | None] = []
    for name, status in (
        ("slots", "running"),
        ("needs_nick", "needs Nick"),
        ("attention", "needs a look"),
        ("ci_pending", "waiting on CI"),
        ("parked", "parked"),
        ("queue", "queued"),
        ("completed", "completed"),
    ):
        value = state.get(name) or []
        pairs = value.items() if isinstance(value, dict) else (("", item) for item in value)
        rows += [_work_item(status, item, str(key)) for key, item in pairs]
    for repo in repos:
        name = str(repo.get("repo") or "")
        rows.append({
            "id": name, "type": "repo", "title": name, "date": None, "status": "watched",
            "text": str(repo.get("test_command") or ""), "url": f"https://github.com/{name}",
        })
    for entry in reversed(state.get("log_tail") or []):
        if isinstance(entry, dict):
            rows.append({
                "id": f"log:{entry.get('ts')}:{entry.get('event')}", "type": "log", "title": str(entry.get("event") or ""),
                "date": entry.get("ts"), "status": None, "text": str(entry.get("message") or ""), "url": None,
            })
    return [r for r in rows if r]


def search_state(state: dict[str, Any], repos: list[dict[str, Any]], query: str, limit: int = 20) -> dict[str, Any]:
    """Any word may match. More matching words first, then items before repos before log lines, then newest."""
    words = query.lower().split()
    if not words:
        raise ValueError("Provide at least one word in 'query'")
    order = {"item": 2, "repo": 1, "log": 0}
    scored = []
    for row in _rows(state, repos):
        text = " ".join(str(row[k] or "") for k in ("id", "title", "status", "text")).lower()
        hits = sum(w in text for w in words)
        if hits:
            scored.append(((hits, order[row["type"]], str(row["date"] or "")), row))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return {"query": query, "count": len(scored), "results": [row for _, row in scored[: max(1, min(MAX_RESULTS, limit))]]}
