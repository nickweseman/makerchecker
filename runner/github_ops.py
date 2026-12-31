"""GitHub CLI (`gh`) operations for labels, issues, PRs, comments, and squash merges."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import NO_WINDOW, STATE_LABELS


def find_gh_exe() -> str:
    """Resolve gh executable (handles Windows .cmd shims and standard install paths)."""
    for name in ("gh", "gh.exe", "gh.cmd"):
        found = shutil.which(name)
        if found:
            return found
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = [
        local_app / "Programs" / "GitHub CLI" / "gh.exe",
        Path(r"C:\Program Files\GitHub CLI\gh.exe"),
        Path(r"C:\Program Files (x86)\GitHub CLI\gh.exe"),
    ]
    winget_pkgs = local_app / "Microsoft" / "WinGet" / "Packages"
    if winget_pkgs.is_dir():
        candidates.extend(winget_pkgs.glob("GitHub.cli*/bin/gh.exe"))
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return "gh"


@dataclass
class QueueItem:
    repo: str
    kind: str  # "issue" or "pr"
    number: int
    title: str
    body: str
    labels: list[str]
    action_label: str  # "needs-maker", "needs-checker", "approved"
    labeled_at: str  # ISO-8601 timestamp for FIFO ordering
    head_branch: str = ""
    linked_issue: int | None = None


class GitHubClient:
    """Thin wrapper around the `gh` CLI (uses Nick's authenticated gh session)."""

    def _run(self, args: list[str], timeout: int = 30, input_text: str = "") -> str:
        proc = subprocess.run(
            [find_gh_exe(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            input=input_text,
            creationflags=NO_WINDOW,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh {' '.join(args[:4])} failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
        return proc.stdout

    def ensure_labels(self, repo: str) -> list[str]:
        """Auto-create missing state labels (in parallel). Returns list of created labels."""
        raw = self._run(["label", "list", "--repo", repo, "--limit", "100", "--json", "name"])
        existing = {item["name"].lower() for item in json.loads(raw or "[]")}
        missing = [name for name in STATE_LABELS if name.lower() not in existing]
        if not missing:
            return []

        def create(name: str) -> None:
            color, desc = STATE_LABELS[name]
            # --force: no error if the dashboard and runner create the same label at the same moment
            self._run(["label", "create", name, "--repo", repo, "--color", color, "--description", desc, "--force"])

        with ThreadPoolExecutor(max_workers=len(missing)) as pool:
            list(pool.map(create, missing))
        return missing

    def get_default_branch(self, repo: str) -> str:
        raw = self._run(["repo", "view", repo, "--json", "defaultBranchRef"])
        data = json.loads(raw)
        return str(data["defaultBranchRef"]["name"])

    def get_label_applied_time(self, repo: str, number: int, label_name: str, fallback: str) -> str:
        """Return ISO timestamp when `label_name` was most recently applied to issue/PR `number`."""
        try:
            raw = self._run(
                [
                    "api",
                    f"repos/{repo}/issues/{number}/events?per_page=100",
                ]
            )
            events = json.loads(raw or "[]")
            matched = [
                e.get("created_at", "")
                for e in events
                if e.get("event") == "labeled"
                and (e.get("label") or {}).get("name") == label_name
                and e.get("created_at")
            ]
            if matched:
                return str(matched[-1])
        except Exception:
            pass
        return fallback

    def list_actionable_items(self, repo: str) -> list[QueueItem]:
        """List open issues and PRs carrying actionable state labels (never `needs-nick`)."""
        items: list[QueueItem] = []

        # 1. Open PRs with approved / needs-checker / needs-maker
        pr_raw = self._run(
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--limit",
                "50",
                "--json",
                "number,title,body,labels,headRefName,updatedAt",
            ]
        )
        for pr in json.loads(pr_raw or "[]"):
            labels = [lbl["name"] for lbl in pr.get("labels", [])]
            if "needs-nick" in labels or "ci-blocked" in labels:
                continue
            action = next((l for l in ("approved", "needs-checker", "needs-maker") if l in labels), None)
            if not action:
                continue
            ts = self.get_label_applied_time(repo, int(pr["number"]), action, str(pr.get("updatedAt", "")))
            items.append(
                QueueItem(
                    repo=repo,
                    kind="pr",
                    number=int(pr["number"]),
                    title=str(pr.get("title", "")),
                    body=str(pr.get("body", "")),
                    labels=labels,
                    action_label=action,
                    labeled_at=ts,
                    head_branch=str(pr.get("headRefName", "")),
                )
            )

        # 2. Open issues with needs-maker
        issue_raw = self._run(
            [
                "issue",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--label",
                "needs-maker",
                "--limit",
                "50",
                "--json",
                "number,title,body,labels,updatedAt",
            ]
        )
        for iss in json.loads(issue_raw or "[]"):
            labels = [lbl["name"] for lbl in iss.get("labels", [])]
            if "needs-nick" in labels or "ci-blocked" in labels:
                continue
            ts = self.get_label_applied_time(repo, int(iss["number"]), "needs-maker", str(iss.get("updatedAt", "")))
            items.append(
                QueueItem(
                    repo=repo,
                    kind="issue",
                    number=int(iss["number"]),
                    title=str(iss.get("title", "")),
                    body=str(iss.get("body", "")),
                    labels=labels,
                    action_label="needs-maker",
                    labeled_at=ts,
                )
            )

        return items

    def list_needs_nick(self, repo: str) -> list[dict[str, Any]]:
        """Open issues and PRs labeled `needs-nick` (up to 100)."""
        raw = self._run(
            ["api", "-X", "GET", f"repos/{repo}/issues", "-f", "labels=needs-nick", "-f", "state=open", "-f", "per_page=100"]
        )
        return [
            {
                "number": int(it["number"]),
                "kind": "pr" if it.get("pull_request") else "issue",
                "title": str(it.get("title") or ""),
                "url": str(it["html_url"]),
            }
            for it in json.loads(raw or "[]")
        ]

    def last_labeled_at(self, repo: str, number: int, label_name: str) -> str:
        """When the label was last put on, or "" if no such event. Unlike `get_label_applied_time`
        it reads every page and raises on failure, so the answer can identify one labeling."""
        latest, page = "", 1
        while True:
            events = json.loads(
                self._run(
                    ["api", "-X", "GET", f"repos/{repo}/issues/{number}/events", "-f", "per_page=100", "-f", f"page={page}"]
                )
                or "[]"
            )
            for e in events:
                if e.get("event") == "labeled" and (e.get("label") or {}).get("name") == label_name:
                    latest = max(latest, str(e.get("created_at") or ""))
            if len(events) < 100:
                return latest
            page += 1

    def get_comments(self, repo: str, kind: str, number: int) -> list[dict[str, Any]]:
        """Comments, oldest first, each with `body` and `createdAt`."""
        cmd = "pr" if kind == "pr" else "issue"
        return list(json.loads(self._run([cmd, "view", str(number), "--repo", repo, "--json", "comments"]))["comments"])

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        raw = self._run(
            ["issue", "view", str(number), "--repo", repo, "--json", "number,title,body,labels,state,comments"]
        )
        return json.loads(raw)

    def get_pr(self, repo: str, number: int) -> dict[str, Any]:
        raw = self._run(
            [
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "number,title,body,labels,state,headRefName,headRefOid,mergeable,mergeStateStatus,comments",
            ]
        )
        return json.loads(raw)

    def find_open_pr_for_branch(self, repo: str, branch: str) -> dict[str, Any] | None:
        raw = self._run(
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--head",
                branch,
                "--json",
                "number,title,body,labels,headRefName,headRefOid,mergeable",
            ]
        )
        prs = json.loads(raw or "[]")
        return prs[0] if prs else None

    def add_label(self, repo: str, kind: str, number: int, label: str) -> None:
        cmd = "pr" if kind == "pr" else "issue"
        self._run([cmd, "edit", str(number), "--repo", repo, "--add-label", label])

    def remove_label(self, repo: str, kind: str, number: int, label: str) -> None:
        cmd = "pr" if kind == "pr" else "issue"
        self._run([cmd, "edit", str(number), "--repo", repo, "--remove-label", label])

    def flip_label(self, repo: str, kind: str, number: int, remove_lbl: str, add_lbl: str) -> None:
        cmd = "pr" if kind == "pr" else "issue"
        self._run([cmd, "edit", str(number), "--repo", repo, "--remove-label", remove_lbl, "--add-label", add_lbl])

    def close_item(self, repo: str, kind: str, number: int) -> None:
        cmd = "pr" if kind == "pr" else "issue"
        self._run([cmd, "close", str(number), "--repo", repo])

    def comment(self, repo: str, kind: str, number: int, body: str) -> None:
        cmd = "pr" if kind == "pr" else "issue"
        # stdin, not argv: CI log excerpts can hold characters the Windows gh.cmd shim would interpret
        self._run([cmd, "comment", str(number), "--repo", repo, "--body-file", "-"], input_text=body)

    def create_issue(self, repo: str, title: str, body: str, labels: list[str] | None = None) -> dict[str, Any]:
        args = ["issue", "create", "--repo", repo, "--title", title, "--body-file", "-"]
        for lbl in labels or []:
            lbl = lbl.strip()
            if lbl:
                args.extend(["--label", lbl])
        out = self._run(args, input_text=body).strip()
        url = out.splitlines()[-1].strip() if out else ""
        number: int | None = None
        if "/issues/" in url:
            tail = url.rsplit("/issues/", 1)[-1].strip("/")
            if tail.isdigit():
                number = int(tail)
        return {
            "repo": repo,
            "number": number,
            "url": url,
            "title": title,
            "labels": list(labels or []),
        }

    # --- GitHub Actions (CI watcher) ---

    def get_branch_sha(self, repo: str, branch: str) -> str | None:
        """Current head commit of a branch, or None if the branch does not exist."""
        try:
            raw = self._run(["api", f"repos/{repo}/git/ref/heads/{branch}"])
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        return str(json.loads(raw)["object"]["sha"])

    def get_run(self, repo: str, run_id: int) -> dict[str, Any] | None:
        """One workflow run, or None if the id does not exist in this repo."""
        try:
            return json.loads(self._run(["api", f"repos/{repo}/actions/runs/{run_id}"]))
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise

    def list_runs_for_sha(self, repo: str, sha: str) -> list[dict[str, Any]]:
        """Workflow runs for a full commit SHA, newest first."""
        raw = self._run(["api", f"repos/{repo}/actions/runs?head_sha={sha}"])
        return list(json.loads(raw or "{}").get("workflow_runs") or [])

    def get_run_jobs(self, repo: str, run_id: int) -> list[dict[str, Any]]:
        """Jobs of the run's latest attempt."""
        raw = self._run(["api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"])
        return list(json.loads(raw or "{}").get("jobs") or [])

    def get_job_annotations(self, repo: str, job_id: int) -> list[str]:
        raw = self._run(["api", f"repos/{repo}/check-runs/{job_id}/annotations"])
        return [str(a.get("message") or "") for a in json.loads(raw or "[]")]

    def get_job_log(self, repo: str, job_id: int) -> str:
        path = f"repos/{repo}/actions/jobs/{job_id}/logs"
        try:
            # gh refuses to print logs holding colour codes without this flag; older gh lacks the flag
            return self._run(["api", "--allow-escape-sequences", path], timeout=60)
        except RuntimeError as exc:
            if "unknown flag" not in str(exc):
                raise
            return self._run(["api", path], timeout=60)

    def rerun_failed_jobs(self, repo: str, run_id: int) -> None:
        self._run(["run", "rerun", str(run_id), "--repo", repo, "--failed"])

    # --- merge gate ---

    def list_check_runs(self, repo: str, sha: str) -> list[dict[str, Any]]:
        """Every check run on a commit (Actions jobs and other apps), newest attempt of each."""
        runs: list[dict[str, Any]] = []
        page = 1
        while True:
            raw = self._run([
                "api", "-X", "GET", f"repos/{repo}/commits/{sha}/check-runs",
                "-f", "filter=latest", "-f", "per_page=100", "-f", f"page={page}",
            ])
            batch = list(json.loads(raw).get("check_runs") or [])
            runs += batch
            if len(batch) < 100:
                return runs
            page += 1

    def has_active_workflows(self, repo: str) -> bool:
        raw = self._run(["api", f"repos/{repo}/actions/workflows?per_page=100"])
        return any(w.get("state") == "active" for w in json.loads(raw).get("workflows") or [])

    def squash_merge(self, repo: str, pr_number: int, head_sha: str = "") -> None:
        """Merge; with `head_sha`, GitHub refuses if the branch has moved past the commit we checked."""
        pin = ["--match-head-commit", head_sha] if head_sha else []
        self._run(["pr", "merge", str(pr_number), "--repo", repo, "--squash", "--delete-branch", *pin])
