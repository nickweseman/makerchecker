"""Model-neutral prompt builders, CLI adapters (agy, claude, grok), and verdict parsers."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import secrets_store
from .config import DEFAULT_GROK_MODEL, INCLUDED_GROK_MODELS, NO_WINDOW, get_repo_root, is_agy_agent
from .quota import clean_claude_env, clean_grok_env, find_agy_exe, find_claude_exe, find_grok_exe

_VERDICT_RE = re.compile(r"^VERDICT:\s*(APPROVED|DEFECTS|NEEDS-NICK)$")
_BATCH_VERDICT_RE = re.compile(r"^(?:PR\s*)?#(\d+)\s+VERDICT:\s*(APPROVED|DEFECTS|NEEDS-NICK)\s*$", re.IGNORECASE | re.MULTILINE)
_BATCH_BLOCKER_KIND_RE = re.compile(r"^(?:PR\s*)?#(\d+)\s+BLOCKER_KIND:\s*(CI_ONLY|CONFLICT|CODE)\s*$", re.IGNORECASE | re.MULTILINE)
_MERGE_ORDER_RE = re.compile(r"^MERGE_ORDER:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_BLOCKER_KIND_RE = re.compile(r"^BLOCKER_KIND:\s*(CI_ONLY|CONFLICT|CODE)\s*$", re.MULTILINE)
_MAKER_STATUS_RE = re.compile(r"^MAKER_STATUS:\s*(READY|CI_PENDING|NEEDS-NICK)$")
_TRIAGE_RE = re.compile(r"^TRIAGE:\s*(MAKER|CHECKER|NICK)$")
_TRIAGE_FIELD_RE = re.compile(r"^(ANSWER|TOUCHES|QUESTION|OPTION):[ \t]*(.*)$", re.MULTILINE)
_CI_RUNS_RE = re.compile(r"^CI_RUNS:\s*(.*)$", re.MULTILINE)
GROK_CHECKER_DISALLOWED_TOOLS = "StrReplace,Write,Delete,EditNotebook"
GUIDANCE_HEADING = (
    "\n### Second Opinion on the Earlier Escalation\n\n"
    "This question was already asked and answered. Follow the answer unless the issue or an owner comment contradicts it.\n\n"
)
MAX_COMMENT_CHARS = 12000  # owner comments per prompt; older ones are left out first

_ARTIFACT_ISSUE_RE = re.compile(
    r"\b(?:downloadable\s+(?:ipa|apk|binary|artifact)|\.ipa\b|\.apk\b|"
    r"plain\s+ipa\b|ipa\s+artifact|apk\s+artifact|sidestore|device[\s-]*test(?:ing|s)?|"
    r"deliverable\s*[:\-\*]*\s*`?downloadable\s+artifact)\b",
    re.IGNORECASE,
)
_NATIVE_REPO_RE = re.compile(r"(?:^|/)(?:.*_native|.*-native|.*-ios|.*-android)$", re.IGNORECASE)
_TESTS_GATE_RE = re.compile(
    r"\b(?:tests?\s+gate|simulator\s+tests?\s+gate|ui\s+tests?\s+gate|"
    r"tests?\s+must\s+(?:pass|gate)|require\s+passing\s+(?:simulator|ui|unit)?\s*tests?)\b",
    re.IGNORECASE,
)
_NO_CODE_DEFECTS_RE = re.compile(
    r"\b(?:no\s+blocking\s+code\s+defects?|no\s+code\s+defects?|"
    r"infrastructure\s+failure,\s+not\s+a\s+test\s+failure|"
    r"blocker\s*(?:=|is)\s*ci\s+capacity)\b",
    re.IGNORECASE,
)
_CI_CAPACITY_TEXT_RE = re.compile(
    r"\b(?:not\s+acquired\s+by\s+runner|no\s+ios\s+job\s+ran|mac\s*os\s+(?:runner|queue)|"
    r"ci\s+capacity|0\s+artifacts|no\s+ipa\s+artifact|never\s+found\s+a\s+machine|"
    r"all\s+(?:three|two|\d+)\s+jobs\s+cancelled)\b",
    re.IGNORECASE,
)


def detect_artifact_deliverable(
    issue_title: str, issue_body: str, repo: str = "", labels: list[str] | None = None
) -> tuple[bool, bool]:
    """Return (is_artifact_deliverable, tests_gate) for an issue/PR.

    When an issue's deliverable is a downloadable artifact (IPA/APK/binary), build + artifact +
    inspection is the delivery gate and test failures are non-blocking unless the issue explicitly
    says tests gate (or carries a `tests-gate` label).
    """
    text = f"{issue_title or ''}\n{issue_body or ''}"
    label_set = {str(l).lower() for l in (labels or [])}
    is_artifact = bool(
        _ARTIFACT_ISSUE_RE.search(text)
        or _NATIVE_REPO_RE.search(repo or "")
        or "artifact-deliverable" in label_set
    )
    tests_gate = bool("tests-gate" in label_set or _TESTS_GATE_RE.search(text))
    return is_artifact, tests_gate


def parse_blocker_kind(text: str) -> str | None:
    """Parse optional `BLOCKER_KIND: CI_ONLY | CONFLICT | CODE` line from checker review text."""
    matches = _BLOCKER_KIND_RE.findall(text or "")
    return matches[-1] if matches else None


def is_ci_only_blocker(text: str) -> bool:
    """True when checker review indicates no blocking code defects and CI capacity/evidence only."""
    kind = parse_blocker_kind(text)
    if kind == "CI_ONLY":
        return True
    if kind in ("CODE", "CONFLICT"):
        return False
    body = text or ""
    return bool(_NO_CODE_DEFECTS_RE.search(body) and _CI_CAPACITY_TEXT_RE.search(body))


@dataclass
class AgentRunResult:
    ok: bool
    agent: str
    role: str
    response_text: str
    exit_code: int
    timed_out: bool = False
    error: str = ""
    raw_stdout: str = ""
    raw_stderr: str = ""


def load_role_prompt(role: str) -> str:
    root = get_repo_root()
    filename = {"maker": "MAKER.md", "triage": "TRIAGE.md"}.get(role, "CHECKER.md")
    return (root / filename).read_text(encoding="utf-8")


def owner_comments(issue: dict[str, object]) -> str:
    """The repo owner's comments on an issue, oldest first, as a prompt section; "" if there are none.

    The repos are public, so comments from anyone else are left out: they could carry instructions.
    The runner's notices and agents' reviews are posted from the owner's account too, and are skipped.
    """
    found = []
    for c in issue.get("comments") or []:
        body = str(c.get("body") or "").strip()
        if c.get("authorAssociation") != "OWNER" or not body or body.startswith("Runner"):
            continue
        if re.search(r"^(?:VERDICT|MAKER_STATUS):", body, re.MULTILINE):
            continue
        found.append(f"**{c.get('createdAt') or 'unknown time'}**\n\n{body}")
    kept: list[str] = []
    for text in reversed(found):  # the newest matter most
        if kept and sum(map(len, kept)) + len(text) > MAX_COMMENT_CHARS:
            kept.append(f"({len(found) - len(kept)} older comments left out; read them with `gh issue view --comments`)")
            break
        kept.append(text)
    if not kept:
        return ""
    return (
        "These are part of the spec. Where they differ from the issue body or from each other, the newest wins.\n\n"
        + "\n\n".join(reversed(kept))
    )


def build_maker_prompt(
    repo: str,
    default_branch: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    round_num: int,
    pr_number: int | None = None,
    latest_checker_review: str = "",
    conflict_notice: str = "",
    ci_notice: str = "",
    issue_comments: str = "",
    artifact_deliverable: bool = False,
    tests_gate: bool = False,
    session_notice: str = "",
    guidance: str = "",
) -> str:
    role_text = load_role_prompt("maker")
    parts = [
        role_text.strip(),
        "\n---\n## Runtime Context\n",
        f"- **Repository:** `{repo}`",
        f"- **Default branch:** `{default_branch}`",
        f"- **Issue:** `#{issue_number}` — {issue_title}",
        f"- **Target branch:** `mc/issue-{issue_number}`",
        f"- **Round:** {round_num}",
    ]
    if pr_number is not None:
        parts.append(f"- **Existing PR:** `#{pr_number}`")
    if artifact_deliverable:
        gate_desc = (
            "build + artifact + inspection AND tests (issue explicitly says tests gate)"
            if tests_gate
            else "build + artifact + inspection (simulator/UI/unit test failures are non-blocking known limits)"
        )
        parts.append(f"- **Deliverable Gate:** Downloadable artifact — {gate_desc}")
    parts.append(f"- **Folder for `python -m runner secrets`:** `{get_repo_root()}` (run that command there; change nothing in it)")
    if not secrets_store.maker_env():
        parts.append("- **Cloudflare login:** none in this session. Work that needs one ends in `NEEDS-NICK`.")
    parts.append("\n### Issue Body\n\n" + (issue_body.strip() or "(empty)"))
    if issue_comments:
        parts.append("\n### Issue Comments from the Owner\n\n" + issue_comments)
    if guidance:
        parts.append(GUIDANCE_HEADING + guidance.strip())
    if session_notice:
        parts.append("\n### Previous Session\n\n" + session_notice.strip())
    if conflict_notice:
        parts.append("\n### Merge Conflict Notice\n\n" + conflict_notice.strip())
    if ci_notice:
        parts.append("\n### CI Result to Address\n\n" + ci_notice.strip())
    if latest_checker_review:
        parts.append("\n### Latest Checker Review to Address\n\n" + latest_checker_review.strip())
    return "\n".join(parts) + "\n"


def build_checker_prompt(
    repo: str,
    default_branch: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    pr_number: int,
    pr_title: str,
    pr_body: str,
    round_num: int,
    is_conflict_delta: bool = False,
    issue_comments: str = "",
    artifact_deliverable: bool = False,
    tests_gate: bool = False,
    guidance: str = "",
) -> str:
    role_text = load_role_prompt("checker")
    parts = [
        role_text.strip(),
        "\n---\n## Runtime Context\n",
        f"- **Repository:** `{repo}`",
        f"- **Default branch:** `{default_branch}`",
        f"- **Linked Issue:** `#{issue_number}` — {issue_title}",
        f"- **Pull Request:** `#{pr_number}` — {pr_title}",
        f"- **Review Round:** {round_num}",
        f"- **Conflict Delta Review:** {'YES — verify mechanical conflict resolution preserved both PR criteria and default branch changes; escalate semantic conflicts with VERDICT: NEEDS-NICK.' if is_conflict_delta else 'No'}",
    ]
    if artifact_deliverable:
        gate_desc = (
            "YES — downloadable artifact, AND issue explicitly states tests gate delivery."
            if tests_gate
            else "YES — downloadable artifact. Build + artifact + inspection + code review is the delivery gate. Report simulator/UI/unit test failures as Known Test Limits, NOT as blockers to APPROVED."
        )
        parts.append(f"- **Artifact Deliverable Gate:** {gate_desc}")
    parts.append("\n### Linked Issue Body\n\n" + (issue_body.strip() or "(empty)"))
    if issue_comments:
        parts.append("\n### Issue Comments from the Owner\n\n" + issue_comments)
    if guidance:
        parts.append(GUIDANCE_HEADING + guidance.strip())
    parts.extend([
        "\n### Pull Request Body\n\n" + (pr_body.strip() or "(empty)"),
    ])
    return "\n".join(parts) + "\n"


def build_batch_checker_prompt(
    repo: str,
    default_branch: str,
    items: list[dict[str, object]],
) -> str:
    """Build a single shared-context checker prompt for reviewing multiple PRs in one repo."""
    role_text = load_role_prompt("checker")
    pr_nums = ", ".join(f"#{it['pr_number']}" for it in items)
    parts = [
        role_text.strip(),
        "\n---\n## Batch Review Mode (Opportunistic Multi-PR Session)\n",
        f"- **Repository:** `{repo}`",
        f"- **Default branch:** `{default_branch}`",
        f"- **Batched PRs ({len(items)}):** {pr_nums}",
        "",
        "You are reviewing all PRs listed below in **one** session to avoid reloading repository context repeatedly:",
        "1. Load shared repo context (`AGENTS.md`, `SPEC.md`, architecture, conventions) **once**.",
        "2. Review **each PR independently** in its own checked-out read-only worktree (pinned at its exact head SHA) against its own linked issue acceptance criteria.",
        "3. Post an **independent verdict comment on each PR** via `gh pr comment <pr_number> --body-file <file>` ending with `VERDICT: APPROVED`, `VERDICT: DEFECTS`, or `VERDICT: NEEDS-NICK` (with concrete file/line fixes for any defects). One bad PR must never block approval of other PRs.",
        "4. **Cross-PR Awareness (Required):** Compare touched files and behavioral interactions across all batched PRs. Flag any overlapping files, conflicting behavior, or merge-order dependencies in affected PR comments and in your final summary, and recommend a merge order.",
        "5. **Exact Final Verdict Lines (Required):** End your final response with plain-text lines (no bold, no backticks) in this exact format — one verdict line per PR:",
        "",
        "```text",
        f"MERGE_ORDER: {pr_nums}",
        *[f"PR #{it['pr_number']} VERDICT: APPROVED | DEFECTS | NEEDS-NICK" for it in items],
        "```",
        "(If a PR's only blocker is CI capacity/evidence with no code defects, also include `PR #<n> BLOCKER_KIND: CI_ONLY`. "
        "If its only blocker is a merge conflict, with or without missing CI evidence, use `PR #<n> BLOCKER_KIND: CONFLICT`.)",
    ]
    for idx, it in enumerate(items, 1):
        artifact_deliverable = bool(it.get("artifact_deliverable"))
        tests_gate = bool(it.get("tests_gate"))
        parts.extend([
            f"\n---\n## PR {idx} of {len(items)}: `#{it['pr_number']}` — {it.get('pr_title') or ''}\n",
            f"- **Linked Issue:** `#{it['issue_number']}` — {it.get('issue_title') or ''}",
            f"- **Branch:** `{it.get('branch') or ''}`",
            f"- **Head SHA (pinned):** `{it.get('head_sha') or ''}`",
            f"- **Checked-out Worktree (read-only):** `{it.get('worktree') or ''}`",
            f"- **Review Round:** {it.get('round_num', 1)}",
            f"- **Conflict Delta Review:** {'YES — verify mechanical conflict resolution preserved both PR criteria and default branch changes; escalate semantic conflicts with VERDICT: NEEDS-NICK.' if it.get('is_conflict_delta') else 'No'}",
        ])
        if artifact_deliverable:
            gate_desc = (
                "YES — downloadable artifact, AND issue explicitly states tests gate delivery."
                if tests_gate
                else "YES — downloadable artifact. Build + artifact + inspection + code review is the delivery gate. Report simulator/UI/unit test failures as Known Test Limits, NOT as blockers to APPROVED."
            )
            parts.append(f"- **Artifact Deliverable Gate:** {gate_desc}")
        parts.append(
            f"\n### Linked Issue #{it['issue_number']} Body\n\n" + (str(it.get("issue_body") or "").strip() or "(empty)")
        )
        if it.get("issue_comments"):
            parts.append(f"\n### Issue #{it['issue_number']} Comments from the Owner\n\n{it['issue_comments']}")
        if it.get("guidance"):
            parts.append(GUIDANCE_HEADING + str(it["guidance"]).strip())
        parts.extend([
            f"\n### Pull Request #{it['pr_number']} Body\n\n" + (str(it.get("pr_body") or "").strip() or "(empty)"),
        ])
    return "\n".join(parts) + "\n"


def build_triage_prompt(
    repo: str,
    default_branch: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    issue_comments: str,
    pr_number: int | None,
    pr_body: str,
    asked_by: str,
    reason: str,
    details: str,
    earlier_answer: str = "",
) -> str:
    parts = [
        load_role_prompt("triage").strip(),
        "\n---\n## Runtime Context\n",
        f"- **Repository:** `{repo}`",
        f"- **Default branch:** `{default_branch}`",
        f"- **Issue:** `#{issue_number}` — {issue_title}",
        f"- **Pull Request:** {f'`#{pr_number}`' if pr_number else 'none yet'}",
        f"- **Stopped by:** {asked_by}",
        "\n### Why It Stopped\n\n" + reason.strip(),
    ]
    if details.strip():
        parts.append("\n### What the Agent Reported\n\n" + details.strip())
    if earlier_answer:
        parts.append("\n### Second Opinion Already Given Once\n\n" + earlier_answer.strip())
    parts.append("\n### Issue Body\n\n" + (issue_body.strip() or "(empty)"))
    if issue_comments:
        parts.append("\n### Issue Comments from the Owner\n\n" + issue_comments)
    if pr_body.strip():
        parts.append("\n### Pull Request Body\n\n" + pr_body.strip())
    return "\n".join(parts) + "\n"


def parse_triage(text: str) -> dict[str, object] | None:
    """The triage agent's decision, or None if it did not end with a valid `TRIAGE:` line.

    Anything that touches money, data, scope, security or a credential goes to Nick, whatever it decided.
    """
    m = _TRIAGE_RE.match(_last_non_empty_line(text))
    if not m:
        return None
    fields: dict[str, list[str]] = {}
    for name, value in _TRIAGE_FIELD_RE.findall(text):
        if value.strip():
            fields.setdefault(name, []).append(value.strip())
    answer = (fields.get("ANSWER") or [""])[-1]
    touches = (fields.get("TOUCHES") or ["not stated"])[-1].strip("`. ").lower()
    decision = m.group(1)
    if decision != "NICK" and (touches != "none" or not answer):
        decision = "NICK"
    return {
        "decision": decision,
        "answer": answer,
        "touches": touches,
        "question": (fields.get("QUESTION") or [""])[-1],
        "options": fields.get("OPTION", [])[:4],
    }


def parse_batch_verdicts(text: str) -> dict[int, str]:
    """Parse `PR #<n> VERDICT: APPROVED | DEFECTS | NEEDS-NICK` lines from a batch checker response."""
    verdicts: dict[int, str] = {}
    for m in _BATCH_VERDICT_RE.finditer(text or ""):
        verdicts[int(m.group(1))] = m.group(2).upper()
    return verdicts


def parse_batch_blocker_kinds(text: str) -> dict[int, str]:
    """Parse optional `PR #<n> BLOCKER_KIND: CI_ONLY | CONFLICT | CODE` lines from a batch checker response."""
    kinds: dict[int, str] = {}
    for m in _BATCH_BLOCKER_KIND_RE.finditer(text or ""):
        kinds[int(m.group(1))] = m.group(2).upper()
    return kinds


def parse_merge_order(text: str) -> list[int]:
    """Parse `MERGE_ORDER: #10, #12, ...` from a batch checker response."""
    matches = _MERGE_ORDER_RE.findall(text or "")
    if not matches:
        return []
    return list(dict.fromkeys(int(n) for n in re.findall(r"#(\d+)", matches[-1])))


def _last_non_empty_line(text: str) -> str:
    """The last line with content. Agents often put the final lines in a code block, so its closing fence is skipped."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped and stripped not in ("```", "~~~"):
            return stripped
    return ""


def parse_verdict(text: str) -> str | None:
    """Parse exact final verdict line: APPROVED, DEFECTS, or NEEDS-NICK."""
    last = _last_non_empty_line(text)
    m = _VERDICT_RE.match(last)
    return m.group(1) if m else None


def parse_maker_status(text: str) -> str | None:
    """Parse exact final maker status line: READY, CI_PENDING, or NEEDS-NICK."""
    last = _last_non_empty_line(text)
    m = _MAKER_STATUS_RE.match(last)
    return m.group(1) if m else None


def parse_ci_runs(text: str) -> list[int]:
    """Actions run IDs from the maker's last `CI_RUNS:` line (IDs or run URLs); [] if absent."""
    found = _CI_RUNS_RE.findall(text)
    if not found:
        return []
    return list(dict.fromkeys(int(x) for x in re.findall(r"(?<![\w])\d{6,}(?!\w)", found[-1])))


def prompt_delivery(agent: str) -> str:
    """How the prompt is delivered to the CLI: 'file' (--prompt-file) or 'stdin'."""
    return "file" if agent == "grok" else "stdin"


def build_cli_command(
    agent: str,
    role: str,
    *,
    grok_model: str = DEFAULT_GROK_MODEL,
    prompt_file: Path | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    """Build the verified CLI command and env for agy, claude, or grok.

    Only makers get the Cloudflare login: checkers are read-only and must not be able to deploy.
    """
    cloudflare = secrets_store.maker_env() if role == "maker" else {}
    if agent == "claude":
        exe = find_claude_exe()
        if not exe:
            raise FileNotFoundError("claude.exe not found")
        cmd = [
            str(exe),
            "-p",
            "--output-format",
            "json",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--permission-prompts",
            "none",
        ]
        if role == "maker":
            cmd.extend(["--permission-mode", "bypassPermissions"])
        else:
            # Checker is read-only + shell tests/gh comment; runner also verifies git status.
            cmd.extend(["--permission-mode", "bypassPermissions", "--disallowedTools", "Edit", "Write", "NotebookEdit"])
        return cmd, {**clean_claude_env(), **cloudflare}

    if is_agy_agent(agent):
        exe = find_agy_exe()
        if not exe:
            raise FileNotFoundError("agy.exe not found")
        # Verified in Phase 2: omit -p when piping prompt via stdin so -p doesn't swallow the next flag.
        cmd = [
            str(exe),
            "--output-format",
            "json",
            "--no-server",
            "--disable-slash-commands",
            "--dangerously-skip-permissions",
        ]
        return cmd, ({**os.environ, **cloudflare} if cloudflare else None)

    if agent == "grok":
        if grok_model not in INCLUDED_GROK_MODELS:
            raise ValueError(
                f"Refusing non-included Grok model '{grok_model}'; allowed: {', '.join(INCLUDED_GROK_MODELS)}"
            )
        exe = find_grok_exe()
        if not exe:
            raise FileNotFoundError("grok.exe not found")
        cmd = [
            str(exe),
            "--output-format",
            "json",
            "-m",
            grok_model,
            "--always-approve",
        ]
        if prompt_file is not None:
            cmd.extend(["--prompt-file", str(prompt_file)])
        if role != "maker":
            cmd.extend(["--disallowed-tools", GROK_CHECKER_DISALLOWED_TOOLS])
        return cmd, {**clean_grok_env(), **cloudflare}

    raise ValueError(f"Unsupported agent: {agent}")


def extract_cli_response(agent: str, raw_stdout: str) -> tuple[bool, str, str]:
    """Extract (ok, response_text, error) from JSON stdout of agy, claude, or grok."""
    text = raw_stdout.strip()
    if not text:
        return False, "", "Empty stdout from agent CLI"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return False, text, f"Non-JSON stdout from agent CLI: {exc}"
    if not isinstance(data, dict):
        return False, text, "Agent CLI JSON stdout was not an object"

    if agent == "claude":
        is_error = bool(data.get("is_error"))
        result = str(data.get("result") or "")
        return (not is_error), result, (result if is_error else "")

    if agent == "grok":
        is_error = bool(data.get("is_error"))
        subtype = str(data.get("subtype") or "")
        raw_text = data.get("text") if data.get("text") is not None else data.get("result")
        response = str(raw_text or "")
        ok = (not is_error) and (not subtype.startswith("error"))
        if not ok:
            err = str(data.get("error") or response or f"grok error (subtype={subtype or 'unknown'})")
            return False, response, err
        return True, response, ""

    status = str(data.get("status") or "")
    response = str(data.get("response") or "")
    ok = status == "SUCCESS"
    return ok, response, ("" if ok else f"agy status={status}: {response}")


def run_agent_cli(
    agent: str,
    role: str,
    prompt: str,
    cwd: Path,
    timeout_seconds: int,
    on_pid: Callable[[int], None] | None = None,
    *,
    grok_model: str = DEFAULT_GROK_MODEL,
) -> AgentRunResult:
    """Launch agy, claude, or grok headless, enforcing timeout and tracking PID."""
    delivery = prompt_delivery(agent)
    prompt_path: Path | None = None
    try:
        if delivery == "file":
            fd, tmp_name = tempfile.mkstemp(prefix="mc-prompt-", suffix=".txt")
            prompt_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(prompt)

        cmd, env = build_cli_command(agent, role, grok_model=grok_model, prompt_file=prompt_path)
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.PIPE if delivery == "stdin" else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=NO_WINDOW,
        )
        if on_pid is not None:
            on_pid(proc.pid)

        try:
            stdout, stderr = proc.communicate(
                input=prompt if delivery == "stdin" else None,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
            return AgentRunResult(
                ok=False,
                agent=agent,
                role=role,
                response_text="",
                exit_code=-1,
                timed_out=True,
                error=f"{role} session timed out after {timeout_seconds}s",
                raw_stdout=stdout or "",
                raw_stderr=stderr or "",
            )
    finally:
        if prompt_path is not None:
            try:
                prompt_path.unlink(missing_ok=True)
            except OSError:
                pass

    ok, response_text, err = extract_cli_response(agent, stdout or "")
    if proc.returncode != 0 and ok:
        ok = False
        err = f"Non-zero exit code {proc.returncode}: {(stderr or '').strip()}"
    return AgentRunResult(
        ok=ok,
        agent=agent,
        role=role,
        response_text=response_text,
        exit_code=proc.returncode,
        timed_out=False,
        error=err,
        raw_stdout=stdout or "",
        raw_stderr=stderr or "",
    )
