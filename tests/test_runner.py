"""Comprehensive unit tests for the Maker-Checker Phase 3 runner."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner import accounts, adapters, config, git_ops, loop, quota, state
from runner.github_ops import GitHubClient, QueueItem


class TestRepoSetup(unittest.TestCase):
    def test_ensure_labels_creates_only_missing(self) -> None:
        gh = GitHubClient()
        calls: list[list[str]] = []

        def fake_run(args: list[str], timeout: int = 30) -> str:
            calls.append(args)
            return '[{"name": "Needs-Maker"}, {"name": "bug"}]' if args[1] == "list" else ""

        with mock.patch.object(gh, "_run", side_effect=fake_run):
            created = gh.ensure_labels("o/r")
        expected = [n for n in config.STATE_LABELS if n != "needs-maker"]
        self.assertEqual(created, expected)
        self.assertEqual(sorted(c[2] for c in calls if c[1] == "create"), sorted(expected))

    def test_ensure_clone_is_atomic_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            target = git_ops.repo_clone_dir("o/r", home=home)
            returncode = 0

            def fake_clone(cmd: list[str], **_kw: object) -> mock.Mock:
                work = Path(cmd[-1])
                (work / ".git").mkdir(parents=True)
                locked = work / ".git" / "obj"
                locked.write_text("x")
                locked.chmod(0o444)  # git object files are read-only
                self.assertFalse(target.exists())  # never visible until complete
                return mock.Mock(returncode=returncode, stdout="", stderr="nope")

            with mock.patch.object(git_ops.subprocess, "run", side_effect=fake_clone) as run:
                returncode = 1
                with self.assertRaises(RuntimeError):
                    git_ops.ensure_clone("o/r", home=home)
                self.assertEqual(list(target.parent.iterdir()), [])

                returncode = 0
                self.assertEqual(git_ops.ensure_clone("o/r", home=home), target)
                self.assertEqual(list(target.parent.iterdir()), [target])

                git_ops.ensure_clone("o/r", home=home)  # already cloned -> no second clone
                self.assertEqual(run.call_count, 2)


class FakeGitHub:
    def __init__(self, items: list[QueueItem] | None = None):
        self.items = list(items or [])
        self.prs: dict[int, dict] = {}
        self.issues: dict[int, dict] = {}
        self.comments: list[tuple[str, str, int, str]] = []
        self.flips: list[tuple[str, str, int, str, str]] = []
        self.added_labels: list[tuple[str, str, int, str]] = []
        self.removed_labels: list[tuple[str, str, int, str]] = []
        self.merged: list[tuple[str, int]] = []
        self.ensured: list[str] = []

    def ensure_labels(self, repo: str) -> list[str]:
        self.ensured.append(repo)
        return []

    def get_default_branch(self, repo: str) -> str:
        return "master"

    def list_actionable_items(self, repo: str) -> list[QueueItem]:
        return [it for it in self.items if it.repo == repo]

    def get_issue(self, repo: str, number: int) -> dict:
        return self.issues.get(number, {"number": number, "title": f"Issue {number}", "body": "A1: works"})

    def get_pr(self, repo: str, number: int) -> dict:
        return self.prs[number]

    def find_open_pr_for_branch(self, repo: str, branch: str) -> dict | None:
        for pr in self.prs.values():
            if pr.get("headRefName") == branch:
                return pr
        return None

    def add_label(self, repo: str, kind: str, number: int, label: str) -> None:
        self.added_labels.append((repo, kind, number, label))

    def remove_label(self, repo: str, kind: str, number: int, label: str) -> None:
        self.removed_labels.append((repo, kind, number, label))

    def flip_label(self, repo: str, kind: str, number: int, remove_lbl: str, add_lbl: str) -> None:
        self.flips.append((repo, kind, number, remove_lbl, add_lbl))

    def comment(self, repo: str, kind: str, number: int, body: str) -> None:
        self.comments.append((repo, kind, number, body))

    def list_check_runs(self, repo: str, sha: str) -> list[dict]:
        return []

    def get_branch_sha(self, repo: str, branch: str) -> str:
        return ""

    def merge_commit(self, repo: str, pr_number: int) -> str:
        return ""

    def list_open_items(self, repo: str) -> list[dict]:
        return []

    def has_active_workflows(self, repo: str) -> bool:
        return False

    def squash_merge(self, repo: str, pr_number: int, head_sha: str = "") -> None:
        self.merged.append((repo, pr_number))


class TestConfigAndAssignment(unittest.TestCase):
    def test_config_validation_blocks_identical_and_self_repo(self) -> None:
        cfg = config.RunnerConfig(
            maker="claude",
            checker="claude",
            watched_repos=[config.WatchedRepo(repo="nickweseman/makerchecker")],
        )
        errs = cfg.validate()
        self.assertTrue(any("identical" in e for e in errs))
        self.assertTrue(any("excluded" in e for e in errs))

    def test_config_allows_agy_vs_agy_different_accounts(self) -> None:
        cfg = config.RunnerConfig(
            maker="agy:trumpernickel2@yahoo.com",
            checker="agy:controlman756@gmail.com",
            mode="round_robin",
            watched_repos=[config.WatchedRepo(repo="nickweseman/lift_log")],
        )
        self.assertEqual(cfg.validate(), [])

    def test_round_robin_swaps_and_persists(self) -> None:
        cfg = config.RunnerConfig(
            maker="claude",
            checker="agy:controlman756@gmail.com",
            mode="round_robin",
        )
        st = state.default_state()
        a1 = state.choose_next_assignment(cfg, st)
        self.assertEqual(a1, {"maker": "claude", "checker": "agy:controlman756@gmail.com"})
        state.record_assignment(st, a1, "nickweseman/lift_log#1")

        a2 = state.choose_next_assignment(cfg, st)
        self.assertEqual(a2, {"maker": "agy:controlman756@gmail.com", "checker": "claude"})
        state.record_assignment(st, a2, "nickweseman/lift_log#2")

        a3 = state.choose_next_assignment(cfg, st)
        self.assertEqual(a3, {"maker": "claude", "checker": "agy:controlman756@gmail.com"})

    def test_persistent_never_swaps(self) -> None:
        cfg = config.RunnerConfig(
            maker="claude",
            checker="agy:controlman756@gmail.com",
            mode="persistent",
        )
        st = state.default_state()
        state.record_assignment(st, {"maker": "claude", "checker": "agy:controlman756@gmail.com"}, "r#1")
        self.assertEqual(state.choose_next_assignment(cfg, st), {"maker": "claude", "checker": "agy:controlman756@gmail.com"})


class TestQuotaAndParsers(unittest.TestCase):
    def test_parse_agy_usage_thresholds(self) -> None:
        ok_payload = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.20, "reset_time": "2026-12-28T05:00:00Z"},
                            {"window": "weekly", "remaining_fraction": 0.15, "reset_time": "2027-01-03T00:00:00Z"},
                        ],
                    }]
                },
            },
        })
        res = quota.parse_agy_usage_json(ok_payload, "agy:controlman756@gmail.com")
        self.assertTrue(res.ok)

        low_payload = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.19, "reset_time": "2026-12-28T05:00:00Z"},
                            {"window": "weekly", "remaining_fraction": 0.80, "reset_time": "2027-01-03T00:00:00Z"},
                        ],
                    }]
                },
            },
        })
        res2 = quota.parse_agy_usage_json(low_payload, "agy:controlman756@gmail.com")
        self.assertFalse(res2.ok)
        self.assertEqual(res2.reset_time, "2026-12-28T05:00:00Z")

    def test_parse_claude_usage_thresholds(self) -> None:
        payload = json.dumps({
            "is_error": False,
            "usage": {"output_tokens": 0},
            "result": (
                "Current session: 8% used · 4h 13m of 5h · resets Dec 27, 6:50pm (America/Chicago)\n"
                "Current week (all models): 2% used · day 1 of 7 · resets Jan 3, 2027, 9am (America/Chicago)\n"
            ),
        })
        res = quota.parse_claude_usage_json(payload)
        self.assertTrue(res.ok)
        self.assertEqual(len(res.windows), 2)

        low_payload = json.dumps({
            "is_error": False,
            "usage": {"output_tokens": 0},
            "result": (
                "Current session: 86% used · resets Dec 27, 6:50pm (America/Chicago)\n"
                "Current week (all models): 20% used · resets Jan 3, 2027, 9am (America/Chicago)\n"
            ),
        })
        res2 = quota.parse_claude_usage_json(low_payload)
        self.assertFalse(res2.ok)
        self.assertIn("Dec 27", res2.reset_time)

    def test_clean_claude_env_strips_api_key(self) -> None:
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret"}):
            env = quota.clean_claude_env()
            self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_verdict_and_maker_status_parsers(self) -> None:
        self.assertEqual(adapters.parse_verdict("Review body\n\nVERDICT: APPROVED\n"), "APPROVED")
        self.assertEqual(adapters.parse_verdict("Review body\nVERDICT: DEFECTS"), "DEFECTS")
        self.assertEqual(adapters.parse_verdict("Review body\nVERDICT: NEEDS-NICK"), "NEEDS-NICK")
        self.assertIsNone(adapters.parse_verdict("Review body\n**VERDICT: APPROVED**"))
        self.assertIsNone(adapters.parse_verdict("VERDICT: APPROVED\nextra text"))

        self.assertEqual(adapters.parse_maker_status("PR ready\nMAKER_STATUS: READY\n"), "READY")
        self.assertEqual(adapters.parse_maker_status("Blocked\nMAKER_STATUS: NEEDS-NICK"), "NEEDS-NICK")
        self.assertIsNone(adapters.parse_maker_status("Done!"))


class TestStateMachineGuardrails(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        cfg = config.RunnerConfig(
            maker="claude",
            checker="agy:controlman756@gmail.com",
            mode="persistent",
            agent_pool=["claude", "agy:controlman756@gmail.com"],
            watched_repos=[
                config.WatchedRepo(
                    repo="nickweseman/lift_log",
                    added_at="2026-12-27T12:00:00Z",
                    confirmed_preexisting=[],
                )
            ],
        )
        config.atomic_write_json(config.get_config_path(self.home), cfg.to_dict())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _ok_quota(self, agent: str, _allow_switch: bool = True) -> quota.QuotaCheckResult:
        return quota.QuotaCheckResult(agent=agent, ok=True)

    def _make_engine(self, gh: FakeGitHub, quota_fn=None, agent_fn=None) -> loop.RunnerEngine:
        return loop.RunnerEngine(
            home=self.home,
            gh=gh,
            quota_checker=quota_fn or self._ok_quota,
            agent_runner=agent_fn or (lambda *a, **k: adapters.AgentRunResult(True, a[0], a[1], "VERDICT: APPROVED", 0)),
            gui_detector=lambda: accounts.GuiStatus(False, 0, [], 999999),
            active_agy_getter=lambda: "controlman756@gmail.com",
            agy_switcher=lambda email: "controlman756@gmail.com",
            agy_restorer=lambda prev: True,
        )

    def test_preexisting_labeled_item_not_picked_up_until_confirmed(self) -> None:
        item = QueueItem(
            repo="nickweseman/lift_log",
            kind="issue",
            number=5,
            title="Old issue",
            body="Spec",
            labels=["needs-maker"],
            action_label="needs-maker",
            labeled_at="2026-12-20T00:00:00Z",  # before added_at
        )
        gh = FakeGitHub([item])
        called = []
        eng = self._make_engine(gh, agent_fn=lambda *a, **k: called.append(a))
        st = eng.run_once()
        self.assertEqual(called, [])
        self.assertIn("nickweseman/lift_log#5", st["parked"])
        self.assertEqual(st["parked"]["nickweseman/lift_log#5"]["kind"], "preexisting")

    def test_quota_park_and_dashboard_reassign(self) -> None:
        item = QueueItem(
            repo="nickweseman/lift_log",
            kind="issue",
            number=10,
            title="New feature",
            body="A1: test",
            labels=["needs-maker"],
            action_label="needs-maker",
            labeled_at="2026-12-27T18:00:00Z",
        )
        gh = FakeGitHub([item])

        def low_quota(agent: str, _allow: bool = True) -> quota.QuotaCheckResult:
            if agent == "claude":
                return quota.QuotaCheckResult(agent=agent, ok=False, reset_time="2099-01-01T00:00:00Z")
            return quota.QuotaCheckResult(agent=agent, ok=True)

        eng = self._make_engine(gh, quota_fn=low_quota)
        st = eng.run_once()
        self.assertEqual(gh.flips, [])  # label unchanged
        self.assertEqual(len(gh.comments), 1)  # commented once
        self.assertIn("nickweseman/lift_log#10", st["parked"])

        # Dashboard writes reassign_requests for parked item
        cfg = config.load_config(self.home)
        cfg.reassign_requests["nickweseman/lift_log#10"] = {
            "maker": "agy:trumpernickel2@yahoo.com",
            "checker": "agy:controlman756@gmail.com",
            "requested_at": "2026-12-27T18:05:00Z",
        }
        config.atomic_write_json(config.get_config_path(self.home), cfg.to_dict())

        applied = state.apply_reassign_requests(cfg, st)
        self.assertEqual(applied, ["nickweseman/lift_log#10"])
        self.assertEqual(
            st["parked"]["nickweseman/lift_log#10"]["locked_assignment"]["maker"],
            "agy:trumpernickel2@yahoo.com",
        )

    def test_three_round_defect_cap_and_checker_readonly_flag(self) -> None:
        item = QueueItem(
            repo="nickweseman/lift_log",
            kind="pr",
            number=20,
            title="PR 20",
            body="Closes #19",
            labels=["needs-checker"],
            action_label="needs-checker",
            labeled_at="2026-12-27T18:00:00Z",
            head_branch="mc/issue-19",
        )
        gh = FakeGitHub([item])
        gh.prs[20] = {
            "number": 20,
            "title": "PR 20",
            "body": "Closes #19",
            "labels": [{"name": "needs-checker"}],
            "state": "OPEN",
            "headRefName": "mc/issue-19",
            "comments": [],
        }

        eng = self._make_engine(
            gh,
            agent_fn=lambda *a, **k: adapters.AgentRunResult(True, a[0], a[1], "Defect on A1\nVERDICT: DEFECTS", 0),
        )
        with (
            mock.patch.object(git_ops, "prepare_checker_checkout", return_value=self.home),
            mock.patch.object(git_ops, "enforce_checker_readonly", side_effect=[[" M public/app.js"], [], []]),
        ):
            eng.run_once()  # Round 1 -> needs-maker + readonly warning comment
            self.assertEqual(gh.flips[-1], ("nickweseman/lift_log", "pr", 20, "needs-checker", "needs-maker"))
            self.assertTrue(any("Checker modified files" in c[3] for c in gh.comments))

            eng.run_once()  # Round 2 -> needs-maker
            self.assertEqual(gh.flips[-1], ("nickweseman/lift_log", "pr", 20, "needs-checker", "needs-maker"))

            eng.run_once()  # Round 3 -> 3-round cap -> needs-nick
            self.assertEqual(gh.flips[-1], ("nickweseman/lift_log", "pr", 20, "needs-checker", "needs-nick"))

    def test_unparseable_verdict_is_tried_three_times_then_needs_nick(self) -> None:
        item = QueueItem(
            repo="nickweseman/lift_log",
            kind="pr",
            number=25,
            title="PR 25",
            body="Closes #24",
            labels=["needs-checker"],
            action_label="needs-checker",
            labeled_at="2026-12-27T18:00:00Z",
            head_branch="mc/issue-24",
        )
        gh = FakeGitHub([item])
        gh.prs[25] = {
            "number": 25,
            "title": "PR 25",
            "body": "Closes #24",
            "labels": [{"name": "needs-checker"}],
            "state": "OPEN",
            "headRefName": "mc/issue-24",
            "comments": [],
        }
        eng = self._make_engine(
            gh,
            agent_fn=lambda *a, **k: adapters.AgentRunResult(True, a[0], a[1], "Looks good I think", 0),
        )
        with (
            mock.patch.object(git_ops, "prepare_checker_checkout", return_value=self.home),
            mock.patch.object(git_ops, "enforce_checker_readonly", return_value=[]),
        ):
            eng.run_once()  # 1st unparseable -> retry (no label flip)
            self.assertEqual(gh.flips, [])
            eng.run_once()  # 2nd -> retry after a wait
            eng.run_once()
            self.assertEqual(gh.flips, [])
            st = state.load_state(self.home)
            st["item_history"]["nickweseman/lift_log#24"]["retry_after"] = ""
            state.save_state(st, self.home)
            eng.run_once()  # 3rd unparseable -> needs-nick
            self.assertEqual(gh.flips[-1], ("nickweseman/lift_log", "pr", 25, "needs-checker", "needs-nick"))

    def test_crash_recovery_relaunches_twice_then_escalates(self) -> None:
        gh = FakeGitHub([])
        eng = self._make_engine(gh)

        # Simulate dead PID on 1st interruption
        st = state.default_state()
        st["in_flight"] = {
            "repo": "nickweseman/lift_log",
            "issue_number": 30,
            "pr_number": None,
            "pid": 9999999,
            "interruptions": 0,
            "locked_assignment": {"maker": "claude", "checker": "agy:controlman756@gmail.com"},
        }
        state.save_state(st, self.home)
        st1 = eng.run_once()
        self.assertIsNone(st1["in_flight"])
        self.assertEqual(st1["item_history"]["nickweseman/lift_log#30"]["interruptions"], 1)
        self.assertEqual(gh.added_labels, [])

        # Simulate dead PID on 3rd interruption -> escalate to needs-nick
        st1["in_flight"] = {
            "repo": "nickweseman/lift_log",
            "issue_number": 30,
            "pr_number": None,
            "pid": 9999999,
            "interruptions": 2,
            "locked_assignment": {"maker": "claude", "checker": "agy:controlman756@gmail.com"},
        }
        state.save_state(st1, self.home)
        st2 = eng.run_once()
        self.assertIsNone(st2["in_flight"])
        self.assertIn(("nickweseman/lift_log", "issue", 30, "needs-nick"), gh.added_labels)

    def test_merge_gate_merges_or_routes_conflict(self) -> None:
        item = QueueItem(
            repo="nickweseman/lift_log",
            kind="pr",
            number=40,
            title="PR 40",
            body="Closes #39",
            labels=["approved"],
            action_label="approved",
            labeled_at="2026-12-27T18:00:00Z",
            head_branch="mc/issue-39",
        )
        gh = FakeGitHub([item])
        gh.prs[40] = {
            "number": 40,
            "title": "PR 40",
            "body": "Closes #39",
            "labels": [{"name": "approved"}],
            "state": "OPEN",
            "headRefName": "mc/issue-39",
            "mergeable": "CONFLICTING",
        }
        eng = self._make_engine(gh)
        st = eng.run_once()
        self.assertEqual(gh.merged, [])
        self.assertEqual(gh.flips[-1], ("nickweseman/lift_log", "pr", 40, "approved", "needs-maker"))
        self.assertTrue(st["item_history"]["nickweseman/lift_log#39"]["is_conflict_delta"])

        # Now MERGEABLE -> squash merges!
        gh.prs[40]["mergeable"] = "MERGEABLE"
        eng.run_once()
        self.assertEqual(gh.merged, [("nickweseman/lift_log", 40)])


if __name__ == "__main__":
    unittest.main()
