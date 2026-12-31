"""The dashboard's "Needs a look" list, answering a question, and the watch on the runner itself."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from dashboard import watch
from dashboard.server import DashboardApp
from runner import notify, state
from runner.accounts import GuiStatus
from runner.config import RunnerConfig, WatchedRepo, atomic_write_json

from .test_slots import A, StatefulGitHub

SINCE = "2026-12-20T00:00:00Z"


class TestAttentionActions(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.gh = StatefulGitHub()
        self.gh.ensure_labels = mock.Mock(return_value=[])
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 2, "pr", "needs-nick", branch="mc/issue-1", body="Closes #1")
        atomic_write_json(self.home / "config.json", RunnerConfig(watched_repos=[WatchedRepo(A)]).to_dict())
        st = state.default_state()
        st["needs_nick"] = [{"repo": A, "number": 2, "kind": "pr", "issue_number": 1, "parked_at": SINCE, "reason": "?",
                             "question": "Which units?", "options": ["Metric", "Imperial"]}]
        st["attention"] = [{"repo": A, "number": 2, "kind": "pr", "problem": "stalled", "since": SINCE, "text": "t"}]
        state.save_state(st, self.home)
        self.app = DashboardApp(home=self.home, gh=self.gh, active_agy_getter=lambda: None,
                                gui_detector=lambda: GuiStatus(False, 0, [], 0))

    def test_answer_reaches_the_issue_the_agents_read(self) -> None:
        out = self.app.resolve_needs_nick_item(A, 2, "needs-maker", reason="Decision: Which units? Metric")
        self.assertEqual(self.gh.labels(A, 2), {"needs-maker"})
        self.assertIn((A, 1, "Decision: Which units? Metric"), [(c[0], c[1], c[2]) for c in self.gh.comments])
        self.assertEqual((out["needs_nick"], out["attention"]), ([], []))

    def test_park_keeps_a_label_so_it_cannot_get_lost(self) -> None:
        self.gh.items[(A, 2)]["labels"] = {"needs-maker"}  # "Needs a look" items have other labels than needs-nick
        self.app.resolve_needs_nick_item(A, 2, "park")
        self.assertEqual(self.gh.labels(A, 2), {"parked"})
        self.gh.ensure_labels.assert_called_once_with(A)
        self.app.resolve_needs_nick_item(A, 2, "needs-checker")
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})

    def test_new_problem_with_the_same_item_shows_again(self) -> None:
        self.app.resolve_needs_nick_item(A, 2, "park")
        st = state.load_state(self.home)
        st["attention"][0].update(problem="set_aside", since="2026-12-31T00:00:00Z")
        state.save_state(st, self.home)
        self.assertEqual(self.app.get_dashboard_payload()["attention"][0]["problem"], "set_aside")


class TestRunnerWatch(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.now = 1_800_000_000.0
        self.send = mock.Mock(return_value="id")
        self.watch = self.new()

    def new(self) -> watch.RunnerWatch:
        return watch.RunnerWatch(self.home, notify.AlertConfig(token="t"), self.send, lambda: self.now)

    def polled(self, status: str = "idle") -> None:
        st = state.default_state()
        at = datetime.fromtimestamp(self.now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        st["runner"].update(status=status, last_poll_at=at)
        state.save_state(st, self.home)

    def checks(self, n: int, w: watch.RunnerWatch | None = None) -> list[str]:
        out = []
        for _ in range(n):
            self.now += watch.CHECK_SECONDS
            out.append((w or self.watch).check())
        return out

    def test_one_email_per_outage_even_after_a_restart(self) -> None:
        self.polled()
        self.assertEqual(self.checks(3), ["ok"] * 3)
        out = self.checks(16)
        self.assertEqual(out.count("sent"), 1)
        self.assertNotIn("sent", self.checks(12, self.new()))
        self.polled()
        self.assertEqual(self.checks(1), ["ok"])
        self.checks(16)
        self.assertEqual(self.send.call_count, 2)  # a second outage

    def test_waking_up_from_sleep_is_not_an_outage(self) -> None:
        self.polled()
        self.checks(1)
        for _ in range(5):
            self.now += 8 * 3600
            self.assertEqual(self.checks(2), ["quiet"] * 2)
        self.send.assert_not_called()

    def test_runner_that_only_fails_is_reported(self) -> None:
        for _ in range(8):
            self.polled("error")
            self.checks(1)
        self.assertEqual(self.send.call_count, 1)

    def test_failed_email_is_tried_again(self) -> None:
        self.send.side_effect = [notify.EmailError("x"), "id"]
        self.polled()
        out = self.checks(16)
        self.assertEqual((out.count("failed"), out.count("sent")), (1, 1))

    def test_token_leaves_the_environment_and_off_means_off(self) -> None:
        env = {"CLOUDFLARE_EMAIL_API_TOKEN": "t", "MC_ALERT_EMAIL_ENABLED": "off"}
        with mock.patch.dict("os.environ", env), mock.patch.object(watch.threading, "Thread") as thread:
            self.assertFalse(watch.start(self.home))
            self.assertNotIn("CLOUDFLARE_EMAIL_API_TOKEN", watch.notify.os.environ)
            thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()
