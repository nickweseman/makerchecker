"""GitHub Actions run inspection for the runner-side CI watcher (no agent session involved)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

MAX_CAPACITY_RERUNS = 3
MAX_EXCERPTS = 3
LOG_CONTEXT_LINES = 40
LOG_EXCERPT_CHARS = 3500

_OK_CONCLUSIONS = {"success", "skipped", "neutral"}
_FAILED_STEP_CONCLUSIONS = {"failure", "timed_out"}
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_LOG_TS_RE = re.compile(r"^\ufeff?\d{4}-\d{2}-\d{2}T[\d:.]+Z ?")


@dataclass
class JobProblem:
    """One job that did not pass.

    kind: "real" (code/test failure), "capacity" (GitHub never gave it a machine),
    "superseded" (cancelled in favour of a newer run), or "other" (needs a human).
    """

    kind: str
    job_id: int
    name: str
    url: str = ""
    step: str = ""
    detail: str = ""


@dataclass
class RunReport:
    run_id: int
    name: str
    url: str
    attempt: int
    workflow_id: int
    outcome: str  # "pending", "green", "real", "capacity", "superseded", "other"
    problems: list[JobProblem] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {"id": self.run_id, "name": self.name, "url": self.url, "attempt": self.attempt, "outcome": self.outcome}


def classify_job(job: dict[str, Any], annotations: list[str]) -> JobProblem | None:
    """Classify one completed job; None when it passed or was skipped."""
    conclusion = str(job.get("conclusion") or "")
    if conclusion in _OK_CONCLUSIONS:
        return None
    steps = job.get("steps") or []
    failed = [s for s in steps if s.get("conclusion") in _FAILED_STEP_CONCLUSIONS]
    note = "; ".join(annotations)
    problem = JobProblem(
        kind="other",
        job_id=int(job.get("id") or 0),
        name=str(job.get("name") or "job"),
        url=str(job.get("html_url") or ""),
        detail=note or f"job concluded '{conclusion}'",
    )
    if failed:
        problem.kind = "real"
        problem.step = ", ".join(str(s.get("name")) for s in failed)
    elif steps and (conclusion == "timed_out" or "maximum execution time" in note):
        problem.kind = "real"
        problem.step = next((str(s.get("name")) for s in steps if s.get("conclusion") == "cancelled"), "(job time limit)")
    elif not steps and "not acquired by Runner" in note:
        problem.kind = "capacity"
    elif not steps and conclusion == "cancelled" and not annotations:
        # A partial re-run carries a never-started job forward without its original annotation
        problem.kind = "capacity"
        problem.detail = "job was cancelled before it started (no steps ran)"
    elif not steps and "higher priority waiting request" in note:
        problem.kind = "superseded"
    return problem


def inspect_run(gh: Any, repo: str, run: dict[str, Any]) -> RunReport:
    """Reduce a workflow run to one outcome. Run-level success decides 'required': GitHub already
    ignores continue-on-error and skipped jobs there."""
    report = RunReport(
        run_id=int(run["id"]),
        name=str(run.get("name") or "workflow"),
        url=str(run.get("html_url") or ""),
        attempt=int(run.get("run_attempt") or 1),
        workflow_id=int(run.get("workflow_id") or 0),
        outcome="pending",
    )
    if run.get("status") != "completed":
        return report
    conclusion = str(run.get("conclusion") or "")
    if conclusion in _OK_CONCLUSIONS:
        report.outcome = "green"
        return report

    for job in gh.get_run_jobs(repo, report.run_id):
        if str(job.get("conclusion") or "") in _OK_CONCLUSIONS:
            continue
        has_failed_step = any(s.get("conclusion") in _FAILED_STEP_CONCLUSIONS for s in job.get("steps") or [])
        notes = [] if has_failed_step else gh.get_job_annotations(repo, int(job["id"]))
        problem = classify_job(job, notes)
        if problem:
            report.problems.append(problem)

    if not report.problems:
        # startup_failure = GitHub rejected the workflow file, which the maker can fix
        kind = "real" if conclusion == "startup_failure" else "other"
        report.problems.append(
            JobProblem(kind, 0, report.name, report.url, "(workflow did not start)" if kind == "real" else "",
                       f"run concluded '{conclusion}' with no failing job")
        )
    kinds = {p.kind for p in report.problems}
    report.outcome = next(k for k in ("real", "other", "superseded", "capacity") if k in kinds)
    return report


def _actions_run_id(check: dict[str, Any]) -> int:
    """The workflow run behind a GitHub Actions check run, or 0 for checks of other apps."""
    if (check.get("app") or {}).get("slug") != "github-actions":
        return 0
    m = re.search(r"/actions/runs/(\d+)", str(check.get("details_url") or check.get("html_url") or ""))
    return int(m.group(1)) if m else 0


@dataclass
class GateResult:
    """What the check runs on a PR head say about merging it."""

    outcome: str  # "none", "pending", "green", "real", "capacity", "superseded", "other"
    detail: str
    reports: list[RunReport] = field(default_factory=list)  # runs that are not green


def evaluate_checks(gh: Any, repo: str, sha: str) -> GateResult:
    """Every check run on the commit must have ended in success, neutral or skipped.

    Jobs of a workflow run that a newer run of the same workflow and event replaced are ignored.
    """
    checks = gh.list_check_runs(repo, sha)
    if not checks:
        return GateResult("none", "no check runs on this commit")

    replaced: set[int] = set()
    replacing_pending = False
    if any(_actions_run_id(c) and c.get("conclusion") not in _OK_CONCLUSIONS for c in checks):
        newest: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
        replaced_keys: set[tuple[Any, Any, Any]] = set()
        for run in sorted(gh.list_runs_for_sha(repo, sha), key=lambda r: -int(r["id"])):
            key = (run.get("workflow_id"), run.get("event"), run.get("head_branch"))
            if newest.setdefault(key, run) is not run:
                replaced.add(int(run["id"]))
                replaced_keys.add(key)
        replacing_pending = any(newest[k].get("status") != "completed" for k in replaced_keys)
    checks = [c for c in checks if _actions_run_id(c) not in replaced]
    if replaced and (not checks or replacing_pending):
        return GateResult("pending", "waiting for replacement CI run")

    def names(some: list[dict[str, Any]]) -> str:
        return ", ".join(sorted({f"{c.get('name')} ({c.get('conclusion') or c.get('status')})" for c in some}))

    waiting = [c for c in checks if c.get("status") != "completed"]
    if waiting:
        return GateResult("pending", names(waiting))
    bad = [c for c in checks if c.get("conclusion") not in _OK_CONCLUSIONS]
    if not bad:
        return GateResult("green", f"{len(checks)} check run(s) passed")

    reports: list[RunReport] = []
    for run_id in sorted({_actions_run_id(c) for c in bad} - {0}):
        run = gh.get_run(repo, run_id)
        report = inspect_run(gh, repo, run) if run else None
        if report and report.outcome == "pending":
            return GateResult("pending", f"{report.name} (still finishing)")
        if report and report.outcome != "green":
            reports.append(report)
            continue
        # The run passes only because this job is continue-on-error. The gate still wants every check to pass
        mine = [c for c in bad if _actions_run_id(c) == run_id]
        problems = [JobProblem("real", int(c["id"]), str(c.get("name")), str(c.get("html_url") or ""),
                               "(see log)", f"concluded '{c.get('conclusion')}'") for c in mine]
        reports.append(RunReport(run_id, report.name if report else "workflow", report.url if report else "",
                                 report.attempt if report else 1, 0, "real", problems))
    for c in bad:
        if _actions_run_id(c):
            continue
        output = c.get("output") or {}
        detail = " ".join(f"{output.get('title') or ''} {output.get('summary') or ''}".split())[:500]
        kind = "real" if c.get("conclusion") in _FAILED_STEP_CONCLUSIONS else "other"
        url = str(c.get("details_url") or c.get("html_url") or "")
        app = str((c.get("app") or {}).get("name") or "check")
        # job_id 0: this app's log is not on GitHub, only behind the link
        reports.append(RunReport(0, app, url, 1, 0, kind, [
            JobProblem(kind, 0, str(c.get("name")), url, "", detail or f"concluded '{c.get('conclusion')}'")]))
    kinds = {r.outcome for r in reports}
    return GateResult(next(k for k in ("real", "other", "superseded", "capacity") if k in kinds), names(bad), reports)


def log_excerpt(raw_log: str) -> str:
    """The lines leading up to the last failing command (GitHub marks each failure with ##[error])."""
    lines = [_LOG_TS_RE.sub("", _ANSI_RE.sub("", line)).rstrip() for line in raw_log.splitlines()]
    errors = [i for i, line in enumerate(lines) if line.startswith("##[error]")]
    end = errors[-1] + 1 if errors else len(lines)
    excerpt = "\n".join(lines[max(0, end - LOG_CONTEXT_LINES) : end])
    return excerpt[-LOG_EXCERPT_CHARS:].replace("~~~~", "~ ~ ~ ~")


def describe_failures(gh: Any, repo: str, reports: list[RunReport]) -> str:
    """Markdown naming each failing job and step, with log excerpts for the first few."""
    parts: list[str] = []
    for report in reports:
        for p in report.problems:
            line = f"- **{report.name} / {p.name}** (run {report.run_id}, attempt {report.attempt})"
            if p.step:
                line += f", failing step: **{p.step}**"
            if p.kind != "real" or not p.step:
                line += f": {p.detail}"
            if p.url or report.url:
                line += f" ([details]({p.url or report.url}))"
            if p.kind == "real" and p.job_id and len([x for x in parts if "~~~~" in x]) < MAX_EXCERPTS:
                try:
                    excerpt = log_excerpt(gh.get_job_log(repo, p.job_id))
                except Exception as exc:
                    excerpt = f"(log unavailable: {exc})"
                line += f"\n\n~~~~text\n{excerpt}\n~~~~\n"
            parts.append(line)
    return "\n".join(parts)
