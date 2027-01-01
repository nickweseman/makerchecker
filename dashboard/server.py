"""Loopback-only HTTP server and API for the Maker-Checker dashboard."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from runner import accounts, git_ops, quota, urgency
from runner.config import (
    ACCOUNT_EXPIRES_ON,
    NO_WINDOW,
    SELF_REPO,
    VALID_AGENTS,
    VALID_MODES,
    RunnerConfig,
    WatchedRepo,
    agent_family,
    atomic_write_json,
    get_config_path,
    get_home_dir,
    load_config,
    utc_now_iso,
)
from runner.github_ops import GitHubClient, find_gh_exe
from runner.state import choose_next_assignment, load_state

from .mcp import MCPDispatcher, is_allowed_origin
from .oauth import AuthContext, OAuthProvider
from .search import search_state

# Labels that would make an agent or the runner work on an item that was set aside
PARK_REMOVES = {"needs-maker", "needs-checker", "needs-nick", "ci-blocked", "approved"}

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8895

ACCOUNT_METADATA: dict[str, dict[str, Any]] = {
    "claude": {
        "label": "Claude",
        "provider": "claude",
        "clock_note": "Claude Pro subscription (~30-day CLI auth renewal)",
        "expires_on": None,
        "severity": "info",
    },
    "agy:trumpernickel2@yahoo.com": {
        "label": "agy — trumpernickel2@yahoo.com",
        "provider": "agy",
        "email": "trumpernickel2@yahoo.com",
        "clock_note": "$1.99 promo expires ~mid-Jan 2027 (drops to free)",
        "expires_on": ACCOUNT_EXPIRES_ON["agy:trumpernickel2@yahoo.com"],
        "severity": "warn",
    },
    "agy:controlman756@gmail.com": {
        "label": "agy — controlman756@gmail.com",
        "provider": "agy",
        "email": "controlman756@gmail.com",
        "clock_note": "$4.99 × 3 promo — cancel after 3rd charge (~Mar 14, 2027)",
        "expires_on": ACCOUNT_EXPIRES_ON["agy:controlman756@gmail.com"],
        "severity": "info",
    },
    "agy:nick.weseman@gmail.com": {
        "label": "agy — nick.weseman@gmail.com",
        "provider": "agy",
        "email": "nick.weseman@gmail.com",
        "clock_note": "Primary Google account",
        "expires_on": None,
        "severity": "ok",
    },
    "agy:hunt4332yes@gmail.com": {
        "label": "agy — hunt4332yes@gmail.com",
        "provider": "agy",
        "email": "hunt4332yes@gmail.com",
        "clock_note": "$9.99 x 2 promo expires Feb 28, 2027",
        "expires_on": ACCOUNT_EXPIRES_ON["agy:hunt4332yes@gmail.com"],
        "severity": "info",
    },
    "grok": {
        "label": "Grok Build",
        "provider": "grok",
        "clock_note": "14-day Premium trial expires Jan 13, 2027 (Grok/Composer pool)",
        "expires_on": ACCOUNT_EXPIRES_ON["grok"],
        "severity": "warn",
    },
}


def list_github_repos_via_gh() -> list[dict[str, Any]]:
    """Fetch all GitHub repos Nick can access (owner + collaborator, private included, paginated)."""
    proc = subprocess.run(
        [
            find_gh_exe(),
            "api",
            "--paginate",
            "-X",
            "GET",
            "user/repos",
            "-f",
            "per_page=100",
            "-f",
            "affiliation=owner,collaborator",
            "-f",
            "sort=updated",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh api user/repos failed: {(proc.stderr or proc.stdout).strip()}")

    # --paginate emits concatenated JSON arrays when >1 page; merge cleanly
    raw = proc.stdout.strip()
    if not raw:
        return []
    decoder = json.JSONDecoder()
    idx = 0
    repos: list[dict[str, Any]] = []
    while idx < len(raw):
        while idx < len(raw) and raw[idx].isspace():
            idx += 1
        if idx >= len(raw):
            break
        chunk, end = decoder.raw_decode(raw, idx)
        idx = end
        if isinstance(chunk, list):
            repos.extend(chunk)

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in repos:
        full_name = str(r.get("full_name") or "").strip()
        if not full_name or full_name.lower() in seen:
            continue
        if full_name.lower() == SELF_REPO.lower():
            # System repo itself is excluded — loop does not modify itself
            continue
        seen.add(full_name.lower())
        result.append(
            {
                "full_name": full_name,
                "private": bool(r.get("private")),
                "archived": bool(r.get("archived")),
                "default_branch": str(r.get("default_branch") or "master"),
                "updated_at": str(r.get("updated_at") or ""),
                "description": str(r.get("description") or ""),
            }
        )
    return result


def summarize_quota(snaps: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Newest good figures (or None), plus how old they are and any newer failed check."""
    good = [s for s in snaps if quota.snapshot_age_seconds(s) is not None]
    best = max(good, key=lambda s: str(s["checked_at"]), default=None)
    checked_at = str(best["checked_at"]) if best else ""
    errors = [
        (str(s.get("last_error_at") or s.get("checked_at") or ""), s.get("last_error") or s.get("error"))
        for s in snaps
        if s.get("last_error") or s.get("error")
    ]
    error_at, error = max(errors, default=("", ""))
    if error_at < checked_at:
        error_at, error = "", ""
    age = quota.snapshot_age_seconds(best)
    return best, {
        "never_checked": best is None,
        "age_seconds": age,
        "stale": age is None or age > quota.CLAIM_MAX_AGE_SECONDS,
        "error": error,
        "error_at": error_at,
    }


class DashboardApp:
    """Application state and business logic for the Maker-Checker dashboard."""

    def __init__(
        self,
        home: Path | None = None,
        gh: GitHubClient | None = None,
        repo_lister: Callable[[], list[dict[str, Any]]] = list_github_repos_via_gh,
        clone_preparer: Callable[..., Path] = git_ops.ensure_clone,
        active_agy_getter: Callable[[], str | None] = accounts.get_active_agy_account,
        gui_detector: Callable[[], accounts.GuiStatus] = accounts.detect_antigravity_gui,
        claude_quota_fn: Callable[[], quota.QuotaCheckResult] = quota.check_claude_quota,
        agy_quota_fn: Callable[[str, bool], quota.QuotaCheckResult] = quota.check_agy_quota,
        grok_quota_fn: Callable[[], quota.QuotaCheckResult] | None = None,
    ):
        self.home = home or get_home_dir()
        self.gh = gh or GitHubClient()
        self.repo_lister = repo_lister
        self.clone_preparer = clone_preparer
        self.active_agy_getter = active_agy_getter
        self.gui_detector = gui_detector
        self.claude_quota_fn = claude_quota_fn
        self.agy_quota_fn = agy_quota_fn
        if grok_quota_fn is None and claude_quota_fn is quota.check_claude_quota and agy_quota_fn is quota.check_agy_quota:
            grok_quota_fn = quota.check_grok_quota
        self.grok_quota_fn = grok_quota_fn

        self._lock = threading.Lock()
        self._repos_cache: list[dict[str, Any]] | None = None
        self._repos_cached_at: str | None = None
        self._live_quotas: dict[str, dict[str, Any]] = {}
        # repo -> background setup progress (labels_status, clone_status, errors); only repos added since startup
        self._repo_setup: dict[str, dict[str, Any]] = {}
        self._resolved_attention: dict[str, str] = {}  # the same for the "Needs a look" list, by `since`
        self._resolved_needs_nick: dict[str, str] = {}  # "repo#num" -> parked_at resolved locally before next poll
        self._last_gui: accounts.GuiStatus | None = None

    def _load_or_default_config(self) -> RunnerConfig:
        path = get_config_path(self.home)
        if not path.exists():
            cfg = RunnerConfig()
            atomic_write_json(path, cfg.to_dict())
            return cfg
        return load_config(self.home)

    def _save_config(self, cfg: RunnerConfig) -> None:
        errors = cfg.validate()
        if errors:
            raise ValueError("; ".join(errors))
        atomic_write_json(get_config_path(self.home), cfg.to_dict())

    def _unresolved(self, st: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Needs-nick and attention items, without those just resolved here that the runner has not dropped yet."""
        needs_nick = [
            n for n in (st.get("needs_nick") or [])
            if isinstance(n, dict)
            and self._resolved_needs_nick.get(f"{n.get('repo')}#{n.get('number')}") != str(n.get("parked_at") or "")
        ]
        attention = [
            a for a in (st.get("attention") or [])
            if isinstance(a, dict)
            and self._resolved_attention.get(f"{a.get('repo')}#{a.get('number')}") != str(a.get("since") or "")
        ]
        return needs_nick, attention

    def search_items(self, query: str, limit: int = 20) -> dict[str, Any]:
        """Search the saved state only: no PowerShell, GitHub or quota call, so it answers at once."""
        with self._lock:
            cfg = self._load_or_default_config()
            st = load_state(self.home)
            needs_nick, attention = self._unresolved(st)
        return search_state({**st, "needs_nick": needs_nick, "attention": attention}, [w.to_dict() for w in cfg.watched_repos], query, limit)

    def get_dashboard_payload(self, gui: accounts.GuiStatus | None = None) -> dict[str, Any]:
        # Slow (starts PowerShell), so run it before taking the lock other requests wait on
        if gui is None:
            gui = self.gui_detector()
        with self._lock:
            self._last_gui = gui
            cfg = self._load_or_default_config()
            st = load_state(self.home)
            active_agy = self.active_agy_getter()
            next_pair = choose_next_assignment(cfg, st)

            quotas_merged: dict[str, Any] = {}
            quota_status: dict[str, Any] = {}
            for agent_id in VALID_AGENTS:
                snaps = [s for s in (self._live_quotas.get(agent_id), (st.get("last_seen_quotas") or {}).get(agent_id)) if s]
                quotas_merged[agent_id], quota_status[agent_id] = summarize_quota(snaps)
            urgencies = {
                a: urgency.compute_urgency(a, q, cfg.burn_warning_pct_per_hour) for a, q in quotas_merged.items()
            }
            by_urgency = sorted(VALID_AGENTS, key=lambda a: -urgency.rate_of(urgencies[a]))
            refresh = dict(st.get("quota_refresh") or {})
            requested = cfg.quota_refresh_requested_at
            refresh["requested_at"] = requested
            refresh["waiting_for_runner"] = bool(requested) and requested != refresh.get("handled_request")
            refresh["interval_minutes"] = cfg.quota_refresh_minutes

            same_model_warning = agent_family(cfg.maker) == agent_family(cfg.checker)
            watched_out = []
            for wr in cfg.watched_repos:
                d = wr.to_dict()
                d.update(self._repo_setup.get(wr.repo) or {})
                watched_out.append(d)

            raw_needs_nick, attention = self._unresolved(st)
            return {
                "now": utc_now_iso(),
                "accounts": ACCOUNT_METADATA,
                "valid_agents": list(VALID_AGENTS),
                "valid_modes": list(VALID_MODES),
                "active_agy_account": active_agy,
                "antigravity_gui": {
                    "running": gui.running,
                    "process_count": gui.process_count,
                    "window_titles": gui.window_titles,
                    "system_idle_ms": gui.system_idle_ms,
                },
                "config": {
                    "maker": cfg.maker,
                    "checker": cfg.checker,
                    "mode": cfg.mode,
                    "watched_repos": watched_out,
                    "poll_interval_seconds": cfg.poll_interval_seconds,
                    "maker_timeout_seconds": cfg.maker_timeout_seconds,
                    "checker_timeout_seconds": cfg.checker_timeout_seconds,
                    "reassign_requests": cfg.reassign_requests,
                    "extra_round_grants": cfg.extra_round_grants,
                    "max_slots": cfg.max_slots,
                    "agent_pool": cfg.agent_pool,
                    "max_ci_fix_rounds": cfg.max_ci_fix_rounds,
                    "quota_refresh_minutes": cfg.quota_refresh_minutes,
                    "burn_warning_pct_per_hour": cfg.burn_warning_pct_per_hour,
                    "grok_model": cfg.grok_model,
                    "max_open_prs_per_repo": cfg.max_open_prs_per_repo,
                    "second_opinion": cfg.second_opinion,
                },
                "same_model_warning": same_model_warning,
                "next_assignment": next_pair,
                "runner": st.get("runner"),
                "in_flight": st.get("in_flight"),
                "slots": st.get("slots") or {},
                "ci_pending": st.get("ci_pending") or {},
                "last_assigned": st.get("last_assigned"),
                "needs_nick": raw_needs_nick,
                "attention": attention,
                "completed": st.get("completed") or [],
                "queue": st.get("queue") or [],
                "parked": st.get("parked") or {},
                "quotas": quotas_merged,
                "quota_status": quota_status,
                "quota_urgency": urgencies,
                "urgency_order": by_urgency,
                # An account under a minimum cannot be claimed, so it is never "use next"
                "use_next": next((a for a in by_urgency if urgencies[a] and (quotas_merged[a] or {}).get("ok")), None),
                "quota_refresh": refresh,
                "asset_version": static_asset_version("app.js"),
                "asset_versions": {
                    "app.js": static_asset_version("app.js"),
                    "style.css": static_asset_version("style.css"),
                },
                "log_tail": (st.get("log_tail") or [])[-50:],
            }

    def update_assignment(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg = self._load_or_default_config()
            if "maker" in body:
                cfg.maker = str(body["maker"]).strip()
            if "checker" in body:
                cfg.checker = str(body["checker"]).strip()
            if "mode" in body:
                cfg.mode = str(body["mode"]).strip()
            if "agent_pool" in body:
                raw_pool = body["agent_pool"]
                if not isinstance(raw_pool, list):
                    raise ValueError("agent_pool must be a list of agent IDs")
                cfg.agent_pool = list(dict.fromkeys(str(a).strip() for a in raw_pool if str(a).strip()))
            self._save_config(cfg)
        return self.get_dashboard_payload()

    def refresh_active_quotas(self) -> dict[str, Any]:
        """Refresh Claude, Grok, and currently active agy account ONLY (never switches accounts)."""
        active_agy = self.active_agy_getter()
        c_res = self.claude_quota_fn().to_dict()
        g_res = self.grok_quota_fn().to_dict() if self.grok_quota_fn is not None else None
        a_res = None
        if active_agy:
            a_key = f"agy:{active_agy}"
            a_res = self.agy_quota_fn(a_key, False).to_dict()
        with self._lock:
            for key, res in (("claude", c_res), ("grok", g_res), (f"agy:{active_agy}", a_res)):
                if res is not None:
                    self._live_quotas[key] = quota.merge_snapshot(self._live_quotas.get(key), res)
        return self.get_dashboard_payload()

    def request_quota_refresh(self) -> dict[str, Any]:
        """Ask the runner to refresh all accounts. Only the runner may switch the agy login, because
        only it knows whether a session is using it."""
        with self._lock:
            cfg = self._load_or_default_config()
            cfg.quota_refresh_requested_at = utc_now_iso()
            self._save_config(cfg)
        return self.get_dashboard_payload()

    def list_repos(self, force_refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            need_fetch = self._repos_cache is None or force_refresh
        fetched: list[dict[str, Any]] | None = None
        if need_fetch:
            # Slow (paginated `gh api`), so run outside the lock other requests wait on
            fetched = self.repo_lister()
        with self._lock:
            if fetched is not None:
                self._repos_cache = fetched
                self._repos_cached_at = utc_now_iso()
            cfg = self._load_or_default_config()
            watched_set = {w.repo.lower() for w in cfg.watched_repos}
            repos = [
                {**r, "watched": r["full_name"].lower() in watched_set}
                for r in (self._repos_cache or [])
            ]
            return {"repos": repos, "cached_at": self._repos_cached_at}

    def add_watched_repo(self, body: dict[str, Any], wait_for_labels: bool = True) -> dict[str, Any]:
        repo = str(body.get("repo") or "").strip()
        test_command = str(body.get("test_command") or "").strip()
        if not repo or "/" not in repo:
            raise ValueError("Invalid repo slug (expected owner/name)")
        if repo.lower() == SELF_REPO.lower():
            raise ValueError(f"Cannot watch '{SELF_REPO}' (system repo cannot modify itself)")

        setup: dict[str, Any] = {
            "labels_status": "running",
            "created_labels": [],
            "label_error": "",
            "clone_status": "cloning",
            "clone_error": "",
        }
        with self._lock:
            cfg = self._load_or_default_config()
            if any(w.repo.lower() == repo.lower() for w in cfg.watched_repos):
                raise ValueError(f"Repo '{repo}' is already watched")
            cfg.watched_repos.append(
                WatchedRepo(
                    repo=repo,
                    added_at=utc_now_iso(),
                    confirmed_preexisting=[],
                    test_command=test_command,
                )
            )
            self._save_config(cfg)
            self._repo_setup[repo] = setup
            last_gui = self._last_gui

        # GitHub setup runs in the background (the network can stall for seconds) and reports through
        # each repo's setup fields. The runner also ensures labels and clones on demand.
        labels_job = threading.Thread(target=self._setup_labels, args=(repo, setup), daemon=True)
        clone_job = threading.Thread(target=self._setup_clone, args=(repo, setup), daemon=True)
        labels_job.start()
        clone_job.start()
        if wait_for_labels:
            labels_job.join()

        # The last GUI reading is display-only here and is refreshed by the page's next poll
        state = self.get_dashboard_payload(gui=last_gui)
        with self._lock:
            return {
                "repo": repo,
                **setup,
                "state": state,
            }

    def _setup_labels(self, repo: str, setup: dict[str, Any]) -> None:
        result: dict[str, Any] = {"labels_status": "ready"}
        try:
            result["created_labels"] = self.gh.ensure_labels(repo)
        except Exception as exc:
            result = {"labels_status": "error", "label_error": str(exc)}
        with self._lock:
            setup.update(result)

    def _setup_clone(self, repo: str, setup: dict[str, Any]) -> None:
        result = {"clone_status": "ready"}
        try:
            self.clone_preparer(repo, role="maker", home=self.home)
        except Exception as exc:
            result = {"clone_status": "error", "clone_error": str(exc)}
        with self._lock:
            setup.update(result)

    def remove_watched_repo(self, repo: str) -> dict[str, Any]:
        with self._lock:
            cfg = self._load_or_default_config()
            before = len(cfg.watched_repos)
            cfg.watched_repos = [w for w in cfg.watched_repos if w.repo.lower() != repo.lower()]
            if len(cfg.watched_repos) == before:
                raise KeyError(f"Repo '{repo}' is not in the watch list")
            for key in [k for k in self._repo_setup if k.lower() == repo.lower()]:
                del self._repo_setup[key]
            self._save_config(cfg)
        return self.get_dashboard_payload()

    def reassign_parked_item(self, key: str) -> dict[str, Any]:
        """Apply current dashboard maker/checker selection to a parked item via config.reassign_requests."""
        with self._lock:
            cfg = self._load_or_default_config()
            cfg.reassign_requests[key] = {
                "maker": cfg.maker,
                "checker": cfg.checker,
                "requested_at": utc_now_iso(),
            }
            self._save_config(cfg)
        return self.get_dashboard_payload()

    def confirm_preexisting_item(self, repo: str, number: int) -> dict[str, Any]:
        """Confirm a pre-existing labeled issue/PR so the runner picks it up on next poll."""
        with self._lock:
            cfg = self._load_or_default_config()
            target = next((w for w in cfg.watched_repos if w.repo.lower() == repo.lower()), None)
            if not target:
                raise KeyError(f"Repo '{repo}' is not watched")
            if int(number) not in target.confirmed_preexisting:
                target.confirmed_preexisting.append(int(number))
                self._save_config(cfg)
        return self.get_dashboard_payload()

    def authorize_extra_rounds(
        self,
        repo: str,
        number: int,
        extra_rounds: int = 2,
        target_label: str = "needs-checker",
        kind: str = "pr",
        reason: str = "",
    ) -> dict[str, Any]:
        """Authorize extra rounds for a ci-blocked item (no blocking code defects) and re-queue it."""
        if extra_rounds < 1 or extra_rounds > 5:
            raise ValueError("extra_rounds must be between 1 and 5")
        if target_label not in ("needs-checker", "needs-maker"):
            raise ValueError("target_label must be 'needs-checker' or 'needs-maker'")
        if kind not in ("pr", "issue"):
            raise ValueError("kind must be 'pr' or 'issue'")
        with self._lock:
            cfg = self._load_or_default_config()
            target = next((w for w in cfg.watched_repos if w.repo.lower() == repo.lower()), None)
            if not target:
                raise KeyError(f"Repo '{repo}' is not watched")
            canonical_repo = target.repo
            st = load_state(self.home)
            parked = st.get("parked") or {}
            # Find matching parked ci_blocked key (keyed by issue_number) if present
            grant_key = f"{canonical_repo}#{int(number)}"
            for pkey, pval in parked.items():
                if not isinstance(pval, dict):
                    continue
                if str(pval.get("repo") or "").lower() == canonical_repo.lower() and int(number) in (
                    int(pval.get("number") or 0),
                    int(pval.get("pr_number") or 0),
                    int(pval.get("issue_number") or 0),
                ):
                    grant_key = pkey
                    break
            cfg.extra_round_grants[grant_key] = {
                "extra_rounds": int(extra_rounds),
                "granted_at": utc_now_iso(),
                "reason": reason.strip() or "CI capacity/evidence blocker only (no blocking code defects)",
            }
            self._save_config(cfg)

        note = f"Authorized +{int(extra_rounds)} extra round(s) (CI capacity/evidence blocker only). Flipping to `{target_label}`."
        if reason.strip():
            note += f"\n\nReason: {reason.strip()}"
        try:
            self.gh.comment(canonical_repo, kind, int(number), note)
        except Exception:
            pass
        for old_lbl in ("ci-blocked", "needs-nick"):
            try:
                self.gh.remove_label(canonical_repo, kind, int(number), old_lbl)
            except Exception:
                pass
        self.gh.add_label(canonical_repo, kind, int(number), target_label)
        return self.get_dashboard_payload()

    def resolve_needs_nick_item(
        self,
        repo: str,
        number: int,
        action: str,
        kind: str = "pr",
        extra_rounds: int = 2,
        reason: str = "",
    ) -> dict[str, Any]:
        """One-click action on a needs-nick or "needs a look" item: send it to an agent, set it aside, or close it."""
        if action not in ("needs-maker", "needs-checker", "park", "close"):
            raise ValueError("action must be 'needs-maker', 'needs-checker', 'park', or 'close'")
        if kind not in ("pr", "issue"):
            raise ValueError("kind must be 'pr' or 'issue'")
        if extra_rounds < 0 or extra_rounds > 5:
            raise ValueError("extra_rounds must be between 0 and 5")

        with self._lock:
            cfg = self._load_or_default_config()
            target = next((w for w in cfg.watched_repos if w.repo.lower() == repo.lower()), None)
            if not target:
                raise KeyError(f"Repo '{repo}' is not watched")
            canonical_repo = target.repo
            st = load_state(self.home)
            nn_entry = next(
                (
                    n for n in (st.get("needs_nick") or [])
                    if isinstance(n, dict)
                    and str(n.get("repo") or "").lower() == canonical_repo.lower()
                    and int(n.get("number") or 0) == int(number)
                ),
                None,
            )
            parked_at = str((nn_entry or {}).get("parked_at") or "")
            look = next((a for a in (st.get("attention") or [])
                         if a.get("repo") == canonical_repo and a.get("number") == int(number)), {})
            if action in ("needs-maker", "needs-checker") and extra_rounds > 0:
                grant_key = f"{canonical_repo}#{int(number)}"
                for hkey, hval in (st.get("item_history") or {}).items():
                    if isinstance(hval, dict) and hkey.startswith(f"{canonical_repo}#") and hval.get("pr_number") == int(number):
                        grant_key = hkey
                        break
                cfg.extra_round_grants[grant_key] = {
                    "extra_rounds": int(extra_rounds),
                    "granted_at": utc_now_iso(),
                    "reason": reason.strip() or f"Resolved from Needs Nick -> {action}",
                }
                self._save_config(cfg)

        if action in ("needs-maker", "needs-checker"):
            note = f"Dashboard / Needs Nick action: flipping to `{action}`"
            if extra_rounds > 0:
                note += f" (+{int(extra_rounds)} extra round(s) authorized)"
            note += "."
            if reason.strip():
                note += f"\n\nNote: {reason.strip()}"
            try:
                self.gh.comment(canonical_repo, kind, int(number), note)
            except Exception:
                pass
            issue_number = int((nn_entry or {}).get("issue_number") or 0)
            if reason.strip() and kind == "pr" and issue_number and issue_number != int(number):
                # Agents read the owner's comments on the issue, so an answer has to be there as well
                self.gh.comment(canonical_repo, "issue", issue_number, reason.strip())
            for old_lbl in ("needs-nick", "ci-blocked", "parked"):
                try:
                    self.gh.remove_label(canonical_repo, kind, int(number), old_lbl)
                except Exception:
                    pass
            self.gh.add_label(canonical_repo, kind, int(number), action)
        elif action == "park":
            if reason.strip():
                try:
                    self.gh.comment(canonical_repo, kind, int(number), f"Parked from Needs Nick: {reason.strip()}")
                except Exception:
                    pass
            self.gh.ensure_labels(canonical_repo)  # `parked` is newer than most watched repos
            self.gh.add_label(canonical_repo, kind, int(number), "parked")  # first, so it is never without a label
            data = (self.gh.get_pr if kind == "pr" else self.gh.get_issue)(canonical_repo, int(number))
            for old_lbl in {str(lbl.get("name")) for lbl in data.get("labels") or []} & PARK_REMOVES:
                self.gh.remove_label(canonical_repo, kind, int(number), old_lbl)
        elif action == "close":
            if reason.strip():
                try:
                    self.gh.comment(canonical_repo, kind, int(number), f"Closed from Needs Nick: {reason.strip()}")
                except Exception:
                    pass
            try:
                self.gh.remove_label(canonical_repo, kind, int(number), "needs-nick")
            except Exception:
                pass
            self.gh.close_item(canonical_repo, kind, int(number))

        with self._lock:
            self._resolved_needs_nick[f"{canonical_repo}#{int(number)}"] = parked_at
            if look:
                self._resolved_attention[f"{canonical_repo}#{int(number)}"] = str(look.get("since") or "")
        return self.get_dashboard_payload()

    def get_log_tail(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return up to `limit` most recent runner audit log entries."""
        with self._lock:
            st = load_state(self.home)
            entries = st.get("log_tail") or []
            return list(entries[-max(1, min(200, int(limit))) :])

    def create_task_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a Maker-Checker GitHub issue on a watched repository."""
        with self._lock:
            cfg = self._load_or_default_config()
            target = next((w for w in cfg.watched_repos if w.repo.lower() == repo.lower()), None)
            if not target:
                raise KeyError(f"Repo '{repo}' is not watched; add it to watched_repos first")
            canonical_repo = target.repo
        return self.gh.create_issue(
            repo=canonical_repo,
            title=title,
            body=body,
            labels=labels or ["needs-maker"],
        )


STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_ASSET_RE = re.compile(r'/static/(style\.css|app\.js)(?:\?v=[^"\']*)?')


def static_asset_version(filename: str, static_dir: Path | None = None) -> str:
    """Short content hash of a static asset for automatic cache-busting."""
    path = (static_dir or STATIC_DIR) / filename
    if not path.exists():
        return "0"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:10]


def render_index_html(static_dir: Path | None = None) -> bytes:
    """Serve index.html with content-hashed ?v= query strings for style.css and app.js."""
    base = static_dir or STATIC_DIR
    html = (base / "index.html").read_text(encoding="utf-8")
    rendered = _STATIC_ASSET_RE.sub(
        lambda m: f"/static/{m.group(1)}?v={static_asset_version(m.group(1), base)}",
        html,
    )
    return rendered.encode("utf-8")


def make_handler(
    app: DashboardApp,
    mcp_token: str | None = None,
    oauth_provider: OAuthProvider | None = None,
) -> type[BaseHTTPRequestHandler]:
    mcp_dispatcher = MCPDispatcher(app)
    oauth = oauth_provider or OAuthProvider(home=app.home, bearer_token_override=mcp_token)

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep stdout quiet in tests; log concisely otherwise
            if os.environ.get("MAKERCHECKER_DASHBOARD_QUIET") == "1":
                return
            super().log_message(fmt, *args)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_static(self, filename: str, content_type: str) -> None:
            path = STATIC_DIR / filename
            if not path.exists():
                self._send_json({"error": "Not found"}, status=404)
                return
            raw = render_index_html() if filename == "index.html" else path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()

        def _content_length(self) -> int:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return 0
            try:
                length = int(raw_len)
            except ValueError:
                raise ValueError("Invalid Content-Length header") from None
            if length < 0:
                raise ValueError("Negative Content-Length header")
            return length

        def _drain_body(self) -> None:
            try:
                length = self._content_length()
            except ValueError:
                return
            if 0 < length <= 65536:
                try:
                    self.rfile.read(length)
                except OSError:
                    pass

        def _check_mcp_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not is_allowed_origin(origin):
                self._drain_body()
                self._send_json({"error": "Forbidden origin"}, status=HTTPStatus.FORBIDDEN)
                return False
            return True

        def _send_html(self, html_body: str, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
            raw = html_body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _check_mcp_auth(self) -> AuthContext | None:
            auth = self.headers.get("Authorization")
            ctx = oauth.authenticate_mcp_request(auth)
            if ctx is None:
                self._drain_body()
                raw = json.dumps({"error": "Unauthorized: valid Bearer or OAuth 2.1 token required"}).encode("utf-8")
                self.send_response(HTTPStatus.UNAUTHORIZED)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("WWW-Authenticate", oauth.www_authenticate_header())
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return None
            return ctx

        def _read_raw_json_body(self) -> Any:
            length = self._content_length()
            if length <= 0:
                return None
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _read_json_body(self) -> dict[str, Any]:
            data = self._read_raw_json_body()
            if data is None:
                return {}
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def do_OPTIONS(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/mcp":
                if not self._check_mcp_origin():
                    return
                self._send_empty(
                    HTTPStatus.NO_CONTENT,
                    {"Allow": "POST, DELETE, OPTIONS"},
                )
                return
            self._send_json({"error": "Not found"}, status=404)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
                    self._send_json(oauth.protected_resource_metadata())
                elif path == "/.well-known/oauth-authorization-server":
                    self._send_json(oauth.authorization_server_metadata())
                elif path == "/oauth/authorize":
                    flat_qs = {k: (v[0] if v else "") for k, v in qs.items()}
                    status, html_body, cookie = oauth.render_authorize_page(flat_qs)
                    extra = {"Set-Cookie": cookie} if cookie else None
                    self._send_html(html_body, status=status, extra_headers=extra)
                elif path == "/mcp":
                    if not self._check_mcp_origin() or self._check_mcp_auth() is None:
                        return
                    self._send_empty(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        {"Allow": "POST, DELETE, OPTIONS"},
                    )
                elif path in ("/", "/index.html"):
                    self._send_static("index.html", "text/html; charset=utf-8")
                elif path == "/static/style.css":
                    self._send_static("style.css", "text/css; charset=utf-8")
                elif path == "/static/app.js":
                    self._send_static("app.js", "application/javascript; charset=utf-8")
                elif path == "/api/health":
                    self._send_json({"ok": True, "service": "makerchecker-dashboard", "ts": utc_now_iso()})
                elif path == "/api/state":
                    self._send_json(app.get_dashboard_payload())
                elif path == "/api/repos":
                    force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                    self._send_json(app.list_repos(force_refresh=force))
                else:
                    self._send_json({"error": "Not found"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path == "/oauth/register":
                try:
                    body = self._read_json_body()
                except Exception as exc:
                    self._send_json({"error": "invalid_client_metadata", "error_description": str(exc)}, status=400)
                    return
                try:
                    remote_ip = self.headers.get("CF-Connecting-IP") or (self.client_address[0] if self.client_address else "127.0.0.1")
                    status, resp = oauth.register_client(body, remote_ip=remote_ip)
                    self._send_json(resp, status=status)
                except Exception as exc:
                    self._send_json({"error": "server_error", "error_description": str(exc)}, status=500)
                return

            if path == "/oauth/authorize":
                try:
                    length = self._content_length()
                    raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
                    form_values = urllib.parse.parse_qs(raw, keep_blank_values=True)
                    status, html_body, location = oauth.handle_authorize_submit(
                        form_values,
                        self.headers.get("Cookie"),
                    )
                    if status == 302 and location:
                        self._send_empty(302, {"Location": location})
                    else:
                        self._send_html(html_body, status=status)
                except ValueError as exc:
                    self._send_html(f"<h1>Bad Request</h1><p>{exc}</p>", status=400)
                except Exception as exc:
                    self._send_html(f"<h1>Server Error</h1><p>{exc}</p>", status=500)
                return

            if path == "/oauth/token":
                try:
                    length = self._content_length()
                    raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if "application/json" in ctype:
                        try:
                            parsed_json = json.loads(raw or "{}")
                            form = (
                                {str(k): str(v) for k, v in parsed_json.items() if v is not None}
                                if isinstance(parsed_json, dict)
                                else {}
                            )
                        except Exception:
                            self._send_json({"error": "invalid_request", "error_description": "Invalid JSON body"}, status=400)
                            return
                    else:
                        qs_map = urllib.parse.parse_qs(raw, keep_blank_values=True)
                        form = {k: (v[0] if v else "") for k, v in qs_map.items()}
                    status, resp = oauth.handle_token_request(form, auth_header=self.headers.get("Authorization"))
                    self._send_json(resp, status=status)
                except ValueError as exc:
                    self._send_json({"error": "invalid_request", "error_description": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": "server_error", "error_description": str(exc)}, status=500)
                return

            if path == "/mcp":
                if not self._check_mcp_origin():
                    return
                auth_ctx = self._check_mcp_auth()
                if auth_ctx is None:
                    return
                try:
                    payload = self._read_raw_json_body()
                except json.JSONDecodeError as exc:
                    self._send_json(
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                status, response = mcp_dispatcher.handle_payload(payload, scopes=auth_ctx.scopes)
                if response is None:
                    self._send_empty(status)
                else:
                    self._send_json(response, status=status)
                return

            try:
                body = self._read_json_body()
                if path == "/api/config":
                    self._send_json(app.update_assignment(body))
                elif path == "/api/quotas/refresh":
                    self._send_json(app.refresh_active_quotas())
                elif path == "/api/quotas/refresh-all":
                    self._send_json(app.request_quota_refresh(), status=202)
                elif path == "/api/watched-repos":
                    self._send_json(app.add_watched_repo(body, wait_for_labels=False), status=201)
                elif path == "/api/parked/reassign":
                    key = str(body.get("key") or "").strip()
                    if not key:
                        raise ValueError("Missing 'key'")
                    self._send_json(app.reassign_parked_item(key))
                elif path == "/api/parked/confirm":
                    repo = str(body.get("repo") or "").strip()
                    number = int(body.get("number") or 0)
                    if not repo or number <= 0:
                        raise ValueError("Missing 'repo' or valid 'number'")
                    self._send_json(app.confirm_preexisting_item(repo, number))
                elif path == "/api/parked/authorize-rounds":
                    repo = str(body.get("repo") or "").strip()
                    number = int(body.get("number") or 0)
                    if not repo or number <= 0:
                        raise ValueError("Missing 'repo' or valid 'number'")
                    extra_rounds = int(body.get("extra_rounds") or 2)
                    target_label = str(body.get("target_label") or "needs-checker").strip()
                    kind = str(body.get("kind") or "pr").strip()
                    reason = str(body.get("reason") or "")
                    self._send_json(
                        app.authorize_extra_rounds(
                            repo=repo,
                            number=number,
                            extra_rounds=extra_rounds,
                            target_label=target_label,
                            kind=kind,
                            reason=reason,
                        )
                    )
                elif path == "/api/needs-nick/action":
                    repo = str(body.get("repo") or "").strip()
                    number = int(body.get("number") or 0)
                    action = str(body.get("action") or "").strip()
                    if not repo or number <= 0 or not action:
                        raise ValueError("Missing 'repo', valid 'number', or 'action'")
                    kind = str(body.get("kind") or "pr").strip()
                    extra_rounds = int(body["extra_rounds"]) if body.get("extra_rounds") is not None else 2
                    reason = str(body.get("reason") or "")
                    self._send_json(
                        app.resolve_needs_nick_item(
                            repo=repo,
                            number=number,
                            action=action,
                            kind=kind,
                            extra_rounds=extra_rounds,
                            reason=reason,
                        )
                    )
                else:
                    self._send_json({"error": "Not found"}, status=404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                if path == "/mcp":
                    if not self._check_mcp_origin() or self._check_mcp_auth() is None:
                        return
                    self._send_empty(HTTPStatus.OK)
                elif path.startswith("/api/watched-repos/"):
                    repo = urllib.parse.unquote(path[len("/api/watched-repos/") :]).strip("/")
                    self._send_json(app.remove_watched_repo(repo))
                else:
                    self._send_json({"error": "Not found"}, status=404)
            except KeyError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

    return DashboardHandler


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    app: DashboardApp | None = None,
    mcp_token: str | None = None,
    oauth_provider: OAuthProvider | None = None,
) -> ThreadingHTTPServer:
    dashboard_app = app or DashboardApp()
    return ThreadingHTTPServer(
        (host, port),
        make_handler(dashboard_app, mcp_token=mcp_token, oauth_provider=oauth_provider),
    )
