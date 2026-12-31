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
from tests.test_slots import StatefulGitHub, job_json, run_json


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

    def test_ci_only_round_cap_auto_extends_then_ci_blocked_not_needs_nick(self) -> None:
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

        # First CI-only cap hit auto-authorizes +1 extra round -> needs-maker (NOT needs-nick!)
        self.assertEqual(self.gh.labels(self.repo, 10), {"needs-maker"})
        st = load_state(self.home)
        self.assertEqual(st["item_history"][f"{self.repo}#9"]["extra_rounds"], 1)

        # After exhausting MAX_AUTO_CI_ROUND_GRANTS, it labels ci-blocked (NOT needs-nick) and stays visible in queue
        self.gh.items[(self.repo, 10)]["labels"] = {"needs-checker"}
        eng.state["item_history"][f"{self.repo}#9"]["auto_ci_grants"] = loop.MAX_AUTO_CI_ROUND_GRANTS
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
