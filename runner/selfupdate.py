"""Pull newer runner code and restart through Task Scheduler. The loop decides when it is safe."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

from .config import NO_WINDOW, get_repo_root

TASK_NAME = "MakerChecker-Runner"
BRANCH = "master"
IMPORT_CHECK = "import runner.__main__, dashboard.__main__"


class UpdateSkipped(Exception):
    """Newer code exists or could not be looked for, and the runner stays as it is. The text says why."""


def _run(args: list[str], cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
            stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateSkipped(f"{args[0]} {args[1]} failed: {exc}") from None


def start_task() -> None:
    """Start a second runner. It is started with --replace, so it ends this one.

    Task Scheduler, not a child process: it gives the new runner a fresh user environment. This
    process has already removed the email token from its own.
    """
    proc = _run(["schtasks", "/run", "/tn", TASK_NAME], get_repo_root())
    if proc.returncode:
        raise UpdateSkipped(f"could not start the {TASK_NAME} task: {(proc.stderr or proc.stdout).strip()}")


class Updater:
    def __init__(self, root: Path | None = None, start: Callable[[], None] = start_task):
        self.root = root or get_repo_root()
        self._start = start
        self._target = ""
        self._failed = ""  # a commit that did not work; not tried again until master moves
        try:
            self.running = self._git("rev-parse", "HEAD")
        except UpdateSkipped:
            self.running = ""

    def _git(self, *args: str) -> str:
        proc = _run(["git", *args], self.root)
        if proc.returncode:
            raise UpdateSkipped(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()}")
        return proc.stdout.strip()

    def _is_ancestor(self, older: str, newer: str) -> bool:
        return _run(["git", "merge-base", "--is-ancestor", older, newer], self.root).returncode == 0

    def prepare(self) -> str:
        """Bring the checkout to origin/master. Returns the new commit, or "" if there is nothing newer."""
        if not self.running:
            return ""
        self._git("fetch", "--quiet", "origin", BRANCH)
        target = self._git("rev-parse", f"origin/{BRANCH}")
        if target in (self.running, self._failed) or self._is_ancestor(target, self.running):
            return ""
        if not self._is_ancestor(self.running, target):
            raise UpdateSkipped(f"origin/{BRANCH} no longer contains the running commit")
        branch = self._git("rev-parse", "--abbrev-ref", "HEAD")
        if branch != BRANCH:
            raise UpdateSkipped(f"the runner's folder is on branch {branch}, not {BRANCH}")
        if self._git("status", "--porcelain", "--untracked-files=no"):
            raise UpdateSkipped("the runner's folder has uncommitted changes")
        before = self._git("rev-parse", "HEAD")
        self._git("merge", "--ff-only", "--quiet", target)
        if self._git("rev-parse", "HEAD") != target:
            raise UpdateSkipped(f"the runner's folder has commits that are not on origin/{BRANCH}")
        check = _run([sys.executable, "-c", IMPORT_CHECK], self.root)
        if check.returncode:
            if before != target:
                try:
                    self._git("reset", "--hard", "--quiet", before)
                except UpdateSkipped:
                    pass
            self._failed = target
            last = (check.stderr.strip().splitlines() or ["no output"])[-1]
            raise UpdateSkipped(f"commit {target[:7]} does not load, so it was not started: {last}")
        self._target = target
        return target

    def restart(self) -> None:
        try:
            self._start()
        except UpdateSkipped:
            self._failed = self._target
            raise

    def restart_failed(self) -> None:
        self._failed = self._target
