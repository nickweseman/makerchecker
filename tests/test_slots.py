"""Acceptance tests for parallel slots, the CI watcher, and per-item worktrees."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from runner import accounts, adapters, ci, config, git_ops, loop, quota, state
from runner.github_ops import QueueItem

A, B, C = "o/alpha", "o/beta", "o/gamma"
AGY1, AGY2, AGY3, AGY4 = [a for a in config.VALID_AGENTS if config.is_agy_agent(a)]
SHA = "a" * 40
NOT_ACQUIRED = "The job was not acquired by Runner of type hosted even after multiple attempts"
SUPERSEDED = "Canceling since a higher priority waiting request for ios-refs/pull/6/merge exists"


def run_json(run_id: int, status: str = "completed", conclusion: str | None = "success", attempt: int = 1, **kw) -> dict:
    return {"id": run_id, "name": "iOS", "status": status, "conclusion": conclusion, "run_attempt": attempt,
            "workflow_id": 7, "head_sha": SHA, "head_branch": "mc/issue-1", "event": "pull_request",
            "html_url": f"https://example.test/runs/{run_id}", **kw}


def job_json(job_id: int, name: str, conclusion: str, steps: list[tuple[str, str]] = ()) -> dict:
    return {"id": job_id, "name": name, "conclusion": conclusion, "html_url": f"https://example.test/jobs/{job_id}",
            "steps": [{"name": n, "conclusion": c} for n, c in steps]}


class StatefulGitHub:
    """In-memory GitHub whose labels really move, so whole flows can be driven through polls."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.items: dict[tuple[str, int], dict] = {}
        self.comments: list[tuple[str, int, str]] = []
        self.merged: list[tuple[str, int]] = []
        self.runs: dict[int, dict] = {}
        self.jobs: dict[int, list[dict]] = {}
        self.annotations: dict[int, list[str]] = {}
        self.logs: dict[int, str] = {}
        self.reruns: list[int] = []
        self.checks: list[dict] = []
        self.has_ci = False
        self.merge_pins: list[str] = []
        self.clock = 0

    def add(self, repo: str, number: int, kind: str, *labels: str, branch: str = "", body: str = "A1: works") -> None:
        self.clock += 1
        self.items[(repo, number)] = {
            "number": number, "kind": kind, "title": f"T{number}", "body": body, "state": "OPEN", "labels": set(labels),
            "headRefName": branch, "headRefOid": SHA, "mergeable": "MERGEABLE", "at": f"2026-12-30T00:00:{self.clock:02d}Z",
        }

    def labels(self, repo: str, number: int) -> set[str]:
        return self.items[(repo, number)]["labels"]

    def _view(self, repo: str, number: int) -> dict:
        it = self.items[(repo, number)]
        return {**it, "labels": [{"name": l} for l in it["labels"]],
                "comments": [{"body": b} for r, n, b in self.comments if (r, n) == (repo, number)]}

    get_issue = get_pr = _view

    def ensure_labels(self, repo: str) -> list[str]:
        return []

    def get_default_branch(self, repo: str) -> str:
        return "master"

    def list_actionable_items(self, repo: str) -> list[QueueItem]:
        out = []
        with self.lock:
            for (r, n), it in self.items.items():
                action = next((l for l in ("approved", "needs-checker", "needs-maker") if l in it["labels"]), None)
                if r == repo and it["state"] == "OPEN" and action and not config.HOLD_LABELS & it["labels"]:
                    out.append(QueueItem(r, it["kind"], n, it["title"], it["body"], sorted(it["labels"]), action,
                                         it["at"], it["headRefName"]))
        return out

    def find_open_pr_for_branch(self, repo: str, branch: str) -> dict | None:
        for (r, n), it in list(self.items.items()):
            if r == repo and it["kind"] == "pr" and it["headRefName"] == branch and it["state"] == "OPEN":
                return self._view(r, n)
        return None

    def add_label(self, repo: str, kind: str, number: int, label: str) -> None:
        with self.lock:
            self.labels(repo, number).add(label)

    def remove_label(self, repo: str, kind: str, number: int, label: str) -> None:
        with self.lock:
            self.labels(repo, number).discard(label)

    def flip_label(self, repo: str, kind: str, number: int, old: str, new: str) -> None:
        self.remove_label(repo, kind, number, old)
        self.add_label(repo, kind, number, new)

    def comment(self, repo: str, kind: str, number: int, body: str) -> None:
        self.comments.append((repo, number, body))

    def list_check_runs(self, repo: str, sha: str) -> list[dict]:
        return self.checks

    def has_active_workflows(self, repo: str) -> bool:
        return self.has_ci

    def squash_merge(self, repo: str, number: int, head_sha: str = "") -> None:
        self.merge_pins.append(head_sha)
        self.merged.append((repo, number))
        self.items[(repo, number)]["state"] = "MERGED"

    def list_needs_nick(self, repo: str) -> list[dict]:
        return [{"number": n, "kind": it["kind"], "title": it["title"], "url": f"https://example.test/{r}/{n}"}
                for (r, n), it in self.items.items()
                if r == repo and it["state"] == "OPEN" and "needs-nick" in it["labels"]]

    def last_labeled_at(self, repo: str, number: int, label: str) -> str:
        return config.utc_now_iso()

    def get_comments(self, repo: str, kind: str, number: int) -> list[dict]:
        return self._view(repo, number)["comments"]

    def list_open_items(self, repo: str) -> list[dict]:
        with self.lock:
            return [{"kind": it["kind"], "number": n, "title": it["title"], "body": it["body"], "labels": sorted(it["labels"]),
                     "url": f"https://example.test/{r}/{n}", "branch": it["headRefName"]}
                    for (r, n), it in self.items.items() if r == repo and it["state"] == "OPEN"]

    def merge_commit(self, repo: str, pr_number: int) -> str:
        return SHA

    def get_branch_sha(self, repo: str, branch: str) -> str:
        pr = self.find_open_pr_for_branch(repo, branch)
        if pr and pr.get("headRefOid"):
            return str(pr["headRefOid"])
        return SHA

    def get_run(self, repo: str, run_id: int) -> dict | None:
        return self.runs.get(run_id)

    def list_runs_for_sha(self, repo: str, sha: str) -> list[dict]:
        return sorted((r for r in self.runs.values() if r["head_sha"] == sha), key=lambda r: -r["id"])

    def get_run_jobs(self, repo: str, run_id: int) -> list[dict]:
        return self.jobs.get(run_id, [])

    def get_job_annotations(self, repo: str, job_id: int) -> list[str]:
        return self.annotations.get(job_id, [])

    def get_job_log(self, repo: str, job_id: int) -> str:
        return self.logs.get(job_id, "")

    def rerun_failed_jobs(self, repo: str, run_id: int) -> None:
        self.reruns.append(run_id)


class EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.gh = StatefulGitHub()
        self.sessions: list[tuple[str, str, str]] = []  # (agent, role, repo)
        self.prompts: list[str] = []
        self.reply = {"maker": "MAKER_STATUS: READY", "checker": "VERDICT: APPROVED"}
        self.hold: dict[str, threading.Event] = {}  # repo -> its agent blocks until set
        self.hold_roles: dict[tuple[str, str], threading.Event] = {}  # (repo, role) -> blocks until set
        self.running: dict[str, int] = {}
        self.max_running: dict[str, int] = {}
        self.writers_running: dict[str, int] = {}
        self.max_writers_running: dict[str, int] = {}
        self.max_total = 0
        self.lock = threading.Lock()
        self.low: dict[str, quota.QuotaCheckResult] = {}
        self.quota_calls: list[tuple[str, bool]] = []
        self.active = AGY1.split(":")[1]
        self.gui = False
        self.write_config()
        for name, value in {
            "prepare_maker_worktree": lambda repo, *a, **k: (self.home, None),
            "prepare_checker_checkout": lambda *a, **k: self.home,
            "enforce_checker_readonly": lambda cwd: [],
        }.items():
            p = mock.patch.object(git_ops, name, side_effect=value)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        self.eng = self.make_engine()
        self.addCleanup(self.release_all)

    def release_all(self) -> None:
        for e in self.hold.values():
            e.set()
        for e in self.hold_roles.values():
            e.set()
        self.eng.wait_for_slots()

    def write_config(self, **kw) -> None:
        cfg = config.RunnerConfig(
            **{"maker": "claude", "checker": AGY1, "quota_refresh_minutes": 0, "second_opinion": False,
               "watched_repos": [config.WatchedRepo(repo=r) for r in (A, B, C)], **kw}
        )
        self.assertEqual(cfg.validate(), [])
        config.atomic_write_json(config.get_config_path(self.home), cfg.to_dict())

    def check_quota(self, agent: str, allow_switch: bool) -> quota.QuotaCheckResult:
        self.quota_calls.append((agent, allow_switch))
        return self.low.get(agent) or quota.QuotaCheckResult(agent, True, windows=[quota.QuotaWindow("5h", 90.0)])

    def switch(self, email: str) -> str:
        previous, self.active = self.active, email
        return previous

    def restore(self, email: str | None) -> bool:
        self.active = email
        return True

    def agent(self, agent, role, prompt, cwd, timeout, on_pid) -> adapters.AgentRunResult:
        repo = next(r for r in (A, B, C) if f"`{r}`" in prompt)
        with self.lock:
            self.sessions.append((agent, role, repo))
            self.prompts.append(prompt)
            self.running[repo] = self.running.get(repo, 0) + 1
            self.max_running[repo] = max(self.max_running.get(repo, 0), self.running[repo])
            if role != "checker":
                self.writers_running[repo] = self.writers_running.get(repo, 0) + 1
                self.max_writers_running[repo] = max(self.max_writers_running.get(repo, 0), self.writers_running[repo])
            self.max_total = max(self.max_total, sum(self.running.values()))
        on_pid(os.getpid())
        if (repo, role) in self.hold_roles:
            self.hold_roles[(repo, role)].wait(10)
        elif repo in self.hold:
            self.hold[repo].wait(10)
        with self.lock:
            self.running[repo] -= 1
            if role != "checker":
                self.writers_running[repo] -= 1
        return adapters.AgentRunResult(True, agent, role, self.reply[role], 0)

    def make_engine(self) -> loop.RunnerEngine:
        return loop.RunnerEngine(
            home=self.home, gh=self.gh, quota_checker=self.check_quota, agent_runner=self.agent,
            gui_detector=lambda: accounts.GuiStatus(self.gui, int(self.gui), [], 0),
            active_agy_getter=lambda: self.active, agy_switcher=self.switch, agy_restorer=self.restore,
        )

    def tick(self) -> dict:
        """One poll, then wait for sessions that are not being held."""
        self.eng.tick()
        self.settle()
        return self.eng.state

    def settle(self) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.eng._lock:
                blocked = [
                    e
                    for e in self.eng.state["slots"].values()
                    if e.get("pid")
                    and (
                        ((e["repo"], e["role"]) in self.hold_roles and not self.hold_roles[(e["repo"], e["role"])].is_set())
                        or (e["repo"] in self.hold and not self.hold[e["repo"]].is_set())
                    )
                ]
                busy = len(self.eng._threads) - len(blocked)
            if not busy:
                return
            time.sleep(0.005)
        self.fail("sessions did not settle")

    def held(self, *repos: str) -> None:
        for r in repos:
            self.hold[r] = threading.Event()

    def held_role(self, repo: str, role: str) -> threading.Event:
        ev = threading.Event()
        self.hold_roles[(repo, role)] = ev
        return ev

    def no_retry_wait(self) -> None:
        """Pretend the wait before the last try is over."""
        for hist in self.eng.state["item_history"].values():
            hist["retry_after"] = ""

    def events(self, name: str) -> list[dict]:
        return [e for e in self.eng.logger.tail if e["event"] == name]

    def start_ci_wait(self, *labels: str, run_id: int = 1000001) -> None:
        """Maker finishes issue 1 in repo A with an open PR 2 and exits CI_PENDING."""
        self.gh.add(A, 1, "issue", "needs-maker", *labels)
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.reply["maker"] = f"done\nCI_BRANCH: mc/issue-1\nCI_PR: 2\nCI_RUNS: {run_id}\nMAKER_STATUS: CI_PENDING"
        self.tick()


class TestCiPending(EngineCase):
    def test_a1_ci_wait_frees_slot_and_other_repo_starts(self) -> None:
        self.write_config(max_slots=1)
        self.gh.runs[1000001] = run_json(1000001, "in_progress", None)
        self.gh.add(B, 5, "issue", "needs-maker")
        self.gh.items[(B, 5)]["at"] = "2026-12-30T01:00:00Z"  # labeled later, so A goes first
        self.start_ci_wait()
        st = self.eng.state
        self.assertEqual([s[2] for s in self.sessions], [A])
        self.assertEqual(st["slots"], {})
        self.assertEqual(st["ci_pending"][f"{A}#1"]["reported_run_ids"], [1000001])
        self.assertEqual(self.gh.labels(A, 1), set())
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})

        self.held(B)
        st = self.tick()  # repo fairness: B gets the single slot while A's PR waits for a slot + CI
        self.assertEqual([s[2] for s in self.sessions], [A, B])
        self.assertEqual(st["ci_pending"][f"{A}#1"]["runs"][0]["outcome"], "pending")
        self.assertEqual([e["repo"] for e in st["slots"].values()], [B])
        order = [e["event"] for e in self.eng.logger.tail if e["event"] in ("maker_start", "ci_pending")]
        self.assertEqual(order[:3], ["maker_start", "ci_pending", "maker_start"])

    def test_green_ci_goes_to_checker_then_merges(self) -> None:
        self.gh.runs[1000001] = run_json(1000001)
        self.start_ci_wait()
        self.assertEqual(self.gh.labels(A, 1), set())
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        st = self.tick()  # CI green + checker approves in parallel
        self.assertEqual(st["ci_pending"], {})
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.tick()  # merge
        self.assertEqual(self.gh.merged, [(A, 2)])
        self.assertEqual([s[1] for s in self.sessions], ["maker", "checker"])

    def test_a2_capacity_cancellation_reruns_three_times_then_needs_nick(self) -> None:
        self.start_ci_wait()
        self.gh.jobs[1000001] = [job_json(11, "phone-simulator", "cancelled"), job_json(12, "ipa", "success", [("Build", "success")])]
        self.gh.annotations[11] = [NOT_ACQUIRED]
        for attempt in (1, 2, 3):
            self.gh.runs[1000001] = run_json(1000001, conclusion="cancelled", attempt=attempt)
            self.tick()
            self.tick()  # same attempt still showing: must not re-run twice
            self.assertEqual(len(self.gh.reruns), attempt)
            self.assertNotIn("needs-nick", self.gh.labels(A, 2))
        self.gh.runs[1000001] = run_json(1000001, conclusion="cancelled", attempt=4)
        st = self.tick()
        self.assertEqual(self.gh.reruns, [1000001] * 3)
        self.assertEqual(self.gh.labels(A, 2), {"ci-blocked"})
        self.assertEqual(st["ci_pending"], {})
        evidence = self.gh.comments[-1][2]
        self.assertIn(NOT_ACQUIRED, evidence)
        self.assertIn("attempt 4", evidence)
        self.assertEqual(self.gh.merged, [])

    def test_a3_real_failure_requeues_maker_with_step_and_log(self) -> None:
        self.gh.runs[1000001] = run_json(1000001, conclusion="failure")
        self.gh.jobs[1000001] = [
            job_json(21, "phone-simulator", "failure", [("Set up job", "success"), ("Phone tests", "failure")]),
            job_json(22, "watch-simulator", "cancelled"),  # capacity in the same run: the real failure wins
        ]
        self.gh.annotations[22] = [NOT_ACQUIRED]
        self.gh.logs[21] = (
            "2026-12-30T00:50:09.10Z \x1b[31mXCTAssertEqual failed: 3 is not 4\x1b[0m\n"
            "2026-12-30T00:50:10.14Z ##[error]Process completed with exit code 1.\n"
            "2026-12-30T00:50:11.00Z Cleaning up orphan processes\n"
        )
        self.start_ci_wait()
        self.tick()  # CI failure flips PR 2 back to needs-maker
        self.tick()  # maker runs round 2 with CI feedback
        self.assertEqual(self.gh.reruns, [])
        self.assertEqual([s[1] for s in self.sessions], ["maker", "maker"])
        comment = next(c for c in self.gh.comments if c[:2] == (A, 2))[2]
        for text in (self.prompts[1], comment):
            self.assertIn("phone-simulator", text)
            self.assertIn("Phone tests", text)
            self.assertIn("XCTAssertEqual failed: 3 is not 4\n##[error]Process completed", text)
            self.assertNotIn("Cleaning up orphan", text)
        self.assertIn("- **Existing PR:** `#2`", self.prompts[1])
        self.assertTrue(self.prepare_maker_worktree.call_args.kwargs["resume"])  # keeps the pushed work

    def test_repeated_ci_failures_escalate(self) -> None:
        self.write_config(max_ci_fix_rounds=2)
        self.gh.runs[1000001] = run_json(1000001, conclusion="failure")
        self.gh.jobs[1000001] = [job_json(21, "tests", "failure", [("Run", "failure")])]
        self.start_ci_wait()
        self.tick()  # failure 1 -> flips PR 2 to needs-maker
        self.tick()  # maker round 2 exits CI_PENDING
        self.tick()  # failure 2 -> escalates PR 2 to needs-nick
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(self.gh.labels(A, 2), {"needs-nick"})

    def test_a6_restart_resumes_watching(self) -> None:
        self.gh.runs[1000001] = run_json(1000001, "in_progress", None)
        self.start_ci_wait()
        self.tick()  # checker runs in parallel and approves while CI is still pending
        self.assertEqual([s[1] for s in self.sessions], ["maker", "checker"])
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertEqual(self.gh.merged, [])
        self.eng = self.make_engine()  # new process: only state.json carries over
        self.assertIn(f"{A}#1", self.eng.state["ci_pending"])
        self.tick()
        self.assertEqual(len(self.sessions), 2)  # not relaunched
        self.assertEqual(self.gh.merged, [])
        self.gh.runs[1000001] = run_json(1000001)
        self.tick()
        self.assertEqual(self.gh.merged, [(A, 2)])

    def test_fast_lane_after_green_ci_runs_tests_and_skips_checker(self) -> None:
        self.write_config(watched_repos=[config.WatchedRepo(repo=A, test_command="run-tests")])
        self.gh.runs[1000001] = run_json(1000001)
        self.start_ci_wait("fast-lane")
        with mock.patch.object(git_ops, "run_test_command", return_value=(True, "ok")) as tests:
            st = self.tick()
        tests.assert_called_once()
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertEqual(st["ci_pending"], {})
        self.tick()
        self.assertEqual(self.gh.merged, [(A, 2)])
        self.assertEqual([s[1] for s in self.sessions], ["maker"])

    def test_nick_pulling_the_item_stops_the_watch(self) -> None:
        self.gh.runs[1000001] = run_json(1000001, "in_progress", None)
        self.start_ci_wait()
        self.gh.flip_label(A, "pr", 2, "needs-checker", "needs-nick")
        self.assertEqual(self.tick()["ci_pending"], {})

    def test_missing_run_ids_are_found_and_superseded_run_is_replaced(self) -> None:
        self.start_ci_wait(run_id=0)
        self.gh.runs[1000001] = run_json(1000001, "in_progress", None)
        st = self.tick()
        self.assertEqual(st["ci_pending"][f"{A}#1"]["run_ids"], [1000001])
        self.gh.runs[1000001] = run_json(1000001, conclusion="cancelled")
        self.gh.jobs[1000001] = [job_json(31, "ipa", "cancelled")]
        self.gh.annotations[31] = [SUPERSEDED]
        self.gh.runs[1000002] = run_json(1000002, "in_progress", None)
        st = self.tick()
        self.assertEqual(st["ci_pending"][f"{A}#1"]["run_ids"], [1000002])
        self.assertEqual(self.gh.reruns, [])


class TestSlots(EngineCase):
    def test_a4_repos_run_together_but_one_repo_never_overlaps(self) -> None:
        self.held(A, B)
        for repo, number in ((A, 1), (A, 2), (B, 3), (B, 4)):
            self.gh.add(repo, number, "issue", "needs-maker")
            self.gh.add(repo, number + 10, "pr", branch=f"mc/issue-{number}", body=f"Closes #{number}")
        st = self.tick()
        self.assertEqual(sorted(e["repo"] for e in st["slots"].values()), [A, B])
        self.assertEqual(st["runner"]["status"], "running")
        waiting = {(q["repo"], q["number"]): q["waiting_reason"] for q in st["queue"]}
        self.assertEqual(set(waiting), {(A, 2), (B, 4)})
        self.assertIn("Repo busy", waiting[(A, 2)])
        self.tick()  # polling again must not double up
        self.assertEqual(len(self.sessions), 2)
        for e in self.hold.values():
            e.set()
        for _ in range(12):
            self.tick()
        self.assertEqual(len(self.gh.merged), 4)
        self.assertEqual(self.max_writers_running, {A: 1, B: 1})
        self.assertGreaterEqual(self.max_total, 2)

    def test_slot_limit_fast_lane_first_and_repo_fairness(self) -> None:
        self.write_config(max_slots=1)
        for n in (1, 2, 3):
            self.gh.add(A, n, "issue", "needs-maker")
        self.gh.add(B, 4, "issue", "needs-maker")
        self.gh.add(C, 5, "issue", "needs-maker", "fast-lane")
        self.reply["maker"] = "MAKER_STATUS: NEEDS-NICK"
        for _ in range(5):
            self.tick()
        self.assertEqual([s[2] for s in self.sessions], [C, A, B, A, A])  # B does not wait for all of A

    def test_needs_nick_frees_the_slot(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.reply["maker"] = "MAKER_STATUS: NEEDS-NICK"
        st = self.tick()
        self.assertEqual(st["slots"], {})
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})
        self.tick()
        self.assertEqual(len(self.sessions), 1)

    def test_merge_waits_for_running_session_in_same_repo(self) -> None:
        self.held(A)
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        self.gh.add(A, 9, "pr", "approved", branch="mc/issue-8", body="Closes #8")
        st = self.tick()
        self.assertEqual(self.gh.merged, [])
        self.assertIn("Waiting to merge", st["queue"][0]["waiting_reason"])
        self.hold[A].set()
        self.settle()
        self.tick()
        self.assertEqual(self.gh.merged, [(A, 9)])

    def test_live_session_of_previous_runner_keeps_its_repo_reserved(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.eng.state["slots"] = {"1": {
            "slot": 1, "repo": A, "issue_number": 1, "pr_number": None, "role": "maker", "pid": os.getppid(),
            "started_at": config.utc_now_iso(), "locked_assignment": {"maker": AGY1, "checker": "claude"}}}
        self.eng.tick()
        self.assertEqual(self.sessions, [])
        self.assertFalse(self.eng.agy.is_free_for(AGY2.split(":")[1]))
        self.eng.state["slots"]["1"]["pid"] = 9999999  # it ended
        self.tick()
        self.assertEqual([s[0] for s in self.sessions], [AGY1])  # relaunched once, same account
        self.assertTrue(self.eng.agy.is_free_for(AGY2.split(":")[1]))

    def test_failed_session_counts_as_one_interruption_and_escalates_after_three(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        real, self.eng.agent_runner = self.eng.agent_runner, mock.Mock(
            side_effect=lambda *a: (a[5](123), (_ for _ in ()).throw(RuntimeError("boom"))))
        self.tick()
        self.assertEqual(self.eng.state["item_history"][f"{A}#1"]["interruptions"], 1)
        self.tick()
        self.assertEqual(self.gh.labels(A, 1), {"needs-maker"})
        self.tick()
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})


class TestAccountPool(EngineCase):
    def low_quota(self, agent: str) -> None:
        self.low[agent] = quota.QuotaCheckResult(agent, False, reset_time="2099-01-01T00:00:00Z",
                                                 windows=[quota.QuotaWindow("5h", 1.0, "2099-01-01T00:00:00Z", 20.0)])

    def test_low_account_is_skipped_at_claim(self) -> None:
        self.low_quota("claude")
        self.gh.add(A, 1, "issue", "needs-maker")
        self.held(A)
        st = self.tick()
        pair = st["slots"]["1"]["locked_assignment"]
        self.assertNotIn("claude", pair.values())
        self.assertNotEqual(pair["maker"], pair["checker"])

    def test_locked_pair_parks_only_when_every_agy_account_is_low(self) -> None:
        for agent in (AGY1, AGY2, AGY3, AGY4):
            self.low_quota(agent)
        self.gh.add(A, 2, "pr", "needs-maker", branch="mc/issue-1", body="Closes #1")
        self.eng.state["item_history"][f"{A}#1"] = {"locked_assignment": {"maker": "claude", "checker": AGY1}}
        self.low_quota("claude")
        st = self.tick()
        self.assertEqual(self.sessions, [])
        self.assertIn("claude", st["parked"][f"{A}#1"]["reason"])

    def test_all_low_waits_with_reason_and_one_comment(self) -> None:
        for agent in config.VALID_AGENTS:
            self.low_quota(agent)
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        st = self.tick()
        self.assertEqual(self.sessions, [])
        self.assertIn("No maker account is above", st["parked"][f"{A}#1"]["reason"])
        self.assertIn("No maker account is above", st["queue"][0]["waiting_reason"])
        self.assertEqual(len(self.gh.comments), 1)
        self.assertNotIn("@", self.gh.comments[0][2])

    def test_unreadable_quota_moves_on_and_parks_only_when_nothing_is_readable(self) -> None:
        down = quota.QuotaCheckResult("x", False, error="network down")
        self.low = dict.fromkeys(config.VALID_AGENTS, down)
        self.gh.add(A, 1, "issue", "needs-maker")
        st = self.tick()
        self.assertEqual(self.sessions, [])
        self.assertIn("could not be checked", st["parked"][f"{A}#1"]["reason"])
        self.low = {"claude": down}
        self.tick()
        self.assertTrue(self.sessions[0][0].startswith("agy:"))

    def test_same_agy_account_shares_login_and_different_account_waits(self) -> None:
        self.write_config(maker=AGY2, checker="claude")
        self.eng.state["repo_served"] = {A: 1, B: 2, C: 3}
        self.held(A, B, C)
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.add(B, 2, "issue", "needs-maker")
        self.gh.add(C, 3, "pr", "needs-checker", branch="mc/issue-4", body="Closes #4")
        self.eng.state["item_history"][f"{C}#4"] = {"locked_assignment": {"maker": "claude", "checker": AGY3}}
        st = self.tick()
        self.assertEqual(sorted(e["repo"] for e in st["slots"].values()), [A, B])
        self.assertEqual(self.active, AGY2.split(":")[1])
        self.assertIn("agy login is in use", st["queue"][0]["waiting_reason"])
        self.hold[A].set()
        self.settle()
        self.assertEqual(self.active, AGY2.split(":")[1])  # B still needs it
        self.hold[B].set()
        self.settle()
        self.assertEqual(self.active, AGY1.split(":")[1])  # original login back


class TestCiParsing(unittest.TestCase):
    def test_maker_ci_lines(self) -> None:
        text = "CI_RUNS: 1\nwork\nCI_BRANCH: mc/issue-4\nCI_RUNS: 52648335818, https://github.com/o/r/actions/runs/52648335744\nMAKER_STATUS: CI_PENDING\n"
        self.assertEqual(adapters.parse_maker_status(text), "CI_PENDING")
        self.assertEqual(adapters.parse_ci_runs(text), [52648335818, 52648335744])
        self.assertEqual(adapters.parse_ci_runs("MAKER_STATUS: CI_PENDING"), [])

    def test_classify_job(self) -> None:
        cases = [
            ("cancelled", [], [NOT_ACQUIRED], "capacity"),
            ("cancelled", [], [], "capacity"),
            ("cancelled", [], [SUPERSEDED], "superseded"),
            ("cancelled", [], ["The run was canceled by @someone."], "other"),
            ("failure", [("Build", "failure")], [], "real"),
            ("cancelled", [("Run npm test", "cancelled")], ["The job has exceeded the maximum execution time of 15m0s"], "real"),
            ("failure", [("Build", "success")], ["The hosted runner lost communication with the server."], "other"),
        ]
        for conclusion, steps, notes, expected in cases:
            with self.subTest(expected=expected, notes=notes):
                self.assertEqual(ci.classify_job(job_json(1, "j", conclusion, steps), notes).kind, expected)
        self.assertIsNone(ci.classify_job(job_json(1, "j", "skipped"), []))


class TestWorktrees(unittest.TestCase):
    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                              cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def test_items_get_separate_trees_and_unsaved_work_survives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            origin = home / "origin.git"
            self.git("init", "--bare", "-b", "master", str(origin), cwd=home)
            base = git_ops.repo_clone_dir("o/r", home=home)
            base.parent.mkdir(parents=True)
            self.git("clone", str(origin), str(base), cwd=home)
            self.git("checkout", "-B", "master", cwd=base)
            (base / "f.txt").write_text("one\n")
            self.git("add", ".", cwd=base)
            self.git("commit", "-m", "one", cwd=base)
            self.git("push", "origin", "master", cwd=base)
            self.git("checkout", "-b", "mc/issue-1", cwd=base)  # as left behind by the old runner

            def maker(issue: int, resume: bool) -> tuple[Path, Path | None]:
                return git_ops.prepare_maker_worktree("o/r", "master", f"mc/issue-{issue}", issue, resume, home=home)

            one, _ = maker(1, False)
            two, _ = maker(2, False)
            self.assertNotEqual(one, two)
            (one / "f.txt").write_text("changed\n")
            self.assertEqual((two / "f.txt").read_text(), "one\n")
            self.git("commit", "-am", "work", cwd=one)
            self.git("push", "origin", "mc/issue-1", cwd=one)

            checker = git_ops.prepare_checker_checkout("o/r", "mc/issue-1", 1, home=home)
            self.assertEqual((checker / "f.txt").read_text(), "changed\n")
            sha1 = self.git("rev-parse", "HEAD", cwd=checker)

            # Advance origin/mc/issue-1 to a second commit; head_sha pins checker checkout to sha1
            (one / "f.txt").write_text("changed-v2\n")
            self.git("commit", "-am", "work-v2", cwd=one)
            self.git("push", "origin", "mc/issue-1", cwd=one)
            checker_pinned = git_ops.prepare_checker_checkout("o/r", "mc/issue-1", 1, home=home, head_sha=sha1)
            self.assertEqual(self.git("rev-parse", "HEAD", cwd=checker_pinned), sha1)
            self.assertEqual((checker_pinned / "f.txt").read_text(), "changed\n")
            # Reset back to origin/mc/issue-1 so the remaining assertions see "changed-v2"
            (one / "f.txt").write_text("changed\n")
            self.git("commit", "-am", "restore", cwd=one)
            self.git("push", "origin", "mc/issue-1", cwd=one)

            again, preserved = maker(1, True)  # next round continues from the pushed branch, in place
            self.assertEqual((again, preserved), (one, None))
            self.assertEqual((again / "f.txt").read_text(), "changed\n")

            (one / "f.txt").write_text("unsaved\n")
            _, preserved = maker(1, True)
            self.assertEqual((preserved / "f.txt").read_text(), "unsaved\n")
            self.assertEqual((one / "f.txt").read_text(), "changed\n")

            removed = git_ops.cleanup_item_worktrees("o/r", 1, "mc/issue-1", home=home)
            self.assertEqual(len(removed), 3)
            self.assertEqual([p.name for p in two.parent.iterdir()], ["issue-2-maker"])


class TestParallelCheckerAndCi(EngineCase):
    SHA2 = "b" * 40
    SHA3 = "c" * 40

    def test_a1_checker_starts_while_ci_pending_and_merge_requires_both_same_sha(self) -> None:
        self.gh.runs[1000001] = run_json(1000001, "in_progress", None)
        self.gh.checks = [
            {"id": 901, "name": "iOS", "status": "in_progress", "conclusion": None,
             "app": {"slug": "github-actions", "name": "github-actions"},
             "details_url": "https://example.test/o/alpha/actions/runs/1000001/job/1"},
        ]
        self.start_ci_wait()
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertIn(f"{A}#1", self.eng.state["ci_pending"])

        # Hold checker in its slot while CI is still pending -> BOTH slot and ci_pending are active
        self.held(A)
        st = self.tick()
        self.assertEqual([s[1] for s in self.sessions], ["maker", "checker"])
        self.assertEqual(len(st["slots"]), 1)
        slot = next(iter(st["slots"].values()))
        self.assertEqual((slot["role"], slot["pr_number"]), ("checker", 2))
        self.assertIn(f"{A}#1", st["ci_pending"])
        self.assertEqual(st["ci_pending"][f"{A}#1"]["runs"][0]["outcome"], "pending")
        self.assertIn("Watching CI", st["runner"]["status_reason"])
        self.assertEqual(self.gh.merged, [])

        # Checker approves while CI is still pending -> merge MUST stay blocked
        self.hold[A].set()
        self.settle()
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertEqual(self.eng.state["item_history"][f"{A}#1"]["approved_sha"], SHA)
        st = self.tick()
        self.assertEqual(self.gh.merged, [])
        self.assertIn(f"{A}#1", st["ci_pending"])

        # CI turns green for the same head SHA -> merge proceeds
        self.gh.runs[1000001] = run_json(1000001, "completed", "success")
        self.gh.checks = [
            {"id": 901, "name": "iOS", "status": "completed", "conclusion": "success",
             "app": {"slug": "github-actions", "name": "github-actions"},
             "details_url": "https://example.test/o/alpha/actions/runs/1000001/job/1"},
        ]
        st = self.tick()
        self.assertEqual(self.gh.merged, [(A, 2)])
        self.assertEqual(self.gh.merge_pins, [SHA])
        self.assertEqual(st["ci_pending"], {})

    def test_a1_ci_green_does_not_merge_while_checker_pending_or_defects(self) -> None:
        self.gh.runs[1000001] = run_json(1000001, "in_progress", None)
        self.start_ci_wait()
        self.held(A)
        self.reply["checker"] = "VERDICT: DEFECTS"
        self.tick()  # checker is now running in slot while CI is pending

        # CI goes green while checker is still running -> must NOT merge
        self.gh.runs[1000001] = run_json(1000001, "completed", "success")
        self.tick()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})

        # Checker returns DEFECTS -> goes back to maker round 2, no merge
        self.hold[A].set()
        self.settle()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.gh.labels(A, 2), {"needs-maker"})
        self.assertEqual(self.eng.state["ci_pending"], {})

        # Maker round 2 pushes SHA2 and exits CI_PENDING -> parallel CI + checker again
        self.hold.pop(A)
        self.gh.items[(A, 2)]["headRefOid"] = self.SHA2
        self.gh.runs[1000002] = run_json(1000002, "in_progress", None, head_sha=self.SHA2)
        self.reply["maker"] = "round 2\nCI_BRANCH: mc/issue-1\nCI_PR: 2\nCI_RUNS: 1000002\nMAKER_STATUS: CI_PENDING"
        self.reply["checker"] = "VERDICT: APPROVED"
        st = self.tick()  # maker round 2 finishes CI_PENDING
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertIn(f"{A}#1", st["ci_pending"])

        self.tick()  # checker approves SHA2 while CI is pending
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertEqual(self.gh.merged, [])

        self.gh.runs[1000002] = run_json(1000002, "completed", "success", head_sha=self.SHA2)
        self.tick()  # CI green on SHA2 -> merges pinned to SHA2
        self.assertEqual(self.gh.merged, [(A, 2)])
        self.assertEqual(self.gh.merge_pins, [self.SHA2])

    def test_a2_ci_fails_after_checker_approves_returns_to_maker_with_evidence(self) -> None:
        self.gh.runs[1000001] = run_json(1000001, "in_progress", None)
        self.start_ci_wait()
        self.tick()  # checker approves SHA while CI is still pending
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertEqual(self.eng.state["item_history"][f"{A}#1"]["approved_sha"], SHA)
        self.assertEqual(self.gh.merged, [])

        # CI later fails with real failure + log excerpt
        self.gh.runs[1000001] = run_json(1000001, "completed", "failure")
        self.gh.jobs[1000001] = [job_json(55, "iOS-sim", "failure", [("Build & Test", "failure")])]
        self.gh.logs[55] = "2026-12-30T19:30:00Z ##[error]TestLiftLog failed: expected 3"
        st = self.tick()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.gh.labels(A, 2), {"needs-maker"})
        self.assertIsNone(st["item_history"][f"{A}#1"]["approved_sha"])
        self.assertEqual(st["item_history"][f"{A}#1"]["verdicts_count"], 1)
        self.assertEqual(st["ci_pending"], {})

        # Next tick launches maker round 2 with full CI failure evidence (run ID, job, step, log)
        self.tick()
        self.assertEqual([s[1] for s in self.sessions], ["maker", "checker", "maker"])
        maker_prompt = self.prompts[-1]
        for token in ("1000001", "iOS-sim", "Build & Test", "TestLiftLog failed: expected 3"):
            self.assertIn(token, maker_prompt)

    def test_a2_stale_checker_verdict_and_stale_approval_do_not_apply_to_new_head(self) -> None:
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 2, "pr", "needs-checker", branch="mc/issue-1", body="Closes #1")
        self.held(A)
        self.reply["checker"] = "VERDICT: APPROVED"
        self.tick()  # checker starts reviewing SHA

        # Maker pushes SHA2 while checker is still reviewing SHA
        self.gh.items[(A, 2)]["headRefOid"] = self.SHA2
        self.hold[A].set()
        self.settle()
        # Stale APPROVED verdict must NOT approve SHA2 or merge; stays needs-checker
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertEqual(self.gh.merged, [])
        self.assertFalse(self.eng.state["item_history"].get(f"{A}#1", {}).get("approved_sha"))
        self.assertEqual(len(self.events("checker_stale_verdict")), 1)

        # Next tick re-queues checker for SHA2; head moves to SHA3 and stale DEFECTS must NOT block SHA3
        self.held(A)
        self.reply["checker"] = "VERDICT: DEFECTS"
        self.tick()
        self.gh.items[(A, 2)]["headRefOid"] = self.SHA3
        self.hold[A].set()
        self.settle()
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertEqual(self.eng.state["item_history"].get(f"{A}#1", {}).get("verdicts_count", 0), 0)
        self.assertEqual(len(self.events("checker_stale_verdict")), 2)

        # Fresh review on SHA3 approves, then if head moves before merge, stale approval is rejected
        self.hold.pop(A)
        self.reply["checker"] = "VERDICT: APPROVED"
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertEqual(self.eng.state["item_history"][f"{A}#1"]["approved_sha"], self.SHA3)

        # Simulate head moving to a 4th SHA after approval -> merge gate rejects stale approval
        sha4 = "d" * 40
        self.gh.items[(A, 2)]["headRefOid"] = sha4
        self.tick()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertEqual(len(self.events("merge_gate_stale_approval")), 1)

        # Checker approves sha4 -> merges pinned to sha4
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.tick()
        self.assertEqual(self.gh.merged, [(A, 2)])
        self.assertEqual(self.gh.merge_pins, [sha4])

    def test_legacy_ci_pending_watch_upgrades_to_parallel_checker(self) -> None:
        self.gh.add(A, 9, "issue", "needs-maker")
        self.gh.add(A, 10, "pr", branch="mc/issue-9", body="Closes #9")
        self.gh.runs[52875889963] = run_json(52875889963, "in_progress", None, head_branch="mc/issue-9")
        # Exact legacy state.json shape (no parallel_checker field, kind="issue", pr_number=None)
        self.eng.state["ci_pending"][f"{A}#9"] = {
            "repo": A, "kind": "issue", "number": 9, "issue_number": 9, "pr_number": None,
            "branch": "mc/issue-9", "round": 1, "fast_lane": False,
            "locked_assignment": {"maker": "claude", "checker": AGY1},
            "reported_run_ids": [52875889963], "head_sha": SHA, "run_ids": [52875889963],
            "reruns": {}, "runs": [], "status": "watching",
            "since": "2026-12-30T19:07:21Z", "head_since": "2026-12-30T19:08:47Z", "last_checked_at": None,
        }
        # Simulate real gh pr list --state open --json (which omits "state")
        orig_find = self.gh.find_open_pr_for_branch
        with mock.patch.object(
            self.gh,
            "find_open_pr_for_branch",
            side_effect=lambda r, b: {k: v for k, v in (orig_find(r, b) or {}).items() if k != "state"} or None,
        ):
            st = self.tick()  # upgrades watch and flips PR #10 -> needs-checker
        self.assertEqual(self.gh.labels(A, 9), set())
        self.assertEqual(self.gh.labels(A, 10), {"needs-checker"})
        self.assertTrue(st["ci_pending"][f"{A}#9"]["parallel_checker"])
        self.assertEqual(st["ci_pending"][f"{A}#9"]["pr_number"], 10)

        self.held(A)
        st = self.tick()  # checker starts immediately while CI is still in_progress
        self.assertEqual(self.sessions, [(AGY1, "checker", A)])
        self.assertEqual(len(st["slots"]), 1)
        self.assertIn(f"{A}#9", st["ci_pending"])


class TestParallelSameRepoChecker(EngineCase):
    SHA2 = "b" * 40

    def test_checker_runs_in_parallel_with_same_repo_maker_and_merges_after_maker_finishes(self) -> None:
        self.write_config(max_slots=3, max_open_prs_per_repo=0)
        maker_hold = self.held_role(A, "maker")
        self.gh.add(A, 24, "issue", "needs-maker")
        self.gh.add(A, 25, "issue", "needs-maker")
        self.gh.add(A, 9, "issue")
        self.gh.add(A, 10, "pr", "needs-checker", branch="mc/issue-9", body="Closes #9")

        # Poll 1: maker #24 starts in slot 1 (held), checker #10 starts in slot 2 in the SAME poll and approves!
        st = self.tick()
        self.assertEqual(self.max_writers_running[A], 1)
        self.assertEqual([e["role"] for e in st["slots"].values()], ["maker"])  # still running
        self.assertEqual(self.gh.labels(A, 10), {"approved"})
        self.assertEqual(self.gh.merged, [])  # maker #24 still holds the repo write/merge lock

        # Poll 2 while maker #24 is still running: #10 waits on merge lock, #25 waits on repo busy (maker vs maker)
        st = self.tick()
        self.assertEqual(self.gh.merged, [])
        waiting = {(q["repo"], q["number"]): q["waiting_reason"] for q in st["queue"]}
        self.assertIn("waiting merge lock", waiting[(A, 10)].lower())
        self.assertIn("Repo busy: maker running on #24", waiting[(A, 25)])
        # Maker #24 must not be double-launched on re-poll
        self.assertEqual(sum(1 for _, role, repo in self.sessions if repo == A and role == "maker"), 1)

        # Maker #24 finishes -> next poll merges PR #10 pinned to SHA
        maker_hold.set()
        self.settle()
        self.tick()
        self.assertEqual(self.gh.merged, [(A, 10)])
        self.assertEqual(self.gh.merge_pins, [SHA])

    def test_waiting_reasons_distinguish_merge_lock_from_checker_slot_and_never_repo_busy_for_checker(self) -> None:
        self.write_config(max_slots=2)
        maker_hold_a = self.held_role(A, "maker")
        maker_hold_b = self.held_role(B, "maker")
        self.gh.add(A, 24, "issue", "needs-maker")
        self.gh.add(B, 30, "issue", "needs-maker")

        # Poll 1: fill both slots with makers in A and B
        st = self.tick()
        slot_roles = sorted((e["repo"], e["role"], e["item_number"]) for e in st["slots"].values())
        self.assertEqual(slot_roles, [(A, "maker", 24), (B, "maker", 30)])

        # Poll 2: add approved PR #8 and needs-checker PR #12 in repo A while both slots are full
        self.gh.add(A, 7, "issue")
        self.gh.add(A, 8, "pr", "approved", branch="mc/issue-7", body="Closes #7")
        self.gh.add(A, 11, "issue")
        self.gh.add(A, 12, "pr", "needs-checker", branch="mc/issue-11", body="Closes #11")
        st = self.tick()

        waiting = {(q["repo"], q["number"]): q["waiting_reason"] for q in st["queue"]}
        self.assertIn("waiting merge lock", waiting[(A, 8)].lower())
        self.assertNotIn("waiting checker slot", waiting[(A, 8)].lower())
        self.assertIn("Waiting checker slot", waiting[(A, 12)])
        self.assertNotIn("Repo busy", waiting[(A, 12)])

        maker_hold_a.set()
        maker_hold_b.set()
        self.settle()

    def test_merge_serializes_per_repo_with_checker_running_and_conflict_returns_to_maker(self) -> None:
        self.write_config(max_slots=3, max_open_prs_per_repo=0)
        checker_hold = self.held_role(A, "checker")
        self.gh.add(A, 11, "issue")
        self.gh.add(A, 12, "pr", "needs-checker", branch="mc/issue-11", body="Closes #11")
        self.gh.add(A, 7, "issue")
        self.gh.add(A, 8, "pr", "approved", branch="mc/issue-7", body="Closes #7")
        self.gh.add(A, 9, "issue")
        self.gh.add(A, 10, "pr", "approved", branch="mc/issue-9", body="Closes #9")
        self.eng.state["item_history"][f"{A}#7"] = {"approved_sha": SHA}
        self.eng.state["item_history"][f"{A}#9"] = {"approved_sha": SHA}

        # Poll 1: #8 merges even though checker #12 starts in parallel; #10 waits on per-repo merge lock
        st = self.tick()
        self.assertEqual(self.gh.merged, [(A, 8)])
        waiting = {(q["repo"], q["number"]): q["waiting_reason"] for q in st["queue"]}
        self.assertIn("waiting merge lock", waiting[(A, 10)].lower())

        # Poll 2: after #8 merged, #10 now has a merge conflict -> sent back to needs-maker
        self.gh.items[(A, 10)]["mergeable"] = "CONFLICTING"
        self.tick()
        self.assertEqual(self.gh.merged, [(A, 8)])
        self.assertEqual(self.gh.labels(A, 10), {"needs-maker"})
        self.assertTrue(self.eng.state["item_history"][f"{A}#9"]["is_conflict_delta"])

        checker_hold.set()
        self.settle()

    def test_head_change_during_parallel_same_repo_checker_invalidates_verdict(self) -> None:
        self.write_config(max_slots=3, max_open_prs_per_repo=0)
        maker_hold = self.held_role(A, "maker")
        checker_hold = self.held_role(A, "checker")
        self.gh.add(A, 24, "issue", "needs-maker")
        self.gh.add(A, 9, "issue")
        self.gh.add(A, 10, "pr", "needs-checker", branch="mc/issue-9", body="Closes #9")

        st = self.tick()
        self.assertEqual(len(st["slots"]), 2)
        # Head moves while checker is reviewing SHA alongside maker #24
        self.gh.items[(A, 10)]["headRefOid"] = self.SHA2
        checker_hold.set()
        self.settle()

        self.assertEqual(self.gh.labels(A, 10), {"needs-checker"})
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(len(self.events("checker_stale_verdict")), 1)

        maker_hold.set()
        self.settle()


class TestBatchChecker(EngineCase):
    SHA2 = "b" * 40

    def test_six_queued_prs_run_in_one_batch_session_with_independent_verdicts_and_parallel_maker(self) -> None:
        self.write_config(max_slots=3)
        maker_hold = self.held_role(A, "maker")
        self.gh.add(A, 24, "issue", "needs-maker")
        pr_nums = [10, 12, 14, 16, 18, 20]
        for idx, pr_n in enumerate(pr_nums, 1):
            self.gh.add(A, idx, "issue")
            self.gh.add(A, pr_n, "pr", "needs-checker", branch=f"mc/issue-{idx}", body=f"Closes #{idx}")

        self.reply["checker"] = (
            "Cross-PR summary: #10 and #14 touch shared layout; merge #10 before #14.\n"
            "MERGE_ORDER: #10, #14, #16, #20\n"
            "PR #10 VERDICT: APPROVED\n"
            "PR #12 VERDICT: DEFECTS\n"
            "PR #14 VERDICT: APPROVED\n"
            "PR #16 VERDICT: APPROVED\n"
            "PR #18 VERDICT: NEEDS-NICK\n"
            "PR #20 VERDICT: APPROVED\n"
        )

        # Poll 1: maker #24 starts in slot 1 (held) AND ONE batch checker session reviews all 6 PRs in slot 2!
        self.tick()
        checker_sessions = [s for s in self.sessions if s[1] == "checker"]
        self.assertEqual(len(checker_sessions), 1)
        batch_prompt = next(p for p in self.prompts if "Batch Review Mode" in p)
        self.assertIn("Cross-PR Awareness", batch_prompt)
        for pr_n in pr_nums:
            self.assertIn(f"`#{pr_n}`", batch_prompt)

        # All 6 labels flipped independently; bad PRs (#12 DEFECTS, #18 NEEDS-NICK) did NOT block approvals
        self.assertEqual(self.gh.labels(A, 10), {"approved"})
        self.assertEqual(self.gh.labels(A, 12), {"needs-maker"})
        self.assertEqual(self.gh.labels(A, 14), {"approved"})
        self.assertEqual(self.gh.labels(A, 16), {"approved"})
        self.assertEqual(self.gh.labels(A, 18), {"needs-nick"})
        self.assertEqual(self.gh.labels(A, 20), {"approved"})

        # Every PR in the batch received a verdict comment and approved PRs are pinned to SHA
        commented_prs = {n for r, n, _ in self.gh.comments if r == A}
        self.assertTrue(set(pr_nums).issubset(commented_prs))
        for idx, pr_n in ((1, 10), (3, 14), (4, 16), (6, 20)):
            self.assertEqual(self.eng.state["item_history"][f"{A}#{idx}"]["approved_sha"], SHA)

        # Merge order recorded in audit event
        batch_done = self.events("checker_batch_done")
        self.assertEqual(len(batch_done), 1)
        self.assertEqual(batch_done[0]["data"]["merge_order"], [10, 14, 16, 20])

        # Approved PRs wait on merge lock while maker #24 runs; after maker finishes, merges serialize 1 per poll
        self.assertEqual(self.gh.merged, [])
        maker_hold.set()
        self.settle()
        self.tick()
        self.assertEqual(len(self.gh.merged), 1)

    def test_single_queued_pr_starts_immediately_without_batch_prompt(self) -> None:
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 10, "pr", "needs-checker", branch="mc/issue-1", body="Closes #1")
        self.reply["checker"] = "VERDICT: APPROVED"
        self.tick()
        self.assertEqual(len(self.sessions), 1)
        self.assertNotIn("Opportunistic Multi-PR Session", self.prompts[0])
        self.assertIn("## Runtime Context", self.prompts[0])
        self.assertEqual(self.gh.labels(A, 10), {"approved"})

    def test_new_pr_arriving_during_batch_waits_for_next_batch_without_interrupting(self) -> None:
        self.write_config(max_slots=3)
        checker_hold = self.held_role(A, "checker")
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 10, "pr", "needs-checker", branch="mc/issue-1", body="Closes #1")
        self.gh.add(A, 2, "issue")
        self.gh.add(A, 12, "pr", "needs-checker", branch="mc/issue-2", body="Closes #2")
        self.reply["checker"] = "PR #10 VERDICT: APPROVED\nPR #12 VERDICT: APPROVED\n"

        # Poll 1: batch of #10 and #12 starts and is held
        st = self.tick()
        self.assertEqual(len(st["slots"]), 1)
        slot = next(iter(st["slots"].values()))
        self.assertTrue(slot.get("batch"))
        self.assertEqual(len(slot["batch_items"]), 2)

        # New PR #14 arrives while batch is running -> does not interrupt; waits to join next batch
        self.gh.add(A, 3, "issue")
        self.gh.add(A, 14, "pr", "needs-checker", branch="mc/issue-3", body="Closes #3")
        st = self.tick()
        self.assertEqual(len(self.sessions), 1)
        waiting = {(q["repo"], q["number"]): q["waiting_reason"] for q in st["queue"]}
        self.assertIn("will join next batch", waiting[(A, 14)])
        self.assertNotIn("Repo busy", waiting[(A, 14)])

        # Current batch finishes -> #10 and #12 approved; next poll starts #14 immediately
        checker_hold.set()
        self.settle()
        self.assertEqual(self.gh.labels(A, 10), {"approved"})
        self.assertEqual(self.gh.labels(A, 12), {"approved"})
        self.hold_roles.clear()
        self.reply["checker"] = "VERDICT: APPROVED"
        self.tick()
        self.assertEqual(self.gh.labels(A, 14), {"approved"})
        self.assertEqual(len(self.sessions), 2)

    def test_head_change_on_one_pr_in_batch_invalidates_only_that_pr(self) -> None:
        checker_hold = self.held_role(A, "checker")
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 10, "pr", "needs-checker", branch="mc/issue-1", body="Closes #1")
        self.gh.add(A, 2, "issue")
        self.gh.add(A, 12, "pr", "needs-checker", branch="mc/issue-2", body="Closes #2")
        self.reply["checker"] = "PR #10 VERDICT: APPROVED\nPR #12 VERDICT: APPROVED\n"

        self.tick()
        # Move head of PR #10 only while batch is running
        self.gh.items[(A, 10)]["headRefOid"] = self.SHA2
        checker_hold.set()
        self.settle()

        # PR #10 stale -> stays needs-checker; PR #12 unchanged -> approved!
        self.assertEqual(self.gh.labels(A, 10), {"needs-checker"})
        self.assertEqual(self.gh.labels(A, 12), {"approved"})
        self.assertEqual(len(self.events("checker_stale_verdict")), 1)

    def test_incompatible_locked_checker_not_mixed_into_batch(self) -> None:
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 10, "pr", "needs-checker", branch="mc/issue-1", body="Closes #1")
        self.gh.add(A, 2, "issue")
        self.gh.add(A, 12, "pr", "needs-checker", branch="mc/issue-2", body="Closes #2")
        self.eng.state["item_history"][f"{A}#1"] = {"locked_assignment": {"maker": "claude", "checker": AGY1}}
        self.eng.state["item_history"][f"{A}#2"] = {"locked_assignment": {"maker": AGY1, "checker": "claude"}}
        self.reply["checker"] = "VERDICT: APPROVED"

        # Poll 1: #10 runs with AGY1 (not batched with #12 which is locked to claude)
        self.tick()
        self.assertEqual(self.sessions, [(AGY1, "checker", A)])
        self.assertEqual(self.gh.labels(A, 10), {"approved"})
        self.assertEqual(self.gh.labels(A, 12), {"needs-checker"})

        # Poll 2: #12 runs with its locked checker claude
        self.tick()
        self.assertEqual(self.sessions, [(AGY1, "checker", A), ("claude", "checker", A)])
        self.assertEqual(self.gh.labels(A, 12), {"approved"})


if __name__ == "__main__":
    unittest.main()
