"""Tests for build-only artifact delivery gate, CI-only round-cap guardrail, and Needs Nick visibility."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dashboard.mcp import MCPDispatcher
from dashboard.server import DashboardApp
from runner import adapters, ci, loop, notify
from runner.config import RunnerConfig, WatchedRepo, atomic_write_json, get_config_path, utc_now_iso
from runner.quota import QuotaCheckResult
from runner.state import load_state, save_state
from tests.test_slots import A, AGY1, EngineCase, StatefulGitHub, job_json, run_json


class _RichFakeGitHub(StatefulGitHub):
    """Extends StatefulGitHub with close_item and deterministic label timestamps."""

    def __init__(self) -> None:
        super().__init__()
        self.closed: list[tuple[str, str, int]] = []
        self.label_times: dict[tuple[str, int, str], str] = {}

    def list_needs_nick(self, repo: str) -> list[dict]:
        out = []
        for (r, num), it in self.items.items():
            if r == repo and "needs-nick" in it.get("labels", set()):
                kind = it.get("kind", "issue")
                out.append({
                    "number": num,
                    "kind": kind,
                    "title": it.get("title", f"Item #{num}"),
                    "url": f"https://github.com/{repo}/{'pull' if kind == 'pr' else 'issues'}/{num}",
                })
        return out

    def last_labeled_at(self, repo: str, number: int, label_name: str) -> str:
        return self.label_times.get((repo, number, label_name), "2026-12-30T22:00:00Z")

    def get_comments(self, repo: str, kind: str, number: int) -> list[dict]:
        return [
            {"body": body, "createdAt": "2026-12-30T22:00:00Z"}
            for r, n, body in self.comments
            if r == repo and n == number
        ]

    def close_item(self, repo: str, kind: str, number: int) -> None:
        self.closed.append((repo, kind, number))
        self.items.pop((repo, number), None)


class TestArtifactDeliveryGate(unittest.TestCase):
    def test_detect_artifact_deliverable_and_tests_gate(self) -> None:
        self.assertEqual(
            adapters.detect_artifact_deliverable("Fix icons", "Deliver plain IPA for device testing", "nickweseman/lift_log_native"),
            (True, False),
        )
        self.assertEqual(
            adapters.detect_artifact_deliverable("Fix icons", "Plain IPA; simulator tests gate delivery", "nickweseman/lift_log_native"),
            (True, True),
        )
        self.assertEqual(
            adapters.detect_artifact_deliverable("Add button", "Update web CSS", "nickweseman/lift_log"),
            (False, False),
        )

    def test_ci_lane_classification_and_summary(self) -> None:
        self.assertEqual(ci.classify_workflow_lane("IPA Build"), "build")
        self.assertEqual(ci.classify_workflow_lane("IPA Inspection"), "build")
        self.assertEqual(ci.classify_workflow_lane("iOS Simulator Tests"), "test")
        self.assertEqual(ci.classify_workflow_lane("Tests"), "test")
        self.assertEqual(ci.classify_workflow_lane("iOS"), "mixed")
        self.assertEqual(ci.classify_job_lane("ipa", "iOS"), "build")
        self.assertEqual(ci.classify_job_lane("phone-simulator", "iOS"), "test")

        reports = [
            ci.RunReport(101, "IPA Build", "https://example/101", 1, 1, "green", [], "build"),
            ci.RunReport(102, "iOS Simulator Tests", "https://example/102", 1, 2, "real", [], "test"),
        ]
        lanes = ci.summarize_ci_lanes(reports)
        self.assertEqual(lanes["build"]["status"], "green")
        self.assertEqual(lanes["test"]["status"], "failed")

    def test_evaluate_checks_artifact_only_allows_merge_when_simulator_tests_fail(self) -> None:
        gh = _RichFakeGitHub()
        sha = "abc1234"
        gh.checks = [
            {"id": 1, "name": "ipa", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}, "details_url": "https://github.com/o/r/actions/runs/10/job/1"},
            {"id": 2, "name": "ipa-inspect-linux", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}, "details_url": "https://github.com/o/r/actions/runs/10/job/2"},
            {"id": 3, "name": "phone-simulator", "status": "completed", "conclusion": "timed_out", "app": {"slug": "github-actions"}, "details_url": "https://github.com/o/r/actions/runs/11/job/3"},
        ]
        gh.runs[11] = run_json(11, conclusion="failure", name="iOS Simulator Tests")
        gh.jobs[11] = [job_json(3, "phone-simulator", "timed_out", [("Phone tests", "timed_out")])]

        res_artifact = ci.evaluate_checks(gh, "nickweseman/lift_log_native", sha, artifact_only=True)
        self.assertEqual(res_artifact.outcome, "green")
        self.assertIn("phone-simulator (timed_out)", res_artifact.non_blocking_tests)

        res_strict = ci.evaluate_checks(gh, "nickweseman/lift_log_native", sha, artifact_only=False)
        self.assertEqual(res_strict.outcome, "real")


# Shape of the real log of lift_log_native PR 28 (2026-12-31): the tests did not compile, and the
# compile command alone is longer than a whole excerpt.
TS = "2026-12-31T17:18:38.7474295Z "
COMPILE_LOG = "\n".join(TS + line for line in [
    "##[group]Run swift test --package-path Core",
    "Building for debugging...",
    "error: SwiftCompile normal x86_64 /w/Core/Tests/WorkoutTests.swift failed with a nonzero exit code. " + "-flag " * 2000,
    "macro expansion #expect:2:6: \x1b[1;31merror: \x1b[1;39mcannot use mutating member on immutable value\x1b[0;0m",
    "/w/Core/Tests/WorkoutTests.swift:283:9: note: expanded code originates here",
    "SwiftCompile normal x86_64 " + "-flag " * 2000,
    "error: Build failed",
    "##[error]Process completed with exit code 1.",
])
TEST_FAILURE_LOG = "\n".join(TS + line for line in [
    "/w/ios/Tests/IntentTests.swift:12: error: -[LiftLogTests.IntentTests testX] : XCTAssertEqual failed",
    "\u2718 Test foo() recorded an issue at WorkoutTests.swift:12:5: Expectation failed: a == b",
    "Error: test run failed",
    "##[error]Process completed with exit code 1.",
])


class TestCompileErrorsBlock(EngineCase):
    """An app build ignores failing tests, but not code that does not compile."""

    def start(self, log: str, build: str = "completed") -> None:
        """One maker round that ends waiting on CI (no PR known yet), then the poll that reads CI."""
        self.gh.runs[1000001] = run_json(1000001, build, "success" if build == "completed" else None, name="IPA Build")
        self.gh.runs[1000002] = run_json(1000002, conclusion="failure", name="Tests", workflow_id=8)
        self.gh.jobs[1000002] = [job_json(41, "core", "failure", [("Run swift test", "failure")])]
        self.gh.logs[41] = log
        self.gh.add(A, 1, "issue", "needs-maker", body="Deliver a plain IPA artifact")
        self.reply["maker"] = "done\nCI_BRANCH: mc/issue-1\nCI_PR: none\nCI_RUNS: 1000001 1000002\nMAKER_STATUS: CI_PENDING"
        self.tick()
        self.assertEqual([s[1] for s in self.sessions], ["maker"])
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")

    def watch_once(self) -> bool:
        """Check the item's CI the way a poll does when no checker is running."""
        key, watch = next(iter(self.eng.state["ci_pending"].items()))
        watch.update(kind="pr", number=2, pr_number=2, label="needs-checker", parallel_checker=True)
        self.gh.items[(A, 2)]["labels"] = {"needs-checker"}
        return self.eng._check_watch(config_of(self), self.eng.state, key, watch)

    def test_compile_error_goes_back_to_the_maker_with_the_error(self) -> None:
        for build in ("completed", "in_progress"):  # does not wait for the Mac build either
            with self.subTest(build=build):
                self.setUp()
                self.start(COMPILE_LOG, build)
                self.watch_once()
                self.assertEqual(self.gh.labels(A, 2), {"needs-maker"})
                feedback = next(iter(self.eng.state["item_history"].values()))["ci_feedback"]
                self.assertIn("cannot use mutating member", feedback)
                self.assertIn("WorkoutTests.swift:283:9", feedback)

    def test_plain_test_failure_does_not_block_and_its_log_is_read_once(self) -> None:
        self.start(TEST_FAILURE_LOG, "in_progress")
        self.gh.get_job_log = mock.Mock(return_value=TEST_FAILURE_LOG)
        self.watch_once()
        self.watch_once()
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertEqual(self.gh.get_job_log.call_count, 1)

    def test_unreadable_log_does_not_block(self) -> None:
        self.start(COMPILE_LOG)
        self.gh.get_job_log = mock.Mock(side_effect=RuntimeError("HTTP 410"))
        self.watch_once()
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})

    def test_merge_gate_blocks_uncompiled_tests_only(self) -> None:
        def check(cid: int, name: str, conclusion: str, run: int) -> dict:
            return {"id": cid, "name": name, "status": "completed", "conclusion": conclusion,
                    "app": {"slug": "github-actions"}, "details_url": f"https://github.com/o/r/actions/runs/{run}/job/{cid}"}

        self.gh.checks = [check(1, "ipa", "success", 1000001), check(41, "core", "failure", 1000002)]
        self.gh.runs[1000002] = run_json(1000002, conclusion="failure", name="Tests")
        self.gh.jobs[1000002] = [job_json(41, "core", "failure", [("Run swift test", "failure")])]
        for log, outcome in ((COMPILE_LOG, "real"), (TEST_FAILURE_LOG, "green")):
            self.gh.logs[41] = log
            self.assertEqual(ci.evaluate_checks(self.gh, A, "a" * 40, artifact_only=True).outcome, outcome)

    def test_compiler_errors_of_other_kinds(self) -> None:
        for line in ("/w/ios/App/LiftLogPlugin.swift:67:57: error: main actor-isolated", "src/a.ts(3,7): error TS2322: Type",
                     "main.c:4:2: fatal error: 'x.h' file not found"):
            self.assertIn(line, ci.compile_excerpt(TS + line))


class TestUncountedRounds(EngineCase):
    """A round is only used up by something the maker got wrong."""

    def setUp(self) -> None:
        super().setUp()
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 2, "pr", "needs-checker", branch="mc/issue-1", body="Closes #1")
        self.pr = self.gh.items[(A, 2)]
        self.hist = self.eng.state["item_history"].setdefault(f"{A}#1", {"verdicts_count": 2})  # last round before the cap

    def roles(self) -> list[str]:
        return [s[1] for s in self.sessions]

    def test_conflict_goes_to_the_maker_without_a_review(self) -> None:
        self.pr["mergeable"] = "CONFLICTING"
        self.tick()
        self.assertEqual(self.roles(), [])
        self.assertEqual(self.gh.labels(A, 2), {"needs-maker"})
        self.tick()
        self.assertEqual(self.roles(), ["maker"])
        self.assertIn(loop.CONFLICT_NOTICE, self.prompts[0])
        self.assertEqual(self.hist["verdicts_count"], 2)

    def test_same_commit_is_returned_once_and_returns_are_limited(self) -> None:
        for extra in ({"conflict_head": "a" * 40}, {"conflict_returns": loop.MAX_CONFLICT_RETURNS}):
            with self.subTest(extra=extra):
                self.setUp()
                self.hist.update(extra)
                self.pr["mergeable"] = "CONFLICTING"
                self.tick()
                self.assertEqual(self.roles(), ["checker"])

    def test_unknown_mergeability_waits_one_poll(self) -> None:
        self.pr["mergeable"] = "UNKNOWN"
        self.tick()
        self.assertEqual(self.roles(), [])
        self.tick()
        self.assertEqual(self.roles(), ["checker"])

    def test_conflicting_pr_is_left_out_of_a_batch(self) -> None:
        self.gh.add(A, 3, "issue")
        self.gh.add(A, 4, "pr", "needs-checker", branch="mc/issue-3", body="Closes #3")
        self.gh.items[(A, 4)]["mergeable"] = "CONFLICTING"
        self.tick()
        self.assertEqual(self.roles(), ["checker"])
        self.assertNotIn("Batch Review Mode (Opp", self.prompts[0])
        self.assertEqual(self.gh.labels(A, 4), {"needs-maker"})

    def test_review_blocked_only_by_a_conflict_is_not_counted(self) -> None:
        # PR 18, round 3: another PR merged during the review, and the build was still queued
        self.reply["checker"] = "No IPA artifact yet.\nBLOCKER_KIND: CONFLICT\nVERDICT: DEFECTS"
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"needs-maker"})
        self.assertEqual(self.hist["verdicts_count"], 2)
        self.assertTrue(self.hist["needs_rebase"])

    def test_real_defects_and_endless_conflicts_still_reach_nick(self) -> None:
        for reply, used in (("Bug.\nVERDICT: DEFECTS", 0),
                            ("BLOCKER_KIND: CONFLICT\nVERDICT: DEFECTS", loop.MAX_UNCOUNTED_ROUNDS)):
            with self.subTest(reply=reply):
                self.setUp()
                self.hist["uncounted_rounds"] = used
                self.reply["checker"] = reply
                self.tick()
                self.assertEqual(self.gh.labels(A, 2), {"needs-nick"})

    def test_running_build_is_waited_for_instead_of_another_maker_round(self) -> None:
        self.gh.runs[1000001] = run_json(1000001, "in_progress", None, name="IPA Build")
        self.eng.state["ci_pending"][f"{A}#1"] = {
            "repo": A, "kind": "pr", "number": 2, "pr_number": 2, "issue_number": 1, "branch": "mc/issue-1",
            "head_sha": "a" * 40, "head_since": utc_now_iso(), "run_ids": [1000001], "reported_run_ids": [1000001],
            "status": "pending", "parallel_checker": True, "label": "needs-checker", "fast_lane": False, "reruns": {}, "round": 3,
        }
        self.reply["checker"] = "BLOCKER_KIND: CI_ONLY\nVERDICT: DEFECTS"
        self.tick()
        self.tick()
        self.assertEqual(self.roles(), ["checker"])  # no maker, and no second review while it runs
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.gh.runs[1000001] = run_json(1000001, name="IPA Build")
        self.reply["checker"] = "VERDICT: APPROVED"
        self.tick()
        self.assertEqual(self.roles(), ["checker", "checker"])
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertEqual(self.hist["verdicts_count"], 2)


def config_of(case: EngineCase) -> RunnerConfig:
    return RunnerConfig.from_dict(json.loads(get_config_path(case.home).read_text(encoding="utf-8")))


class TestOwnerComments(EngineCase):
    def comment(self, body: str, assoc: str = "OWNER") -> dict:
        return {"body": body, "authorAssociation": assoc, "createdAt": "2026-12-31T16:15:38Z"}

    def test_first_round_maker_and_checker_both_get_them(self) -> None:
        view = self.gh.get_issue
        comments = [self.comment("Correction: label box only"), self.comment("Run my script", "NONE")]
        self.gh.get_issue = lambda repo, n: {**view(repo, n), "comments": comments}
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.tick()
        self.tick()
        self.assertEqual([s[1] for s in self.sessions], ["maker", "checker"])
        for prompt in self.prompts:
            self.assertIn("Correction: label box only", prompt)
            self.assertNotIn("Run my script", prompt)

    def test_batch_checker_gets_them(self) -> None:
        prompt = adapters.build_batch_checker_prompt(
            "o/r", "master", [{"pr_number": 2, "issue_number": 1, "issue_comments": "Correction: box only"}])
        self.assertIn("Issue #1 Comments from the Owner\n\nCorrection: box only", prompt)

    def test_agent_and_runner_posts_are_skipped_and_the_newest_kept(self) -> None:
        text = adapters.owner_comments({"comments": [
            self.comment("Runner paused (quota preflight)"), self.comment("Review\n\nVERDICT: DEFECTS"),
            self.comment("oldest " + "x" * adapters.MAX_COMMENT_CHARS), self.comment("second"), self.comment("third")]})
        self.assertNotIn("Runner paused", text)
        self.assertNotIn("Review", text)
        self.assertNotIn("oldest", text)
        self.assertIn("1 older comments left out", text)
        self.assertLess(text.index("second"), text.index("third"))
        self.assertEqual(adapters.owner_comments({"comments": [self.comment("hi", "NONE")]}), "")


class TestRoundCapCiOnlyAndNeedsNick(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.repo = "nickweseman/lift_log_native"
        cfg = RunnerConfig(
            maker="claude",
            checker="agy:controlman756@gmail.com",
            watched_repos=[WatchedRepo(repo=self.repo)],
        )
        atomic_write_json(get_config_path(self.home), cfg.to_dict())
        self.gh = _RichFakeGitHub()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_engine(self, agent_fn) -> loop.RunnerEngine:
        return loop.RunnerEngine(
            home=self.home,
            gh=self.gh,
            quota_checker=lambda a, _s: QuotaCheckResult(a, True, checked_at=utc_now_iso()),
            agent_runner=agent_fn,
            gui_detector=lambda: mock.Mock(running=False),
            active_agy_getter=lambda: "controlman756@gmail.com",
            agy_switcher=lambda _e: "controlman756@gmail.com",
            agy_restorer=lambda _e: True,
        )

    def test_ci_only_rounds_are_not_counted_then_ci_blocked_not_needs_nick(self) -> None:
        self.gh.add(self.repo, 9, "issue", body="Deliver plain IPA artifact")
        self.gh.add(self.repo, 10, "pr", "needs-checker", branch="mc/issue-9", body="Closes #9")
        review_body = (
            "I found no blocking code defects. No iOS job ran on this head; "
            "The job was not acquired by Runner.\nBLOCKER_KIND: CI_ONLY\nVERDICT: DEFECTS"
        )

        def fake_agent(agent, role, prompt, cwd, timeout, on_pid):
            return adapters.AgentRunResult(True, agent, role, review_body, 0)

        eng = self._make_engine(fake_agent)
        eng.state["item_history"][f"{self.repo}#9"] = {"verdicts_count": loop.MAX_DEFECT_ROUNDS - 1}
        save_state(eng.state, self.home)

        with mock.patch("runner.git_ops.prepare_checker_checkout", return_value=self.home), \
             mock.patch("runner.git_ops.enforce_checker_readonly", return_value=[]):
            eng.run_once()

        # At the cap, a CI-only review is not counted -> needs-maker (NOT needs-nick!)
        self.assertEqual(self.gh.labels(self.repo, 10), {"needs-maker"})
        st = load_state(self.home)
        self.assertEqual(st["item_history"][f"{self.repo}#9"]["verdicts_count"], loop.MAX_DEFECT_ROUNDS - 1)

        # After MAX_UNCOUNTED_ROUNDS, it labels ci-blocked (NOT needs-nick) and stays visible in queue
        self.gh.items[(self.repo, 10)]["labels"] = {"needs-checker"}
        eng.state["item_history"][f"{self.repo}#9"]["uncounted_rounds"] = loop.MAX_UNCOUNTED_ROUNDS
        eng.state["item_history"][f"{self.repo}#9"]["verdicts_count"] = loop.MAX_DEFECT_ROUNDS + 1
        save_state(eng.state, self.home)

        with mock.patch("runner.git_ops.prepare_checker_checkout", return_value=self.home), \
             mock.patch("runner.git_ops.enforce_checker_readonly", return_value=[]):
            eng.run_once()

        self.assertEqual(self.gh.labels(self.repo, 10), {"ci-blocked"})
        st = load_state(self.home)
        self.assertEqual(st["parked"][f"{self.repo}#9"]["kind"], "ci_blocked")
        # Next poll keeps ci-blocked visible in queue
        eng.run_once()
        st = load_state(self.home)
        self.assertTrue(any(q["action_label"] == "ci-blocked" and q["number"] == 10 for q in st["queue"]))

    def test_needs_nick_visible_in_state_get_queue_and_one_click_flip_requeues(self) -> None:
        self.gh.add(self.repo, 10, "pr", "needs-nick", branch="mc/issue-9", body="Closes #9")
        self.gh.comments.append((self.repo, 10, "Some code defect found.\nVERDICT: DEFECTS"))
        self.gh.comments.append((self.repo, 10, "Runner guardrail: reached the 3-round defect cap. Escalating to `needs-nick`."))

        eng = self._make_engine(lambda *a, **kw: adapters.AgentRunResult(True, "claude", "maker", "MAKER_STATUS: READY", 0))
        eng.state["item_history"][f"{self.repo}#9"] = {"verdicts_count": 3, "pr_number": 10}
        save_state(eng.state, self.home)

        eng.run_once()
        st = load_state(self.home)
        self.assertEqual(len(st["needs_nick"]), 1)
        nn = st["needs_nick"][0]
        self.assertEqual(nn["repo"], self.repo)
        self.assertEqual(nn["number"], 10)
        self.assertEqual(nn["reason_category"], "round cap")
        self.assertEqual(nn["rounds_used"], 3)
        self.assertIn("VERDICT: DEFECTS", nn["verdict_summary"])

        app = DashboardApp(
            home=self.home,
            gh=self.gh,
            active_agy_getter=lambda: "controlman756@gmail.com",
            gui_detector=lambda: mock.Mock(running=False, process_count=0, window_titles=[], system_idle_ms=0),
        )
        mcp = MCPDispatcher(app)
        status, resp = mcp.handle_payload({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_queue", "arguments": {}}})
        self.assertEqual(status, 200)
        q_data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(len(q_data["needs_nick"]), 1)
        self.assertEqual(q_data["needs_nick"][0]["number"], 10)

        payload = app.resolve_needs_nick_item(self.repo, 10, "needs-maker", kind="pr", extra_rounds=2)
        self.assertEqual(payload["needs_nick"], [])
        self.assertEqual(self.gh.labels(self.repo, 10), {"needs-maker"})

        body = notify.build_body(self.repo, 10, "https://github.com/nickweseman/lift_log_native/pull/10", [])
        self.assertIn("https://makerchecker.nickweseman.com/#needs-nick", body)


if __name__ == "__main__":
    unittest.main()
