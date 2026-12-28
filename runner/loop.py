"""Core Maker-Checker polling loop and state machine."""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import accounts, adapters, git_ops, quota
from .config import (
    AuditLogger,
    RunnerConfig,
    RunnerLock,
    WatchedRepo,
    agy_email,
    get_home_dir,
    is_agy_agent,
    load_config,
    utc_now_iso,
)
from .github_ops import GitHubClient, QueueItem
from .state import (
    apply_reassign_requests,
    check_interrupted_in_flight,
    choose_next_assignment,
    item_key,
    load_state,
    record_assignment,
    save_state,
)

_CLOSES_RE = re.compile(r"\bcloses\s+#(\d+)\b", re.IGNORECASE)
_BRANCH_ISSUE_RE = re.compile(r"^mc/issue-(\d+)$")
MAX_DEFECT_ROUNDS = 3


def extract_linked_issue(pr_body: str, head_branch: str) -> int | None:
    m = _CLOSES_RE.search(pr_body or "")
    if m:
        return int(m.group(1))
    m2 = _BRANCH_ISSUE_RE.match((head_branch or "").strip())
    if m2:
        return int(m2.group(1))
    return None


def _is_future_iso(ts: str | None) -> bool:
    if not ts:
        return False
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt > datetime.now(timezone.utc)
    except ValueError:
        return False


class RunnerEngine:
    """Stateless-per-cycle orchestrator reading config.json and persisting state.json."""

    def __init__(
        self,
        home: Path | None = None,
        gh: GitHubClient | None = None,
        quota_checker: Callable[[str, bool], quota.QuotaCheckResult] = quota.check_agent_quota,
        agent_runner: Callable[..., adapters.AgentRunResult] = adapters.run_agent_cli,
        gui_detector: Callable[[], accounts.GuiStatus] = accounts.detect_antigravity_gui,
        active_agy_getter: Callable[[], str | None] = accounts.get_active_agy_account,
        agy_switcher: Callable[[str], str | None] = accounts.switch_agy_headless,
        agy_restorer: Callable[[str | None], bool] = accounts.restore_agy_account_if_safe,
    ):
        self.home = home or get_home_dir()
        self.gh = gh or GitHubClient()
        self.quota_checker = quota_checker
        self.agent_runner = agent_runner
        self.gui_detector = gui_detector
        self.active_agy_getter = active_agy_getter
        self.agy_switcher = agy_switcher
        self.agy_restorer = agy_restorer
        self.logger = AuditLogger(self.home)
        self.logger.load_existing_tail()
        self._ensured_repos: set[str] = set()

    def _persist(self, state: dict[str, Any]) -> None:
        state["log_tail"] = list(self.logger.tail)
        save_state(state, self.home)

    def _log(self, state: dict[str, Any], event: str, message: str, **fields: Any) -> None:
        self.logger.log(event, message, **fields)
        self._persist(state)

    def _handle_crash_recovery(self, state: dict[str, Any]) -> None:
        action = check_interrupted_in_flight(state)
        if not action:
            return
        inf = state.get("in_flight") or {}
        repo = inf.get("repo", "")
        kind = "pr" if inf.get("pr_number") else "issue"
        number = int(inf.get("pr_number") or inf.get("issue_number") or 0)
        if action == "relaunch":
            self._log(
                state,
                "crash_recovery",
                f"Detected interrupted round on {repo}#{number} (attempt 1); will relaunch once.",
                in_flight=inf,
            )
            # Clear in_flight so the poll loop picks it up again using locked history
            key = item_key(repo, int(inf.get("issue_number") or number))
            hist = state.setdefault("item_history", {}).setdefault(key, {})
            hist["interruptions"] = int(inf.get("interruptions", 1))
            hist["locked_assignment"] = inf.get("locked_assignment")
            state["in_flight"] = None
            self._persist(state)
        elif action == "escalate":
            self._log(
                state,
                "crash_escalation",
                f"Round on {repo}#{number} was interrupted twice; escalating to needs-nick.",
                in_flight=inf,
            )
            if repo and number:
                try:
                    self.gh.comment(
                        repo,
                        kind,
                        number,
                        "Runner escalation: this round was interrupted twice (crash/sleep) without completing. "
                        "Relabeling `needs-nick` for review.",
                    )
                    for lbl in ("needs-maker", "needs-checker"):
                        try:
                            self.gh.remove_label(repo, kind, number, lbl)
                        except Exception:
                            pass
                    self.gh.add_label(repo, kind, number, "needs-nick")
                except Exception as exc:
                    self._log(state, "error", f"Failed to escalate interrupted item {repo}#{number}: {exc}")
            state["in_flight"] = None
            self._persist(state)

    def _is_preexisting_unconfirmed(self, wr: WatchedRepo, item: QueueItem) -> bool:
        if not wr.added_at or not item.labeled_at:
            return False
        if item.number in wr.confirmed_preexisting:
            return False
        return item.labeled_at < wr.added_at

    def _build_global_queue(
        self, config: RunnerConfig, state: dict[str, Any]
    ) -> tuple[list[tuple[WatchedRepo, QueueItem]], dict[str, WatchedRepo]]:
        watched_map = {wr.repo: wr for wr in config.watched_repos}
        queue_entries: list[tuple[WatchedRepo, QueueItem]] = []
        parked = state.setdefault("parked", {})

        for wr in config.watched_repos:
            if wr.repo not in self._ensured_repos:
                try:
                    created = self.gh.ensure_labels(wr.repo)
                    if created:
                        self._log(state, "labels_created", f"Auto-created labels on {wr.repo}: {created}")
                    self._ensured_repos.add(wr.repo)
                except Exception as exc:
                    self._log(state, "error", f"Failed to ensure labels on {wr.repo}: {exc}")
                    continue

            try:
                items = self.gh.list_actionable_items(wr.repo)
            except Exception as exc:
                self._log(state, "error", f"Failed to poll {wr.repo}: {exc}")
                continue

            for it in items:
                key = item_key(it.repo, it.number)
                if self._is_preexisting_unconfirmed(wr, it):
                    parked[key] = {
                        "repo": it.repo,
                        "kind": "preexisting",
                        "issue_number": it.number if it.kind == "issue" else None,
                        "pr_number": it.number if it.kind == "pr" else None,
                        "reason": "Pre-existing labeled item — confirm in dashboard before running",
                        "reset_time": None,
                        "parked_at": parked.get(key, {}).get("parked_at") or utc_now_iso(),
                    }
                    continue
                if key in parked and parked[key].get("kind") == "preexisting":
                    del parked[key]
                queue_entries.append((wr, it))

        # Global FIFO ordered by when the actionable label was applied
        queue_entries.sort(key=lambda pair: (pair[1].labeled_at or "", pair[1].repo, pair[1].number))
        state["queue"] = [
            {
                "repo": it.repo,
                "kind": it.kind,
                "number": it.number,
                "title": it.title,
                "action_label": it.action_label,
                "labeled_at": it.labeled_at,
                "fast_lane": "fast-lane" in it.labels,
            }
            for _, it in queue_entries
        ]
        self._persist(state)
        return queue_entries, watched_map

    def _get_or_lock_assignment(
        self, config: RunnerConfig, state: dict[str, Any], hist_key: str
    ) -> dict[str, str]:
        history = state.setdefault("item_history", {})
        entry = history.setdefault(hist_key, {})
        if isinstance(entry.get("locked_assignment"), dict):
            return dict(entry["locked_assignment"])
        # Check parked override if any
        parked_entry = state.get("parked", {}).get(hist_key)
        if isinstance(parked_entry, dict) and isinstance(parked_entry.get("locked_assignment"), dict):
            entry["locked_assignment"] = dict(parked_entry["locked_assignment"])
            return dict(entry["locked_assignment"])
        assignment = choose_next_assignment(config, state)
        entry["locked_assignment"] = dict(assignment)
        record_assignment(state, assignment, hist_key)
        return assignment

    def _preflight_agents(
        self,
        state: dict[str, Any],
        agents: list[str],
        hist_key: str,
        repo: str,
        kind: str,
        number: int,
        assignment: dict[str, str],
    ) -> tuple[bool, bool]:
        """Preflight required agents. Returns (can_proceed, deferred_gui)."""
        parked = state.setdefault("parked", {})
        # If already quota-parked with a future reset time, skip until reset
        existing_park = parked.get(hist_key)
        if (
            isinstance(existing_park, dict)
            and existing_park.get("kind") == "quota"
            and _is_future_iso(existing_park.get("reset_time"))
        ):
            return False, False

        quotas = state.setdefault("last_seen_quotas", {})
        for agent in agents:
            res = self.quota_checker(agent, True)
            quotas[agent] = res.to_dict()
            self._persist(state)
            if res.deferred_gui:
                state["runner"]["status"] = "paused_gui"
                state["runner"]["status_reason"] = res.error
                parked[hist_key] = {
                    "repo": repo,
                    "kind": "gui",
                    "number": number,
                    "reason": res.error,
                    "reset_time": None,
                    "locked_assignment": assignment,
                    "parked_at": utc_now_iso(),
                }
                self._log(state, "deferred_gui", res.error, item=hist_key, agent=agent)
                return False, True
            if not res.ok:
                reason = res.error or (
                    f"Quota below threshold for {agent}"
                    + (f" (resets {res.reset_time})" if res.reset_time else "")
                )
                prev_reason = existing_park.get("commented_reason") if isinstance(existing_park, dict) else ""
                parked[hist_key] = {
                    "repo": repo,
                    "kind": "quota",
                    "number": number,
                    "reason": reason,
                    "reset_time": res.reset_time or None,
                    "locked_assignment": assignment,
                    "parked_at": utc_now_iso(),
                    "commented_reason": reason,
                }
                self._log(state, "quota_parked", reason, item=hist_key, agent=agent, quota=res.to_dict())
                if prev_reason != reason:
                    try:
                        self.gh.comment(
                            repo,
                            kind,
                            number,
                            f"Runner paused (quota preflight): {reason}. "
                            "Waiting for reset (no auto-rotate; reassign in dashboard to override).",
                        )
                    except Exception:
                        pass
                return False, False

        # All preflights passed -> clear any previous park entry
        parked.pop(hist_key, None)
        return True, False

    def _run_with_agy_account(
        self,
        state: dict[str, Any],
        agent: str,
        fn: Callable[[], adapters.AgentRunResult],
    ) -> tuple[adapters.AgentRunResult | None, bool]:
        """Ensure active agy account matches `agent`, execute `fn`, then restore previous account."""
        if not is_agy_agent(agent):
            return fn(), False

        target = agy_email(agent)
        active = self.active_agy_getter()
        switched_from: str | None = None
        if not active or active.lower() != target.lower():
            gui = self.gui_detector()
            if gui.running:
                msg = (
                    f"Antigravity GUI is running ({gui.process_count} process(es)); "
                    f"deferring switch to {target}."
                )
                state["runner"]["status"] = "paused_gui"
                state["runner"]["status_reason"] = msg
                self._log(state, "deferred_gui", msg, agent=agent)
                return None, True
            switched_from = self.agy_switcher(target)
            self._log(state, "account_switched", f"Switched agy headless to {target}", previous=switched_from)

        try:
            return fn(), False
        finally:
            if switched_from:
                try:
                    restored = self.agy_restorer(switched_from)
                    self._log(
                        state,
                        "account_restored",
                        f"Restored agy account to {switched_from}: {restored}",
                        restored=restored,
                    )
                except Exception as exc:
                    self._log(state, "error", f"Failed to restore agy account {switched_from}: {exc}")

    def _record_post_round_quota(self, state: dict[str, Any], agent: str, item: str, role: str) -> None:
        try:
            res = self.quota_checker(agent, False)
            state.setdefault("last_seen_quotas", {})[agent] = res.to_dict()
            self._log(state, "quota_after", f"Post-round quota for {agent}", item=item, role=role, quota=res.to_dict())
        except Exception:
            pass

    def _handle_approved_pr(self, state: dict[str, Any], item: QueueItem) -> None:
        pr = self.gh.get_pr(item.repo, item.number)
        labels = [l["name"] for l in pr.get("labels", [])]
        if pr.get("state") != "OPEN" or "approved" not in labels or "needs-nick" in labels:
            return

        mergeable = str(pr.get("mergeable") or "UNKNOWN").upper()
        linked_issue = extract_linked_issue(str(pr.get("body") or ""), str(pr.get("headRefName") or ""))
        hist_key = item_key(item.repo, linked_issue or item.number)

        if mergeable == "MERGEABLE":
            self._log(state, "auto_merge", f"Squash-merging approved PR {item.repo}#{item.number}")
            self.gh.squash_merge(item.repo, item.number)
            state.get("item_history", {}).pop(hist_key, None)
            state.get("parked", {}).pop(hist_key, None)
            self._persist(state)
            return

        if mergeable == "CONFLICTING":
            self._log(
                state,
                "merge_conflict",
                f"Approved PR {item.repo}#{item.number} has merge conflicts; sending back to needs-maker.",
            )
            hist = state.setdefault("item_history", {}).setdefault(hist_key, {})
            hist["is_conflict_delta"] = True
            self.gh.comment(
                item.repo,
                "pr",
                item.number,
                "Runner merge gate: this approved PR has a merge conflict with the default branch. "
                "Flipping back to `needs-maker` to rebase, resolve mechanical conflicts, and re-run tests "
                "(Checker will perform a delta review). If this is a semantic conflict, escalate with `NEEDS-NICK`.",
            )
            self.gh.flip_label(item.repo, "pr", item.number, "approved", "needs-maker")
            self._persist(state)
            return

        # UNKNOWN -> GitHub still computing mergeability; check again next cycle
        self._log(state, "merge_pending", f"PR {item.repo}#{item.number} mergeability is {mergeable}; waiting.")

    def _handle_maker_round(
        self, config: RunnerConfig, state: dict[str, Any], wr: WatchedRepo, item: QueueItem
    ) -> None:
        default_branch = self.gh.get_default_branch(item.repo)
        is_pr = item.kind == "pr"
        pr_number: int | None = item.number if is_pr else None
        issue_number = extract_linked_issue(item.body, item.head_branch) if is_pr else item.number
        if issue_number is None:
            issue_number = item.number
        hist_key = item_key(item.repo, issue_number)
        hist = state.setdefault("item_history", {}).setdefault(hist_key, {})
        assignment = self._get_or_lock_assignment(config, state, hist_key)
        is_fast_lane = ("fast-lane" in item.labels) or bool(hist.get("is_fast_lane"))
        hist["is_fast_lane"] = is_fast_lane

        # Preflight BOTH sides before Round 1 (or maker-only for fast-lane / fix rounds)
        preflight_list = [assignment["maker"]]
        if not is_pr and not is_fast_lane:
            preflight_list.append(assignment["checker"])
        can_go, _ = self._preflight_agents(
            state, preflight_list, hist_key, item.repo, item.kind, item.number, assignment
        )
        if not can_go:
            return

        branch = item.head_branch if (is_pr and item.head_branch) else f"mc/issue-{issue_number}"
        try:
            cwd = git_ops.prepare_maker_branch(
                item.repo, default_branch, branch, existing_pr=is_pr, home=self.home
            )
        except Exception as exc:
            self._log(state, "git_dirty", f"Maker workspace error on {item.repo}#{item.number}: {exc}")
            self.gh.comment(item.repo, item.kind, item.number, f"Runner halted (workspace guard): {exc}")
            self.gh.flip_label(item.repo, item.kind, item.number, "needs-maker", "needs-nick")
            return

        issue_data = self.gh.get_issue(item.repo, issue_number) if is_pr else {
            "title": item.title,
            "body": item.body,
        }
        latest_review = ""
        conflict_notice = ""
        if is_pr:
            pr_data = self.gh.get_pr(item.repo, item.number)
            comments = pr_data.get("comments") or []
            if comments:
                latest_review = str(comments[-1].get("body") or "")
            if hist.get("is_conflict_delta"):
                conflict_notice = (
                    "This PR was previously approved but hit a merge conflict with the default branch. "
                    "Rebase onto the latest default branch, resolve mechanical conflicts, and re-run all tests. "
                    "If this is a semantic conflict, escalate with MAKER_STATUS: NEEDS-NICK."
                )

        round_num = int(hist.get("verdicts_count", 0)) + 1
        prompt = adapters.build_maker_prompt(
            repo=item.repo,
            default_branch=default_branch,
            issue_number=issue_number,
            issue_title=str(issue_data.get("title", item.title)),
            issue_body=str(issue_data.get("body", item.body)),
            round_num=round_num,
            pr_number=pr_number,
            latest_checker_review=latest_review,
            conflict_notice=conflict_notice,
        )

        state["runner"]["status"] = "running"
        state["runner"]["status_reason"] = f"Maker ({assignment['maker']}) on {item.repo}#{item.number}"
        state["in_flight"] = {
            "repo": item.repo,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "branch": branch,
            "round": round_num,
            "role": "maker",
            "locked_assignment": assignment,
            "started_at": utc_now_iso(),
            "pid": None,
            "interruptions": int(hist.get("interruptions", 0)),
        }
        self._log(state, "maker_start", f"Launching maker {assignment['maker']} on {item.repo}#{item.number}", round=round_num)

        def on_pid(pid: int) -> None:
            if isinstance(state.get("in_flight"), dict):
                state["in_flight"]["pid"] = pid
                self._persist(state)

        result, deferred_gui = self._run_with_agy_account(
            state,
            assignment["maker"],
            lambda: self.agent_runner(
                assignment["maker"],
                "maker",
                prompt,
                cwd,
                config.maker_timeout_seconds,
                on_pid,
            ),
        )
        state["in_flight"] = None
        if deferred_gui or result is None:
            self._persist(state)
            return

        self._record_post_round_quota(state, assignment["maker"], hist_key, "maker")
        status = adapters.parse_maker_status(result.response_text)
        self._log(
            state,
            "maker_done",
            f"Maker finished on {item.repo}#{item.number} (ok={result.ok}, status={status})",
            exit_code=result.exit_code,
            timed_out=result.timed_out,
        )

        if not result.ok or status == "NEEDS-NICK":
            reason = result.error or "Maker escalated with MAKER_STATUS: NEEDS-NICK"
            self.gh.comment(item.repo, item.kind, item.number, f"Runner escalation after Maker round: {reason}")
            self.gh.flip_label(item.repo, item.kind, item.number, "needs-maker", "needs-nick")
            return

        # Find the PR opened/updated on mc/issue-<n>
        pr_info = self.gh.get_pr(item.repo, pr_number) if pr_number else self.gh.find_open_pr_for_branch(item.repo, branch)
        if not pr_info:
            self.gh.comment(
                item.repo,
                item.kind,
                item.number,
                f"Runner escalation: Maker completed but no open PR was found for branch `{branch}`.",
            )
            self.gh.flip_label(item.repo, item.kind, item.number, "needs-maker", "needs-nick")
            return

        found_pr_num = int(pr_info["number"])
        hist["interruptions"] = 0

        if is_fast_lane:
            # Fast lane: verify tests pass independently, then mark approved directly (skip checker)
            test_cmd = git_ops.detect_test_command(cwd, wr.test_command)
            if test_cmd:
                passed, out = git_ops.run_test_command(cwd, test_cmd)
                if not passed:
                    self.gh.comment(
                        item.repo,
                        "pr",
                        found_pr_num,
                        f"Runner fast-lane verification failed (`{test_cmd}`). Escalating to `needs-nick`.\n\n```text\n{out[-2000:]}\n```",
                    )
                    self.gh.add_label(item.repo, "pr", found_pr_num, "needs-nick")
                    if not is_pr:
                        self.gh.remove_label(item.repo, "issue", issue_number, "needs-maker")
                    else:
                        self.gh.remove_label(item.repo, "pr", found_pr_num, "needs-maker")
                    return
            self.gh.add_label(item.repo, "pr", found_pr_num, "approved")
            if not is_pr:
                self.gh.remove_label(item.repo, "issue", issue_number, "needs-maker")
            else:
                self.gh.remove_label(item.repo, "pr", found_pr_num, "needs-maker")
            self._log(state, "fast_lane_approved", f"Fast-lane PR {item.repo}#{found_pr_num} passed tests -> approved")
            return

        # Standard lane: flip to needs-checker
        self.gh.add_label(item.repo, "pr", found_pr_num, "needs-checker")
        if not is_pr:
            self.gh.remove_label(item.repo, "issue", issue_number, "needs-maker")
        else:
            self.gh.remove_label(item.repo, "pr", found_pr_num, "needs-maker")
        self._log(state, "handoff", f"Flipped {item.repo}#{found_pr_num} -> needs-checker")

    def _handle_checker_round(
        self, config: RunnerConfig, state: dict[str, Any], item: QueueItem
    ) -> None:
        default_branch = self.gh.get_default_branch(item.repo)
        pr_data = self.gh.get_pr(item.repo, item.number)
        head_branch = str(pr_data.get("headRefName") or item.head_branch)
        linked_issue = extract_linked_issue(str(pr_data.get("body") or item.body), head_branch)
        hist_key = item_key(item.repo, linked_issue or item.number)
        hist = state.setdefault("item_history", {}).setdefault(hist_key, {})
        assignment = self._get_or_lock_assignment(config, state, hist_key)

        can_go, _ = self._preflight_agents(
            state, [assignment["checker"]], hist_key, item.repo, "pr", item.number, assignment
        )
        if not can_go:
            return

        cwd = git_ops.prepare_checker_checkout(item.repo, head_branch, home=self.home)
        issue_data = self.gh.get_issue(item.repo, linked_issue) if linked_issue else {
            "title": str(pr_data.get("title", item.title)),
            "body": "(no linked issue found)",
        }
        round_num = int(hist.get("verdicts_count", 0)) + 1
        prompt = adapters.build_checker_prompt(
            repo=item.repo,
            default_branch=default_branch,
            issue_number=linked_issue or item.number,
            issue_title=str(issue_data.get("title", "")),
            issue_body=str(issue_data.get("body", "")),
            pr_number=item.number,
            pr_title=str(pr_data.get("title", item.title)),
            pr_body=str(pr_data.get("body", item.body)),
            round_num=round_num,
            is_conflict_delta=bool(hist.get("is_conflict_delta")),
        )

        state["runner"]["status"] = "running"
        state["runner"]["status_reason"] = f"Checker ({assignment['checker']}) on {item.repo}#{item.number}"
        state["in_flight"] = {
            "repo": item.repo,
            "issue_number": linked_issue,
            "pr_number": item.number,
            "branch": head_branch,
            "round": round_num,
            "role": "checker",
            "locked_assignment": assignment,
            "started_at": utc_now_iso(),
            "pid": None,
            "interruptions": int(hist.get("interruptions", 0)),
        }
        self._log(state, "checker_start", f"Launching checker {assignment['checker']} on {item.repo}#{item.number}", round=round_num)

        def on_pid(pid: int) -> None:
            if isinstance(state.get("in_flight"), dict):
                state["in_flight"]["pid"] = pid
                self._persist(state)

        result, deferred_gui = self._run_with_agy_account(
            state,
            assignment["checker"],
            lambda: self.agent_runner(
                assignment["checker"],
                "checker",
                prompt,
                cwd,
                config.checker_timeout_seconds,
                on_pid,
            ),
        )
        state["in_flight"] = None
        if deferred_gui or result is None:
            self._persist(state)
            return

        # Enforce read-only checker contract: discard any modified files and flag in PR
        dirty_files = git_ops.enforce_checker_readonly(cwd)
        if dirty_files:
            self._log(
                state,
                "checker_modified_files",
                f"Checker modified {len(dirty_files)} file(s) on {item.repo}#{item.number}; discarded.",
                files=dirty_files,
            )
            self.gh.comment(
                item.repo,
                "pr",
                item.number,
                "Runner guardrail warning: Checker modified files in its checkout. "
                "All changes were discarded:\n" + "\n".join(f"- `{f}`" for f in dirty_files),
            )

        self._record_post_round_quota(state, assignment["checker"], hist_key, "checker")

        verdict = adapters.parse_verdict(result.response_text)
        if verdict is None:
            # Fallback: check the most recent PR comment in case the checker posted it there
            refreshed = self.gh.get_pr(item.repo, item.number)
            comments = refreshed.get("comments") or []
            if comments:
                verdict = adapters.parse_verdict(str(comments[-1].get("body") or ""))

        self._log(
            state,
            "checker_done",
            f"Checker finished on {item.repo}#{item.number} (ok={result.ok}, verdict={verdict})",
            exit_code=result.exit_code,
            timed_out=result.timed_out,
        )

        if not result.ok or verdict is None:
            retries = int(hist.get("unparseable_retries", 0))
            if retries < 1:
                hist["unparseable_retries"] = retries + 1
                self._log(
                    state,
                    "verdict_retry",
                    f"Unparseable/failed checker verdict on {item.repo}#{item.number}; will re-run once.",
                )
                return
            self.gh.comment(
                item.repo,
                "pr",
                item.number,
                "Runner escalation: Checker returned an unparseable verdict twice. Flipping to `needs-nick`.",
            )
            self.gh.flip_label(item.repo, "pr", item.number, "needs-checker", "needs-nick")
            return

        hist["unparseable_retries"] = 0
        hist["interruptions"] = 0
        hist["is_conflict_delta"] = False

        if verdict == "APPROVED":
            self.gh.flip_label(item.repo, "pr", item.number, "needs-checker", "approved")
            self._log(state, "verdict_approved", f"PR {item.repo}#{item.number} -> approved")
            return

        if verdict == "NEEDS-NICK":
            self.gh.flip_label(item.repo, "pr", item.number, "needs-checker", "needs-nick")
            self._log(state, "verdict_needs_nick", f"PR {item.repo}#{item.number} -> needs-nick")
            return

        # VERDICT: DEFECTS — enforce 3-round cap
        verdicts_count = int(hist.get("verdicts_count", 0)) + 1
        hist["verdicts_count"] = verdicts_count
        if verdicts_count >= MAX_DEFECT_ROUNDS:
            self.gh.comment(
                item.repo,
                "pr",
                item.number,
                f"Runner guardrail: reached the {MAX_DEFECT_ROUNDS}-round defect cap. Escalating to `needs-nick`.",
            )
            self.gh.flip_label(item.repo, "pr", item.number, "needs-checker", "needs-nick")
            self._log(state, "round_cap_reached", f"PR {item.repo}#{item.number} hit {MAX_DEFECT_ROUNDS} defect rounds -> needs-nick")
            return

        self.gh.flip_label(item.repo, "pr", item.number, "needs-checker", "needs-maker")
        self._log(state, "verdict_defects", f"PR {item.repo}#{item.number} defects (round {verdicts_count}/{MAX_DEFECT_ROUNDS}) -> needs-maker")

    def run_once(self) -> dict[str, Any]:
        """Execute a single poll-and-dispatch cycle."""
        state = load_state(self.home)
        state["runner"]["pid"] = os.getpid()
        state["runner"]["last_poll_at"] = utc_now_iso()
        state["runner"]["status"] = "idle"
        state["runner"]["status_reason"] = ""

        try:
            config = load_config(self.home)
        except Exception as exc:
            state["runner"]["status"] = "error"
            state["runner"]["status_reason"] = str(exc)
            self._log(state, "config_error", str(exc))
            return state

        self._handle_crash_recovery(state)
        applied = apply_reassign_requests(config, state)
        if applied:
            self._log(state, "reassign_applied", f"Applied dashboard reassignment to: {applied}")

        queue_entries, _ = self._build_global_queue(config, state)
        if not queue_entries:
            self._persist(state)
            return state

        # One active PR at a time: pick the first actionable non-parked item in FIFO order
        for wr, item in queue_entries:
            if item.action_label == "approved":
                self._handle_approved_pr(state, item)
                break
            if item.action_label == "needs-checker":
                self._handle_checker_round(config, state, item)
                break
            if item.action_label == "needs-maker":
                self._handle_maker_round(config, state, wr, item)
                break

        if state["runner"]["status"] == "running":
            state["runner"]["status"] = "idle"
            state["runner"]["status_reason"] = ""
        self._persist(state)
        return state

    def run_forever(self, replace: bool = False) -> None:
        with RunnerLock(self.home, replace=replace):
            while True:
                try:
                    self.run_once()
                    cfg = load_config(self.home)
                    sleep_s = cfg.poll_interval_seconds
                except KeyboardInterrupt:
                    break
                except Exception as exc:
                    state = load_state(self.home)
                    state["runner"]["status"] = "error"
                    state["runner"]["status_reason"] = str(exc)
                    self._log(state, "loop_error", str(exc))
                    sleep_s = 60
                time.sleep(sleep_s)
