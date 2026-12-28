"""Loopback-only HTTP server and API for the Maker-Checker dashboard."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from runner import accounts, git_ops, quota
from runner.config import (
    NO_WINDOW,
    SELF_REPO,
    VALID_AGENTS,
    VALID_MODES,
    RunnerConfig,
    WatchedRepo,
    atomic_write_json,
    get_config_path,
    get_home_dir,
    load_config,
    utc_now_iso,
)
from runner.github_ops import GitHubClient, find_gh_exe
from runner.state import choose_next_assignment, load_state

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
        "expires_on": "2027-01-15",
        "severity": "warn",
    },
    "agy:controlman756@gmail.com": {
        "label": "agy — controlman756@gmail.com",
        "provider": "agy",
        "email": "controlman756@gmail.com",
        "clock_note": "$4.99 × 3 promo — cancel after 3rd charge (~Mar 14, 2027)",
        "expires_on": "2027-03-14",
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
}

CONTRACT_FILES = ("SPEC.md", "ACCEPTANCE.md", "DECISIONS.md", "STATUS.md")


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


def check_repo_contract_files_via_gh(repo: str) -> list[str]:
    """Return list of missing contract files (SPEC.md/ACCEPTANCE.md/DECISIONS.md/STATUS.md)."""
    proc = subprocess.run(
        [find_gh_exe(), "api", f"repos/{repo}/contents"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
    )
    if proc.returncode != 0:
        return list(CONTRACT_FILES)
    try:
        items = json.loads(proc.stdout or "[]")
        names = {str(it.get("name", "")).upper() for it in items if isinstance(it, dict)}
        return [f for f in CONTRACT_FILES if f.upper() not in names]
    except Exception:
        return list(CONTRACT_FILES)


class DashboardApp:
    """Application state and business logic for the Maker-Checker dashboard."""

    def __init__(
        self,
        home: Path | None = None,
        gh: GitHubClient | None = None,
        repo_lister: Callable[[], list[dict[str, Any]]] = list_github_repos_via_gh,
        contract_checker: Callable[[str], list[str]] = check_repo_contract_files_via_gh,
        clone_preparer: Callable[..., Path] = git_ops.ensure_clone,
        active_agy_getter: Callable[[], str | None] = accounts.get_active_agy_account,
        gui_detector: Callable[[], accounts.GuiStatus] = accounts.detect_antigravity_gui,
        claude_quota_fn: Callable[[], quota.QuotaCheckResult] = quota.check_claude_quota,
        agy_quota_fn: Callable[[str, bool], quota.QuotaCheckResult] = quota.check_agy_quota,
    ):
        self.home = home or get_home_dir()
        self.gh = gh or GitHubClient()
        self.repo_lister = repo_lister
        self.contract_checker = contract_checker
        self.clone_preparer = clone_preparer
        self.active_agy_getter = active_agy_getter
        self.gui_detector = gui_detector
        self.claude_quota_fn = claude_quota_fn
        self.agy_quota_fn = agy_quota_fn

        self._lock = threading.Lock()
        self._repos_cache: list[dict[str, Any]] | None = None
        self._repos_cached_at: str | None = None
        self._live_quotas: dict[str, dict[str, Any]] = {}
        self._contract_warnings: dict[str, list[str]] = {}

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

    def get_dashboard_payload(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._load_or_default_config()
            st = load_state(self.home)
            active_agy = self.active_agy_getter()
            gui = self.gui_detector()
            next_pair = choose_next_assignment(cfg, st)

            # Merge runner's last_seen_quotas with any dashboard-refreshed live quotas (newer wins)
            quotas_merged: dict[str, Any] = {}
            runner_quotas = st.get("last_seen_quotas") or {}
            for agent_id in VALID_AGENTS:
                rq = runner_quotas.get(agent_id)
                lq = self._live_quotas.get(agent_id)
                if lq and rq:
                    quotas_merged[agent_id] = lq if str(lq.get("checked_at", "")) >= str(rq.get("checked_at", "")) else rq
                elif lq:
                    quotas_merged[agent_id] = lq
                elif rq:
                    quotas_merged[agent_id] = rq
                else:
                    quotas_merged[agent_id] = None

            same_model_warning = cfg.maker.startswith("agy:") and cfg.checker.startswith("agy:")
            watched_out = []
            for wr in cfg.watched_repos:
                d = wr.to_dict()
                d["missing_contracts"] = self._contract_warnings.get(wr.repo, [])
                watched_out.append(d)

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
                },
                "same_model_warning": same_model_warning,
                "next_assignment": next_pair,
                "runner": st.get("runner"),
                "in_flight": st.get("in_flight"),
                "last_assigned": st.get("last_assigned"),
                "queue": st.get("queue") or [],
                "parked": st.get("parked") or {},
                "quotas": quotas_merged,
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
            self._save_config(cfg)
        return self.get_dashboard_payload()

    def refresh_active_quotas(self) -> dict[str, Any]:
        """Refresh Claude + currently active agy account ONLY (never switches accounts)."""
        active_agy = self.active_agy_getter()
        c_res = self.claude_quota_fn().to_dict()
        a_res = None
        if active_agy:
            a_key = f"agy:{active_agy}"
            a_res = self.agy_quota_fn(a_key, False).to_dict()
        with self._lock:
            self._live_quotas["claude"] = c_res
            if active_agy and a_res is not None:
                self._live_quotas[f"agy:{active_agy}"] = a_res
        return self.get_dashboard_payload()

    def list_repos(self, force_refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._repos_cache is None or force_refresh:
                self._repos_cache = self.repo_lister()
                self._repos_cached_at = utc_now_iso()
            cfg = self._load_or_default_config()
            watched_set = {w.repo.lower() for w in cfg.watched_repos}
            repos = [
                {**r, "watched": r["full_name"].lower() in watched_set}
                for r in self._repos_cache
            ]
            return {"repos": repos, "cached_at": self._repos_cached_at}

    def add_watched_repo(self, body: dict[str, Any]) -> dict[str, Any]:
        repo = str(body.get("repo") or "").strip()
        test_command = str(body.get("test_command") or "").strip()
        if not repo or "/" not in repo:
            raise ValueError("Invalid repo slug (expected owner/name)")
        if repo.lower() == SELF_REPO.lower():
            raise ValueError(f"Cannot watch '{SELF_REPO}' (system repo cannot modify itself)")

        with self._lock:
            cfg = self._load_or_default_config()
            if any(w.repo.lower() == repo.lower() for w in cfg.watched_repos):
                raise ValueError(f"Repo '{repo}' is already watched")

        # Side effects outside config lock: ensure labels, check contracts, prepare clone
        created_labels: list[str] = []
        label_error = ""
        try:
            created_labels = self.gh.ensure_labels(repo)
        except Exception as exc:
            label_error = str(exc)

        missing_contracts = self.contract_checker(repo)

        clone_error = ""
        try:
            self.clone_preparer(repo, role="maker", home=self.home)
        except Exception as exc:
            clone_error = str(exc)

        with self._lock:
            cfg = self._load_or_default_config()
            if not any(w.repo.lower() == repo.lower() for w in cfg.watched_repos):
                cfg.watched_repos.append(
                    WatchedRepo(
                        repo=repo,
                        added_at=utc_now_iso(),
                        confirmed_preexisting=[],
                        test_command=test_command,
                    )
                )
                self._save_config(cfg)
            self._contract_warnings[repo] = missing_contracts

        return {
            "repo": repo,
            "created_labels": created_labels,
            "label_error": label_error,
            "missing_contracts": missing_contracts,
            "clone_error": clone_error,
            "state": self.get_dashboard_payload(),
        }

    def remove_watched_repo(self, repo: str) -> dict[str, Any]:
        with self._lock:
            cfg = self._load_or_default_config()
            before = len(cfg.watched_repos)
            cfg.watched_repos = [w for w in cfg.watched_repos if w.repo.lower() != repo.lower()]
            if len(cfg.watched_repos) == before:
                raise KeyError(f"Repo '{repo}' is not in the watch list")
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


STATIC_DIR = Path(__file__).resolve().parent / "static"


def make_handler(app: DashboardApp) -> type[BaseHTTPRequestHandler]:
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
            raw = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if path in ("/", "/index.html"):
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
            try:
                body = self._read_json_body()
                if path == "/api/config":
                    self._send_json(app.update_assignment(body))
                elif path == "/api/quotas/refresh":
                    self._send_json(app.refresh_active_quotas())
                elif path == "/api/watched-repos":
                    self._send_json(app.add_watched_repo(body), status=201)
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
                if path.startswith("/api/watched-repos/"):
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
) -> ThreadingHTTPServer:
    dashboard_app = app or DashboardApp()
    return ThreadingHTTPServer((host, port), make_handler(dashboard_app))
