"""Configuration, paths, atomic JSON I/O, single-instance lock, and audit logging."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SELF_REPO = "nickweseman/makerchecker"

VALID_AGENTS = (
    "claude",
    "agy:trumpernickel2@yahoo.com",
    "agy:controlman756@gmail.com",
    "agy:nick.weseman@gmail.com",
    "agy:hunt4332yes@gmail.com",
    "grok",
)

# Accounts added after agent_pool existed. Each joins an existing config's pool once; removing it later sticks.
POOL_MIGRATIONS = ("grok", "agy:hunt4332yes@gmail.com")

DEFAULT_GROK_MODEL = "grok-4.7"
# Included in the Grok Build Premium pool; third-party models bill at API list price and are forbidden.
INCLUDED_GROK_MODELS = (
    "grok-4.7",
    "grok-4.6",
    "grok-4.5",
    "composer-2.5",
)

VALID_MODES = ("persistent", "round_robin")

# Promo or subscription end dates; quota left after them is lost, so they can shorten the burn deadline
ACCOUNT_EXPIRES_ON: dict[str, str] = {
    "agy:trumpernickel2@yahoo.com": "2027-01-15",
    "agy:controlman756@gmail.com": "2027-03-14",
    "agy:hunt4332yes@gmail.com": "2027-02-28",
    "grok": "2027-01-13",
}

STATE_LABELS = {
    "needs-maker": ("1D76DB", "Ready for Maker agent to implement or fix"),
    "needs-checker": ("FBCA04", "Ready for Checker agent to independently verify"),
    "needs-nick": ("D93F0B", "Escalated to Nick for a decision"),
    "ci-blocked": ("BFDADC", "Blocked on CI capacity/evidence only (no blocking code defects); Muse may authorize extra rounds"),
    "parked": ("C5DEF5", "Set aside by Nick: no agent works on it, and the dashboard keeps listing it"),
    "approved": ("0E8A16", "Verified by Checker and eligible for auto-merge"),
    "fast-lane": ("5319E7", "Maker-only route: skip Checker and auto-merge if tests pass"),
}


# Items with one of these wait for a person or for CI, so no session starts on them
HOLD_LABELS = {"needs-nick", "ci-blocked", "parked"}

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def configure_windowless_stdio(log_filename: str, home: Path | None = None) -> None:
    """When launched via pythonw.exe (stdout/stderr are None), redirect to a log file."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir = (home or get_home_dir()) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stream = open(log_dir / log_filename, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def get_home_dir() -> Path:
    override = os.environ.get("MAKERCHECKER_HOME")
    if override:
        return Path(override)
    return Path.home() / "makerchecker"


def get_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_config_path(home: Path | None = None) -> Path:
    return (home or get_home_dir()) / "config.json"


def get_state_path(home: Path | None = None) -> Path:
    return (home or get_home_dir()) / "state.json"


def get_lock_path(home: Path | None = None) -> Path:
    return (home or get_home_dir()) / "runner.lock"


def get_log_path(home: Path | None = None) -> Path:
    return (home or get_home_dir()) / "logs" / "runner.jsonl"


def get_worktrees_dir(home: Path | None = None) -> Path:
    return (home or get_home_dir()) / "worktrees"


def get_repos_dir(home: Path | None = None) -> Path:
    return (home or get_home_dir()) / "repos"


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write JSON to path using temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, sort_keys=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(10):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:  # Windows: another process (dashboard/runner) has the file open to read
                if attempt == 9:
                    raise
                time.sleep(0.05)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    for attempt in range(10):
        try:
            with path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except PermissionError:  # Windows: another process may be replacing the file atomically
            if attempt == 9:
                raise
            time.sleep(0.05)
    return default


def is_agy_agent(agent: str) -> bool:
    return agent.startswith("agy:")


def agent_family(agent: str) -> str:
    """Return the model family ('claude', 'agy', 'grok') for cross-family pairing and warnings."""
    if is_agy_agent(agent):
        return "agy"
    if agent == "claude":
        return "claude"
    if agent == "grok":
        return "grok"
    return agent.split(":", 1)[0]


def agy_email(agent: str) -> str:
    if not is_agy_agent(agent):
        raise ValueError(f"Not an agy agent: {agent}")
    return agent.split(":", 1)[1]


@dataclass
class WatchedRepo:
    repo: str
    added_at: str = ""
    confirmed_preexisting: list[int] = field(default_factory=list)
    test_command: str = ""

    @classmethod
    def from_raw(cls, raw: Any) -> "WatchedRepo":
        if isinstance(raw, str):
            return cls(repo=raw.strip())
        if isinstance(raw, dict):
            return cls(
                repo=str(raw.get("repo", "")).strip(),
                added_at=str(raw.get("added_at", "")).strip(),
                confirmed_preexisting=[int(x) for x in raw.get("confirmed_preexisting", [])],
                test_command=str(raw.get("test_command", "")).strip(),
            )
        raise ValueError(f"Invalid watched_repos entry: {raw!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "added_at": self.added_at,
            "confirmed_preexisting": list(self.confirmed_preexisting),
            "test_command": self.test_command,
        }


@dataclass
class RunnerConfig:
    maker: str = "claude"
    checker: str = "agy:controlman756@gmail.com"
    mode: str = "persistent"
    watched_repos: list[WatchedRepo] = field(default_factory=list)
    poll_interval_seconds: int = 180
    maker_timeout_seconds: int = 3600
    checker_timeout_seconds: int = 1800
    reassign_requests: dict[str, dict[str, str]] = field(default_factory=dict)
    extra_round_grants: dict[str, dict[str, Any]] = field(default_factory=dict)
    max_slots: int = 3
    # Accounts a new item may be assigned to, besides the dashboard's pair; the most urgent quota goes first
    agent_pool: list[str] = field(default_factory=lambda: list(VALID_AGENTS))
    max_ci_fix_rounds: int = 5
    quota_refresh_minutes: int = 60  # scheduled refresh of every account; 0 turns it off
    quota_refresh_requested_at: str = ""  # set by the dashboard's Refresh All button
    burn_warning_pct_per_hour: float = 2.0  # above this, quota will probably expire unused
    grok_model: str = DEFAULT_GROK_MODEL
    pool_migrated_agents: list[str] = field(default_factory=lambda: list(POOL_MIGRATIONS))
    max_open_prs_per_repo: int = 1  # a new issue waits while this many are unfinished in its repo; 0 = no limit
    second_opinion: bool = True  # another agent looks at each escalation before Nick is emailed

    def validate(self) -> list[str]:
        errors: list[str] = []
        if self.maker not in VALID_AGENTS:
            errors.append(f"Invalid maker '{self.maker}'. Must be one of: {', '.join(VALID_AGENTS)}")
        if self.checker not in VALID_AGENTS:
            errors.append(f"Invalid checker '{self.checker}'. Must be one of: {', '.join(VALID_AGENTS)}")
        if self.maker == self.checker:
            errors.append(f"Maker and checker cannot be identical ('{self.maker}')")
        if self.mode not in VALID_MODES:
            errors.append(f"Invalid mode '{self.mode}'. Must be one of: {', '.join(VALID_MODES)}")
        for wr in self.watched_repos:
            if not wr.repo or "/" not in wr.repo:
                errors.append(f"Invalid watched repo slug: '{wr.repo}'")
            elif wr.repo.lower() == SELF_REPO.lower():
                errors.append(f"Watched repo '{wr.repo}' is excluded (system repo cannot modify itself)")
        if self.poll_interval_seconds < 10:
            errors.append("poll_interval_seconds must be >= 10")
        if self.maker_timeout_seconds < 30:
            errors.append("maker_timeout_seconds must be >= 30")
        if self.checker_timeout_seconds < 30:
            errors.append("checker_timeout_seconds must be >= 30")
        if not 1 <= self.max_slots <= 10:
            errors.append("max_slots must be between 1 and 10")
        for agent in self.agent_pool:
            if agent not in VALID_AGENTS:
                errors.append(f"Invalid agent_pool entry '{agent}'. Must be one of: {', '.join(VALID_AGENTS)}")
        if self.max_ci_fix_rounds < 1:
            errors.append("max_ci_fix_rounds must be >= 1")
        if self.quota_refresh_minutes != 0 and self.quota_refresh_minutes < 15:
            errors.append("quota_refresh_minutes must be 0 (off) or >= 15")
        if not self.burn_warning_pct_per_hour > 0:
            errors.append("burn_warning_pct_per_hour must be > 0")
        if self.max_open_prs_per_repo < 0:
            errors.append("max_open_prs_per_repo must be >= 0")
        if self.grok_model not in INCLUDED_GROK_MODELS:
            errors.append(
                f"Invalid grok_model '{self.grok_model}'. Must be an included model: {', '.join(INCLUDED_GROK_MODELS)}"
            )
        return errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "maker": self.maker,
            "checker": self.checker,
            "mode": self.mode,
            "watched_repos": [w.to_dict() for w in self.watched_repos],
            "poll_interval_seconds": self.poll_interval_seconds,
            "maker_timeout_seconds": self.maker_timeout_seconds,
            "checker_timeout_seconds": self.checker_timeout_seconds,
            "reassign_requests": self.reassign_requests,
            "extra_round_grants": self.extra_round_grants,
            "max_slots": self.max_slots,
            "agent_pool": list(self.agent_pool),
            "max_ci_fix_rounds": self.max_ci_fix_rounds,
            "quota_refresh_minutes": self.quota_refresh_minutes,
            "quota_refresh_requested_at": self.quota_refresh_requested_at,
            "burn_warning_pct_per_hour": self.burn_warning_pct_per_hour,
            "grok_model": self.grok_model,
            "pool_migrated_agents": list(self.pool_migrated_agents),
            "max_open_prs_per_repo": self.max_open_prs_per_repo,
            "second_opinion": self.second_opinion,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RunnerConfig":
        watched = [WatchedRepo.from_raw(x) for x in data.get("watched_repos", [])]
        return cls(
            maker=str(data.get("maker", "claude")),
            checker=str(data.get("checker", "agy:controlman756@gmail.com")),
            mode=str(data.get("mode", "persistent")),
            watched_repos=watched,
            poll_interval_seconds=int(data.get("poll_interval_seconds", 180)),
            maker_timeout_seconds=int(data.get("maker_timeout_seconds", 3600)),
            checker_timeout_seconds=int(data.get("checker_timeout_seconds", 1800)),
            reassign_requests=dict(data.get("reassign_requests", {})),
            extra_round_grants=dict(data.get("extra_round_grants", {})),
            max_slots=int(data.get("max_slots", 3)),
            agent_pool=[str(a) for a in data.get("agent_pool", VALID_AGENTS)],
            max_ci_fix_rounds=int(data.get("max_ci_fix_rounds", 5)),
            quota_refresh_minutes=int(data.get("quota_refresh_minutes", 60)),
            quota_refresh_requested_at=str(data.get("quota_refresh_requested_at") or ""),
            burn_warning_pct_per_hour=float(data.get("burn_warning_pct_per_hour", 2.0)),
            grok_model=str(data.get("grok_model") or DEFAULT_GROK_MODEL),
            pool_migrated_agents=[str(a) for a in data.get("pool_migrated_agents", [])],
            max_open_prs_per_repo=int(data.get("max_open_prs_per_repo", 1)),
            second_opinion=bool(data.get("second_opinion", True)),
        )


def load_config(home: Path | None = None) -> RunnerConfig:
    path = get_config_path(home)
    raw = read_json(path)
    if raw is None:
        return RunnerConfig()
    cfg = RunnerConfig.from_dict(raw)
    migrated = False
    for agent in POOL_MIGRATIONS:
        if agent in cfg.pool_migrated_agents:
            continue
        if agent not in cfg.agent_pool:
            cfg.agent_pool.append(agent)
        cfg.pool_migrated_agents.append(agent)
        migrated = True
    errors = cfg.validate()
    if errors:
        raise ValueError("Invalid config.json: " + "; ".join(errors))
    if migrated:
        atomic_write_json(path, cfg.to_dict())
    return cfg


def init_default_config(home: Path | None = None, overwrite: bool = False) -> Path:
    path = get_config_path(home)
    if path.exists() and not overwrite:
        return path
    cfg = RunnerConfig()
    atomic_write_json(path, cfg.to_dict())
    return path


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def terminate_pid(pid: int, wait_seconds: float = 3.0) -> None:
    """Terminate an existing local process by PID and wait briefly for it to exit."""
    if pid <= 0 or pid == os.getpid() or not is_pid_alive(pid):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                creationflags=NO_WINDOW,
            )
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline and is_pid_alive(pid):
        time.sleep(0.1)
    if is_pid_alive(pid) and os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            creationflags=NO_WINDOW,
        )
        time.sleep(0.2)


class RunnerLock:
    """PID-based single-instance lock file with stale-lock cleanup."""

    def __init__(self, home: Path | None = None, replace: bool = False):
        self.path = get_lock_path(home)
        self.replace = replace
        self._acquired = False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            existing = read_json(self.path, default={})
            old_pid = int(existing.get("pid", 0)) if isinstance(existing, dict) else 0
            if old_pid and old_pid != os.getpid() and is_pid_alive(old_pid):
                if self.replace:
                    terminate_pid(old_pid)
                else:
                    raise RuntimeError(f"Another runner instance is already running (PID {old_pid})")
        atomic_write_json(self.path, {"pid": os.getpid(), "started_at": utc_now_iso()})
        self._acquired = True

    def release(self) -> None:
        if self._acquired:
            try:
                existing = read_json(self.path, default={})
                if isinstance(existing, dict) and existing.get("pid") == os.getpid():
                    self.path.unlink(missing_ok=True)
            except OSError:
                pass
            self._acquired = False

    def __enter__(self) -> "RunnerLock":
        self.acquire()
        return self

    def __exit__(self, *args: Any) -> None:
        self.release()


class AuditLogger:
    """Append-only JSONL audit logger that also maintains an in-memory tail for state.json."""

    def __init__(self, home: Path | None = None, max_tail: int = 200):
        self.path = get_log_path(home)
        self.max_tail = max_tail
        self.tail: list[dict[str, Any]] = []

    def load_existing_tail(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        lines: list[dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    lines.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        self.tail = lines[-self.max_tail :]
        return list(self.tail)

    def log(self, event: str, message: str, **fields: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ts": utc_now_iso(),
            "event": event,
            "message": message,
        }
        if fields:
            entry["data"] = fields
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.tail.append(entry)
        if len(self.tail) > self.max_tail:
            self.tail = self.tail[-self.max_tail :]
        return entry
