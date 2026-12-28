"""Isolated git workspace management for Maker and Checker clones."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .config import NO_WINDOW, get_repos_dir
from .github_ops import find_gh_exe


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


def ensure_clone(repo: str, role: str = "maker", home: Path | None = None) -> Path:
    """Ensure an isolated clone exists under %USERPROFILE%\\makerchecker\\repos\\..."""
    target = repo_clone_dir(repo, role=role, home=home)
    if target.exists() and (target / ".git").exists():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [find_gh_exe(), "repo", "clone", repo, str(target)],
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
    return target


def get_dirty_files(cwd: Path) -> list[str]:
    out = _git(["status", "--porcelain"], cwd=cwd)
    return [line for line in out.splitlines() if line.strip()]


def prepare_maker_branch(
    repo: str,
    default_branch: str,
    branch: str,
    existing_pr: bool,
    home: Path | None = None,
) -> Path:
    """Prepare the Maker clone on `branch`. Raises RuntimeError on dirty clone (no cleanup guesses)."""
    cwd = ensure_clone(repo, role="maker", home=home)
    dirty = get_dirty_files(cwd)
    if dirty:
        raise RuntimeError(f"Dirty maker clone at {cwd}: {len(dirty)} modified/untracked file(s)")

    _git(["fetch", "origin", "--prune"], cwd=cwd)

    if existing_pr:
        # Checkout existing PR branch from origin
        _git(["checkout", "-B", branch, f"origin/{branch}"], cwd=cwd)
    else:
        # Fresh branch from latest default branch
        _git(["checkout", "-B", branch, f"origin/{default_branch}"], cwd=cwd)
    return cwd


def prepare_checker_checkout(
    repo: str,
    branch: str,
    home: Path | None = None,
) -> Path:
    """Prepare a separate, clean Checker checkout of the PR branch."""
    cwd = ensure_clone(repo, role="checker", home=home)
    dirty = get_dirty_files(cwd)
    if dirty:
        # Checker clone should always start clean; discard leftovers if any before starting
        _git(["reset", "--hard", "HEAD"], cwd=cwd)
        _git(["clean", "-fd"], cwd=cwd)

    _git(["fetch", "origin", "--prune"], cwd=cwd)
    _git(["checkout", "--detach", f"origin/{branch}"], cwd=cwd)
    return cwd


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
