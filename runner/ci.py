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
LOG_LINE_CHARS = 400  # one Swift compile command can fill a whole excerpt by itself
# Compiler diagnostics only. A failed XCTest prints "File.swift:12: error:" (no column), and Swift Testing no "error:".
_COMPILE_ERROR_RE = re.compile(
    r"^\S.*:\d+:\d+: (?:fatal )?error: "
    r"|^error: (?:SwiftCompile|SwiftEmitModule|CompileSwift)\b.*? failed\b"
    r"|^\S+\(\d+,\d+\): error TS\d+: "
)
_LOG_TS_RE = re.compile(r"^\ufeff?\d{4}-\d{2}-\d{2}T[\d:.]+Z ?")

_BUILD_WORKFLOW_RE = re.compile(
    r"^(?:ipa\s+build|apk\s+build|build[\s-]+(?:ipa|apk|artifact)|ipa[\s-]+(?:static\s+)?inspection?)$",
    re.IGNORECASE,
)
_MIXED_WORKFLOW_RE = re.compile(
    r"^(?:ios|ipa\s+build\s*&\s*verify)$",
    re.IGNORECASE,
)
_TEST_NAME_RE = re.compile(
    r"\b(?:sim(?:ulator)?|tests?|unit|ui[\s-]*test|contract|server|e2e|lint)\b",
    re.IGNORECASE,
)
_BUILD_JOB_RE = re.compile(
    r"^(?:ipa|apk|build[\s-]*(?:ipa|apk|artifact|binary)|ipa[\s-]*inspect(?:[\s-]*linux)?|report[\s-]*pr|package|archive)$",
    re.IGNORECASE,
)


def classify_workflow_lane(workflow_name: str) -> str:
    """Classify a workflow name as 'build', 'mixed', or 'test'."""
    name = (workflow_name or "").strip()
    if _BUILD_WORKFLOW_RE.match(name):
        return "build"
    if _MIXED_WORKFLOW_RE.match(name):
        return "mixed"
    return "test"


def classify_job_lane(job_name: str, workflow_name: str = "") -> str:
    """Classify a single job or check run as 'build' (artifact build/inspection) or 'test'."""
    jname = (job_name or "").strip()
    if _BUILD_JOB_RE.match(jname):
        return "build"
    if _TEST_NAME_RE.search(jname):
        return "test"
    wf_lane = classify_workflow_lane(workflow_name)
    if wf_lane == "build":
        return "build"
    if _BUILD_WORKFLOW_RE.match(jname):
        return "build"
    return "test"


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
    lane: str = "test"  # "build", "test", or "mixed"
    jobs: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.run_id,
            "name": self.name,
            "url": self.url,
            "attempt": self.attempt,
            "outcome": self.outcome,
            "lane": self.lane,
        }
        if self.jobs:
            out["jobs"] = list(self.jobs)
        return out


def _job_outcome(job: dict[str, Any], problem: JobProblem | None) -> str:
    if job.get("status") != "completed":
        return "pending"
    if problem is not None:
        return problem.kind
    conclusion = str(job.get("conclusion") or "")
    return "green" if conclusion in _OK_CONCLUSIONS else "other"


def summarize_ci_lanes(reports: list[RunReport]) -> dict[str, Any]:
    """Summarize build-artifact status separately from test status across workflow reports."""
    buckets: dict[str, list[dict[str, Any]]] = {"build": [], "test": []}
    for r in reports:
        if r.lane == "mixed" and r.jobs:
            for j in r.jobs:
                jlane = j.get("lane") if j.get("lane") in ("build", "test") else "test"
                buckets[jlane].append({
                    "id": r.run_id,
                    "name": f"{r.name} / {j['name']}",
                    "url": j.get("url") or r.url,
                    "outcome": j.get("outcome") or r.outcome,
                    "attempt": r.attempt,
                })
        else:
            target = "build" if r.lane == "build" else "test"
            buckets[target].append({
                "id": r.run_id,
                "name": r.name,
                "url": r.url,
                "outcome": r.outcome,
                "attempt": r.attempt,
            })

    def _agg_status(items: list[dict[str, Any]]) -> str:
        if not items:
            return "none"
        outcomes = {str(x.get("outcome") or "") for x in items}
        if "real" in outcomes:
            return "failed"
        if "other" in outcomes:
            return "other"
        if "capacity" in outcomes:
            return "capacity"
        if "pending" in outcomes or "superseded" in outcomes:
            return "pending"
        if outcomes <= {"green"}:
            return "green"
        return "pending"

    return {
        "build": {"status": _agg_status(buckets["build"]), "runs": buckets["build"]},
        "test": {"status": _agg_status(buckets["test"]), "runs": buckets["test"]},
    }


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
    wf_name = str(run.get("name") or "workflow")
    wf_lane = classify_workflow_lane(wf_name)
    report = RunReport(
        run_id=int(run["id"]),
        name=wf_name,
        url=str(run.get("html_url") or ""),
        attempt=int(run.get("run_attempt") or 1),
        workflow_id=int(run.get("workflow_id") or 0),
        outcome="pending",
        lane=wf_lane,
    )
    if run.get("status") != "completed":
        if wf_lane == "mixed":
            try:
                raw_jobs = gh.get_run_jobs(repo, report.run_id)
            except Exception:
                raw_jobs = []
            for job in raw_jobs:
                jname = str(job.get("name") or "job")
                problem = None
                if job.get("status") == "completed" and str(job.get("conclusion") or "") not in _OK_CONCLUSIONS:
                    has_failed_step = any(s.get("conclusion") in _FAILED_STEP_CONCLUSIONS for s in job.get("steps") or [])
                    notes = [] if has_failed_step else gh.get_job_annotations(repo, int(job["id"]))
                    problem = classify_job(job, notes)
                report.jobs.append({
                    "name": jname,
                    "lane": classify_job_lane(jname, wf_name),
                    "outcome": _job_outcome(job, problem),
                    "url": str(job.get("html_url") or report.url),
                })
        return report
    conclusion = str(run.get("conclusion") or "")
    if conclusion in _OK_CONCLUSIONS:
        report.outcome = "green"
        if wf_lane == "mixed":
            try:
                raw_jobs = gh.get_run_jobs(repo, report.run_id)
            except Exception:
                raw_jobs = []
            for job in raw_jobs:
                jname = str(job.get("name") or "job")
                report.jobs.append({
                    "name": jname,
                    "lane": classify_job_lane(jname, wf_name),
                    "outcome": "green",
                    "url": str(job.get("html_url") or report.url),
                })
        return report

    for job in gh.get_run_jobs(repo, report.run_id):
        jname = str(job.get("name") or "job")
        jlane = classify_job_lane(jname, wf_name)
        if str(job.get("conclusion") or "") in _OK_CONCLUSIONS:
            report.jobs.append({
                "name": jname,
                "lane": jlane,
                "outcome": "green",
                "url": str(job.get("html_url") or report.url),
            })
            continue
        has_failed_step = any(s.get("conclusion") in _FAILED_STEP_CONCLUSIONS for s in job.get("steps") or [])
        notes = [] if has_failed_step else gh.get_job_annotations(repo, int(job["id"]))
        problem = classify_job(job, notes)
        report.jobs.append({
            "name": jname,
            "lane": jlane,
            "outcome": _job_outcome(job, problem),
            "url": str(job.get("html_url") or report.url),
        })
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
    non_blocking_tests: str = ""  # test check summary when artifact_only=True ignores test failures


def evaluate_checks(gh: Any, repo: str, sha: str, *, artifact_only: bool = False) -> GateResult:
    """Every check run on the commit must have ended in success, neutral or skipped.

    Jobs of a workflow run that a newer run of the same workflow and event replaced are ignored.
    When `artifact_only=True` (downloadable artifact deliverable without test gating), only
    build/artifact/inspection check runs gate the merge; test check runs are summarized in
    `non_blocking_tests`. A test job whose code does not compile still blocks.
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

    non_blocking_tests = ""
    if artifact_only:
        build_checks = [c for c in checks if classify_job_lane(str(c.get("name") or "")) == "build"]
        test_checks = [c for c in checks if classify_job_lane(str(c.get("name") or "")) != "build"]
        if build_checks:
            uncompiled = [
                c for c in test_checks
                if c.get("conclusion") == "failure" and _actions_run_id(c) and is_compile_failure(gh, repo, int(c["id"]))
            ]
            checks = build_checks + uncompiled
            test_checks = [c for c in test_checks if c not in uncompiled]
            bad_or_waiting_tests = [
                c for c in test_checks
                if c.get("status") != "completed" or c.get("conclusion") not in _OK_CONCLUSIONS
            ]
            if bad_or_waiting_tests:
                non_blocking_tests = names(bad_or_waiting_tests)

    waiting = [c for c in checks if c.get("status") != "completed"]
    if waiting:
        return GateResult("pending", names(waiting), non_blocking_tests=non_blocking_tests)
    bad = [c for c in checks if c.get("conclusion") not in _OK_CONCLUSIONS]
    if not bad:
        detail = f"{len(checks)} build/artifact check run(s) passed" if artifact_only else f"{len(checks)} check run(s) passed"
        return GateResult("green", detail, non_blocking_tests=non_blocking_tests)

    reports: list[RunReport] = []
    for run_id in sorted({_actions_run_id(c) for c in bad} - {0}):
        run = gh.get_run(repo, run_id)
        report = inspect_run(gh, repo, run) if run else None
        if report and report.outcome == "pending":
            return GateResult("pending", f"{report.name} (still finishing)")
        if report and report.outcome != "green":
            if artifact_only and report.lane == "mixed":
                build_problems = [p for p in report.problems if classify_job_lane(p.name, report.name) == "build"]
                if build_problems:
                    report.problems = build_problems
                    kinds = {p.kind for p in build_problems}
                    report.outcome = next(k for k in ("real", "other", "superseded", "capacity") if k in kinds)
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


def _log_lines(raw_log: str) -> list[str]:
    return [_LOG_TS_RE.sub("", _ANSI_RE.sub("", line)).rstrip() for line in raw_log.splitlines()]


def _clip(line: str) -> str:
    return line if len(line) <= LOG_LINE_CHARS else line[:LOG_LINE_CHARS] + " [...]"


def compile_excerpt(raw_log: str) -> str:
    """The log from the first compiler error on, or "" if the code compiled."""
    lines = _log_lines(raw_log)
    first = next((i for i, line in enumerate(lines) if _COMPILE_ERROR_RE.match(line)), None)
    if first is None:
        return ""
    excerpt = "\n".join(_clip(line) for line in lines[first : first + LOG_CONTEXT_LINES])
    return excerpt[:LOG_EXCERPT_CHARS].replace("~~~~", "~ ~ ~ ~")


def is_compile_failure(gh: Any, repo: str, job_id: int) -> bool:
    try:
        return bool(compile_excerpt(gh.get_job_log(repo, job_id)))
    except Exception:
        return False  # log unavailable: treated like any other test failure


def log_excerpt(raw_log: str) -> str:
    """The lines leading up to the last failing command (GitHub marks each failure with ##[error])."""
    lines = _log_lines(raw_log)
    errors = [i for i, line in enumerate(lines) if line.startswith("##[error]")]
    end = errors[-1] + 1 if errors else len(lines)
    excerpt = "\n".join(_clip(line) for line in lines[max(0, end - LOG_CONTEXT_LINES) : end])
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
                    raw = gh.get_job_log(repo, p.job_id)
                    excerpt = compile_excerpt(raw) or log_excerpt(raw)
                except Exception as exc:
                    excerpt = f"(log unavailable: {exc})"
                line += f"\n\n~~~~text\n{excerpt}\n~~~~\n"
            parts.append(line)
    return "\n".join(parts)
