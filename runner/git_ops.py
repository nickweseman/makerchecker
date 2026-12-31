"""Isolated git workspace management for Maker and Checker clones."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .config import NO_WINDOW, get_home_dir, get_repos_dir, get_worktrees_dir
from .github_ops import find_gh_exe

_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[tuple[str, str], threading.RLock] = {}


def _repo_lock(repo: str, home: Path | None = None) -> threading.RLock:
    """Serialize git base-clone mutations (fetch/worktree add/remove) per (home, repo)."""
    key = (str((home or get_home_dir()).resolve()), repo.lower())
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _REPO_LOCKS[key] = lock
        return lock


def repo_clone_dir(repo: str, role: str = "maker", home: Path | None = None) -> Path:
    safe_name = repo.replace("/", "__")
    if role == "checker":
        safe_name = f"{safe_name}__checker"
    return get_repos_dir(home) / safe_name


def _git(args: list[str], cwd: Path, timeout: int = 120) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def _remove_tree(path: Path) -> None:
    """Best-effort delete; git marks object files read-only, which blocks deletion on Windows."""

    def _retry_writable(func, name, _exc) -> None:
        try:
            os.chmod(name, stat.S_IWRITE)
            func(name)
        except OSError:
            pass

    shutil.rmtree(path, onexc=_retry_writable)


def ensure_clone(repo: str, role: str = "maker", home: Path | None = None) -> Path:
    """Ensure an isolated clone exists under %USERPROFILE%\\makerchecker\\repos\\...

    Clones into a temp sibling, then renames into place, so the dashboard's background clone and the
    runner can never see (or work in) a half-finished clone.
    """
    target = repo_clone_dir(repo, role=role, home=home)
    if (target / ".git").exists():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".cloning-", dir=target.parent))
    try:
        work = tmp / "repo"
        proc = subprocess.run(
            [find_gh_exe(), "repo", "clone", repo, str(work)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh repo clone {repo} failed: {(proc.stderr or proc.stdout).strip()}")
        for attempt in range(5):
            if (target / ".git").exists():
                return target  # another process finished the same clone first
            try:
                if target.is_dir() and not any(target.iterdir()):
                    target.rmdir()
                work.rename(target)
                return target
            except OSError as exc:  # Windows: antivirus/indexer can briefly hold new files open
                if attempt == 4:
                    raise RuntimeError(f"Could not move new clone into {target}: {exc}") from exc
                time.sleep(0.5)
        return target
    finally:
        _remove_tree(tmp)


def get_dirty_files(cwd: Path) -> list[str]:
    out = _git(["status", "--porcelain"], cwd=cwd)
    return [line for line in out.splitlines() if line.strip()]


def item_worktree_dir(repo: str, issue_number: int, role: str, home: Path | None = None) -> Path:
    return get_worktrees_dir(home) / repo.replace("/", "__") / f"issue-{issue_number}-{role}"


def _ref_exists(ref: str, cwd: Path) -> bool:
    try:
        _git(["rev-parse", "--verify", "--quiet", ref], cwd=cwd)
        return True
    except RuntimeError:
        return False


def _prepare_base(repo: str, home: Path | None) -> Path:
    """Fetch the shared clone and make sure it holds no branch checked out (worktrees need them)."""
    base = ensure_clone(repo, role="maker", home=home)
    _git(["worktree", "prune"], cwd=base)
    _git(["fetch", "origin", "--prune"], cwd=base)
    _git(["checkout", "--detach"], cwd=base)  # no target: leaves files exactly as they are
    return base


def _unique_preserved_path(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}-preserved-{stamp}")
    n = 1
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.name}-preserved-{stamp}-{n}")
    return candidate


def prepare_maker_worktree(
    repo: str,
    default_branch: str,
    branch: str,
    issue_number: int,
    resume: bool,
    home: Path | None = None,
    keep_work: bool = False,
) -> tuple[Path, Path | None]:
    """Check out `branch` in this item's own maker worktree.

    resume: continue from the pushed branch when it exists; otherwise start from the default branch.
    A leftover worktree holding uncommitted or unpushed work is moved aside, never discarded.
    keep_work: the last session was cut off, so leave such a worktree as it is for the next one to continue.
    Returns (worktree, moved-aside path or None).
    """
    with _repo_lock(repo, home):
        base = _prepare_base(repo, home)
        path = item_worktree_dir(repo, issue_number, "maker", home)
        start = f"origin/{branch}" if resume and _ref_exists(f"origin/{branch}", base) else f"origin/{default_branch}"
        preserved: Path | None = None
        if (path / ".git").exists():
            unpushed = _git(["rev-list", "-n", "1", "HEAD", "--not", "--remotes"], cwd=path).strip()
            if get_dirty_files(path) or unpushed:
                if keep_work:
                    return path, None
                preserved = _unique_preserved_path(path)
                _git(["checkout", "--detach"], cwd=path)
                _git(["worktree", "move", str(path), str(preserved)], cwd=base)
        elif path.exists():
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
            else:
                preserved = _unique_preserved_path(path)
                path.rename(preserved)
        if (path / ".git").exists():
            _git(["checkout", "-B", branch, start], cwd=path)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            _git(["worktree", "add", "-B", branch, str(path), start], cwd=base)
        return path, preserved


def prepare_checker_checkout(
    repo: str,
    branch: str,
    issue_number: int,
    home: Path | None = None,
    head_sha: str = "",
) -> Path:
    """Prepare this item's own clean, detached Checker worktree at `head_sha` (or `origin/{branch}`)."""
    with _repo_lock(repo, home):
        base = _prepare_base(repo, home)
        target_ref = head_sha if (head_sha and _ref_exists(head_sha, base)) else f"origin/{branch}"
        path = item_worktree_dir(repo, issue_number, "checker", home)
        if not (path / ".git").exists():
            if path.exists():
                _remove_tree(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            _git(["worktree", "add", "--detach", str(path), target_ref], cwd=base)
            return path
        if get_dirty_files(path):
            # Checker should always start clean; discard its leftovers if any before starting
            _git(["reset", "--hard", "HEAD"], cwd=path)
            _git(["clean", "-fd"], cwd=path)
        _git(["checkout", "--detach", target_ref], cwd=path)
        return path


def cleanup_item_worktrees(repo: str, issue_number: int, branch: str, home: Path | None = None) -> list[str]:
    """Remove every worktree of a finished (merged) item, including moved-aside ones."""
    with _repo_lock(repo, home):
        parent = get_worktrees_dir(home) / repo.replace("/", "__")
        paths = sorted(parent.glob(f"issue-{issue_number}-*")) if parent.is_dir() else []
        if not paths:
            return []
        base = repo_clone_dir(repo, home=home)
        for path in paths:
            try:
                _git(["worktree", "remove", "--force", str(path)], cwd=base)
            except RuntimeError:
                pass
            if path.exists():
                _remove_tree(path)
        _git(["worktree", "prune"], cwd=base)
        if branch and _ref_exists(f"refs/heads/{branch}", base):
            _git(["branch", "-D", branch], cwd=base)
        return [p.name for p in paths]


def enforce_checker_readonly(cwd: Path) -> list[str]:
    """Check if Checker modified any files; if so, discard them and return the list of dirty paths."""
    dirty = get_dirty_files(cwd)
    if not dirty:
        return []
    _git(["reset", "--hard", "HEAD"], cwd=cwd)
    _git(["clean", "-fd"], cwd=cwd)
    return dirty


def detect_test_command(cwd: Path, configured: str = "") -> str:
    """Return configured test command, or auto-detect `npm test` from package.json."""
    if configured.strip():
        return configured.strip()
    pkg = cwd / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            if isinstance(data.get("scripts"), dict) and data["scripts"].get("test"):
                return "npm test"
        except Exception:
            pass
    return ""


def run_test_command(cwd: Path, command: str, timeout: int = 300) -> tuple[bool, str]:
    """Run the repo's verification command (used for fast-lane verification)."""
    proc = subprocess.run(
        command,
        cwd=str(cwd),
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
    )
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return (proc.returncode == 0), output
