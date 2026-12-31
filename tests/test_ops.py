"""Account rotation, the CI merge gate, self-update, the secrets store, and the maker's Cloudflare login."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner import __main__ as cli
from runner import adapters, config, loop, quota, secrets_store, selfupdate
from runner.github_ops import GitHubClient
from tests.test_slots import A, B, AGY1, AGY2, AGY3, AGY4, NOT_ACQUIRED, SHA, EngineCase, job_json, run_json

FAR = "2099-01-01T00:00:00Z"


def check(name: str, conclusion: str | None = "success", run_id: int = 0, app: str = "", **kw) -> dict:
    slug = app or ("github-actions" if run_id else "cloudflare-workers-and-pages")
    return {"id": 900 + run_id, "name": name, "status": "completed" if conclusion else "in_progress",
            "conclusion": conclusion, "app": {"slug": slug, "name": slug},
            "details_url": f"https://example.test/o/alpha/actions/runs/{run_id}/job/5" if run_id else "https://example.test/x", **kw}


class RotationCase(EngineCase):
    KEY = f"{A}#1"

    def low_quota(self, *agents: str) -> None:
        for agent in agents:
            self.low[agent] = quota.QuotaCheckResult(agent, False, reset_time=FAR,
                                                     windows=[quota.QuotaWindow("5h", 1.0, FAR, 20.0)])

    def fix_round(self, maker: str, checker: str, label: str = "needs-maker") -> dict:
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 2, "pr", label, branch="mc/issue-1", body="Closes #1")
        self.eng.state["item_history"][self.KEY] = {"locked_assignment": {"maker": maker, "checker": checker}}
        self.held(A)
        return self.tick()


class TestRotation(RotationCase):
    def test_fix_round_moves_to_the_next_agy_account_at_once(self) -> None:
        self.low_quota(AGY1)
        st = self.fix_round(AGY1, "claude")
        expected = next(a for a in config.load_config(self.home).agent_pool if a.startswith("agy:") and a != AGY1)
        self.assertEqual(self.sessions, [(expected, "maker", A)])
        self.assertEqual(st["item_history"][self.KEY]["locked_assignment"], {"maker": expected, "checker": "claude"})
        self.assertNotIn(self.KEY, st["parked"])
        event = self.events("account_rotated")[0]
        self.assertEqual((event["data"]["previous"], event["data"]["account"]), (AGY1, expected))

    def test_rotation_follows_pool_order_and_never_picks_the_other_role(self) -> None:
        self.write_config(agent_pool=["claude", AGY3, AGY2, AGY1])
        self.low_quota(AGY1)
        self.fix_round(AGY1, AGY3)
        self.assertEqual(self.sessions[0][0], AGY2)

    def test_low_claude_checker_moves_to_agy(self) -> None:
        self.low_quota("claude")
        self.fix_round(AGY1, "claude", "needs-checker")
        self.assertEqual(self.sessions[0][1], "checker")
        self.assertIn(self.sessions[0][0], (AGY2, AGY3, AGY4))

    def test_waiting_item_starts_when_any_account_recovers_and_low_ones_are_not_rechecked(self) -> None:
        self.low_quota(AGY1, AGY2, AGY3, AGY4)
        st = self.fix_round(AGY1, "claude")
        self.assertEqual((self.sessions, st["parked"][self.KEY]["kind"]), ([], "quota"))
        calls = len(self.quota_calls)
        self.tick()
        self.assertEqual(len(self.quota_calls), calls)  # each check would switch the machine's login
        del self.low[AGY3]
        self.eng.state["last_seen_quotas"][AGY3]["reset_time"] = "2026-01-01T00:00:00Z"
        self.eng.state["last_seen_quotas"][AGY3]["checked_at"] = "2026-01-01T00:00:00Z"
        self.tick()
        self.assertEqual(self.sessions[0][0], AGY3)


class TestAntigravityOpen(RotationCase):
    """Antigravity is open on AGY1's login, so no other agy account can run. AGY1 must take over."""

    def setUp(self) -> None:
        super().setUp()
        self.gui = True

    def fresh(self, *agents: str) -> None:
        for agent in agents:
            self.eng._check_quota(self.eng.state, agent)
        self.quota_calls.clear()

    def test_locked_item_moves_to_the_logged_in_account(self) -> None:
        for figures in ("fresh", "none"):
            with self.subTest(figures=figures):
                if figures == "fresh":
                    self.fresh(AGY1, AGY2, AGY3)
                st = self.fix_round(AGY2, "claude")
                self.assertEqual(self.sessions, [(AGY1, "maker", A)])
                self.assertEqual(st["item_history"][self.KEY]["locked_assignment"], {"maker": AGY1, "checker": "claude"})
                self.assertNotIn(self.KEY, st["parked"])
                self.assertEqual(self.events("account_rotated")[-1]["data"]["previous"], AGY2)
                self.assertEqual(self.active, AGY1.split(":")[1])  # the login was never switched
                self.release_all()
                self.sessions.clear()
                self.eng = self.make_engine()

    def test_locked_checker_moves_to_the_logged_in_account(self) -> None:
        self.fresh(AGY2)
        self.fix_round("claude", AGY2, "needs-checker")
        self.assertEqual(self.sessions, [(AGY1, "checker", A)])

    def test_waits_if_the_logged_in_account_is_the_other_role_then_starts_once_closed(self) -> None:
        self.fresh(AGY1, AGY2, AGY3)
        st = self.fix_round(AGY2, AGY1)
        self.assertEqual((self.sessions, st["parked"][self.KEY]["kind"]), ([], "gui"))
        self.assertEqual(self.gh.comments, [])
        self.gui = False
        st = self.tick()
        self.assertEqual(self.sessions, [(AGY2, "maker", A)])
        self.assertNotIn(self.KEY, st["parked"])

    def test_waits_if_the_logged_in_account_is_low(self) -> None:
        self.low_quota(AGY1)
        st = self.fix_round(AGY2, "claude")
        self.assertEqual((self.sessions, st["parked"][self.KEY]["kind"]), ([], "gui"))
        self.assertEqual(self.gh.comments, [])

    def test_new_item_with_fresh_figures_uses_the_logged_in_account(self) -> None:
        self.write_config(maker=AGY2, checker="claude", agent_pool=["grok", "claude", AGY3, AGY2, AGY1])
        self.fresh(AGY1, AGY2, AGY3)
        self.gh.add(A, 1, "issue", "needs-maker")
        self.held(A)
        self.tick()
        self.assertEqual(self.sessions, [(AGY1, "maker", A)])
        self.assertEqual(self.events("account_claimed")[0]["data"]["fallback_reasons"], {"maker": "gui"})

    def test_blocked_checker_does_not_hold_up_the_maker_or_lose_its_place(self) -> None:
        self.write_config(maker="claude", checker=AGY2)
        self.gh.add(A, 1, "issue", "needs-maker")
        self.held(A)
        st = self.tick()
        self.assertEqual(self.sessions, [("claude", "maker", A)])
        self.assertEqual(st["item_history"][self.KEY]["locked_assignment"], {"maker": "claude", "checker": AGY2})

    def test_low_checker_with_only_blocked_replacements_does_not_hold_up_the_maker(self) -> None:
        self.low_quota("claude")
        self.gh.add(A, 1, "issue", "needs-maker")
        self.eng.state["item_history"][self.KEY] = {"locked_assignment": {"maker": AGY1, "checker": "claude"}}
        self.held(A)
        self.tick()
        self.assertEqual(self.sessions, [(AGY1, "maker", A)])

    def test_uses_the_logged_in_account_while_another_session_runs_on_it(self) -> None:
        self.gh.add(B, 7, "issue", "needs-maker")
        self.eng.state["item_history"][f"{B}#7"] = {"locked_assignment": {"maker": AGY1, "checker": "claude"}}
        self.held(B)
        self.tick()
        self.fix_round(AGY2, "claude")
        self.assertEqual(sorted(self.sessions), sorted([(AGY1, "maker", B), (AGY1, "maker", A)]))


class TestMergeGate(EngineCase):
    KEY = f"{A}#1"

    def approved(self, *checks: dict) -> dict:
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 2, "pr", "approved", branch="mc/issue-1", body="Closes #1")
        self.gh.checks = list(checks)
        self.held(A)
        return self.tick()

    def test_all_checks_passed_merges_the_checked_commit(self) -> None:
        self.approved(check("test", run_id=11), check("lint", "skipped", 11), check("Pages", "neutral"))
        self.assertEqual((self.gh.merged, self.gh.merge_pins), ([(A, 2)], [SHA]))
        self.assertIn("merge allowed; green", self.events("merge_gate")[0]["message"])

    def test_repo_without_ci_merges_as_before(self) -> None:
        self.approved()
        self.assertEqual(self.gh.merged, [(A, 2)])

    def test_repo_with_ci_waits_for_the_first_check_but_not_forever(self) -> None:
        self.gh.has_ci = True
        st = self.approved()
        self.assertEqual(self.gh.merged, [])
        st["item_history"][self.KEY]["merge_gate"]["since"] = "2026-01-01T00:00:00Z"
        self.tick()
        self.assertEqual(self.gh.merged, [(A, 2)])

    def test_running_check_blocks_and_is_logged_once(self) -> None:
        st = self.approved(check("test", run_id=11), check("ios", None, 12))
        self.tick()
        self.assertEqual(self.gh.merged, [])
        self.assertIn("ios (in_progress)", st["queue"][0]["waiting_reason"])
        self.assertEqual(len(self.events("merge_gate")), 1)

    def failed_ios(self) -> dict:
        self.gh.runs[12] = run_json(12, conclusion="failure")
        self.gh.jobs[12] = [job_json(5, "simulator", "failure", [("Run tests", "failure")])]
        self.gh.logs[5] = "##[error]assert failed"
        return self.approved(check("test", run_id=11), check("simulator", "failure", 12))

    def test_failed_job_starts_a_fix_round_instead_of_merging(self) -> None:
        st = self.failed_ios()
        self.assertEqual(self.gh.merged, [])
        self.assertEqual(self.gh.labels(A, 2), {"needs-maker"})
        self.assertEqual(st["item_history"][self.KEY]["verdicts_count"], 1)
        self.tick()
        self.assertEqual(self.sessions[0][1], "maker")
        self.assertIn("Run tests", self.prompts[0])
        self.assertIn("assert failed", self.prompts[0])

    def test_failed_job_at_the_defect_cap_goes_to_nick(self) -> None:
        self.eng.state["item_history"][self.KEY] = {"verdicts_count": loop.MAX_DEFECT_ROUNDS - 1}
        self.failed_ios()
        self.assertEqual((self.gh.merged, self.gh.labels(A, 2)), ([], {"needs-nick"}))

    def test_capacity_reruns_then_goes_to_nick(self) -> None:
        self.gh.annotations[5] = [NOT_ACQUIRED]
        self.gh.jobs[12] = [job_json(5, "simulator", "cancelled")]
        self.gh.runs[12] = run_json(12, conclusion="cancelled")
        self.approved(check("simulator", "cancelled", 12))
        self.assertEqual((self.gh.merged, self.gh.reruns, self.gh.labels(A, 2)), ([], [12], {"approved"}))
        for attempt in (2, 3, 4):
            self.gh.runs[12]["run_attempt"] = attempt
            self.tick()
        self.assertEqual((self.gh.merged, self.gh.reruns, self.gh.labels(A, 2)), ([], [12] * 3, {"ci-blocked"}))

    def test_cancelled_run_is_rerun_once_then_goes_to_nick(self) -> None:
        self.gh.runs[12] = run_json(12, conclusion="cancelled")
        self.gh.jobs[12] = [job_json(5, "simulator", "cancelled", [("Run tests", "cancelled")])]
        self.approved(check("simulator", "cancelled", 12))
        self.assertEqual((self.gh.merged, self.gh.reruns, self.gh.labels(A, 2)), ([], [12], {"approved"}))
        self.eng.state["item_history"][self.KEY]["gate_rerun_at"] = "2026-12-01T00:00:00Z"
        self.tick()
        self.assertEqual((self.gh.merged, self.gh.reruns, self.gh.labels(A, 2)), ([], [12], {"needs-nick"}))

    def test_run_replaced_by_a_newer_green_one_does_not_block(self) -> None:
        self.gh.runs = {12: run_json(12, conclusion="cancelled"), 13: run_json(13)}
        self.approved(check("simulator", "cancelled", 12), check("simulator", "success", 13))
        self.assertEqual(self.gh.merged, [(A, 2)])

    def test_failed_push_run_blocks_even_if_the_pull_request_run_is_green(self) -> None:
        self.gh.runs = {12: run_json(12, conclusion="failure", event="push"), 13: run_json(13)}
        self.gh.jobs[12] = [job_json(5, "simulator", "failure", [("Run tests", "failure")])]
        self.approved(check("simulator", "failure", 12), check("simulator", "success", 13))
        self.assertEqual((self.gh.merged, self.gh.labels(A, 2)), ([], {"needs-maker"}))

    def test_failed_check_of_another_app_is_a_fix_round(self) -> None:
        self.approved(check("Cloudflare Pages", "failure", output={"title": "Build failed", "summary": "npm run build"}))
        self.assertEqual((self.gh.merged, self.gh.labels(A, 2)), ([], {"needs-maker"}))
        self.assertIn("Build failed", self.gh.comments[-1][2])

    def test_unreadable_checks_block_the_merge(self) -> None:
        with mock.patch.object(self.gh, "list_check_runs", side_effect=RuntimeError("HTTP 502")):
            self.approved()
        self.assertEqual((self.gh.merged, self.gh.labels(A, 2)), ([], {"approved"}))

    def test_github_calls(self) -> None:
        gh = GitHubClient()
        pages = ['{"check_runs": [' + ",".join(["{}"] * 100) + "]}", '{"check_runs": [{}]}']
        with mock.patch.object(gh, "_run", side_effect=pages) as run:
            self.assertEqual(len(gh.list_check_runs("o/r", SHA)), 101)
            self.assertIn("page=2", run.call_args.args[0])
            self.assertFalse(any("&" in a for a in run.call_args.args[0]))
        with mock.patch.object(gh, "_run") as run:
            gh.squash_merge("o/r", 5, SHA)
            self.assertEqual(run.call_args.args[0][-2:], ["--match-head-commit", SHA])


class TestSelfUpdateWhenIdle(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.updater = mock.Mock(running="a" * 40)
        self.updater.prepare.return_value = "b" * 40
        self.eng.updater = self.updater

    def test_idle_runner_restarts_and_logs_both_commits(self) -> None:
        self.tick()
        self.assertTrue(self.eng.update_if_idle())
        self.updater.restart.assert_called_once()
        data = self.events("self_update")[0]["data"]
        self.assertEqual((data["old_commit"], data["new_commit"]), ("a" * 40, "b" * 40))

    def test_never_while_a_session_runs(self) -> None:
        self.held(A)
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        self.assertFalse(self.eng.update_if_idle())
        self.eng.state["slots"], saved = {}, self.eng.state["slots"]
        self.assertFalse(self.eng.update_if_idle())  # its thread is still alive
        self.eng.state["slots"] = saved
        self.hold[A].set()
        self.settle()
        self.updater.prepare.assert_not_called()
        self.assertTrue(self.eng.update_if_idle())

    def test_queued_items_and_ci_watches_do_not_hold_it_back(self) -> None:
        self.eng.state["queue"] = [{"number": 1}]
        self.eng.state["ci_pending"] = {f"{A}#1": {}}
        self.assertTrue(self.eng.update_if_idle())
        self.updater.restart.assert_called_once()

    def test_loop_updates_before_the_poll_that_would_fill_the_slots(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        order = []
        self.updater.restart.side_effect = lambda: order.append(("restart", dict(self.eng.state["slots"])))
        with mock.patch.object(self.eng, "tick", side_effect=lambda: order.append(("poll", None))), \
                mock.patch.object(loop.time, "sleep"), \
                mock.patch.object(self.eng, "_sleep_until_next_poll", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.eng.run_forever()
        self.assertEqual(order, [("restart", {}), ("poll", None)])  # a restart that failed still polls
        self.updater.restart_failed.assert_called_once()

    def test_skip_reason_is_logged_once_and_start_records_the_commit(self) -> None:
        self.updater.prepare.side_effect = selfupdate.UpdateSkipped("the folder has uncommitted changes")
        self.assertFalse(self.eng.update_if_idle())
        self.assertFalse(self.eng.update_if_idle())
        self.assertEqual(len(self.events("self_update_skipped")), 1)
        self.eng.state["runner"]["commit"] = "c" * 40
        self.eng._note_start()
        self.assertIn("aaaaaaa (was ccccccc)", self.events("runner_started")[0]["message"])


class TestUpdaterGit(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.live, self.dev = base / "live", base / "dev"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(base / "origin.git")], check=True)
        subprocess.run(["git", "clone", "-q", str(base / "origin.git"), str(self.dev)], check=True, capture_output=True)
        for package in ("runner", "dashboard"):
            (self.dev / package).mkdir()
            (self.dev / package / "__init__.py").touch()
            (self.dev / package / "__main__.py").touch()
        self.push("one")
        subprocess.run(["git", "clone", "-q", str(base / "origin.git"), str(self.live)], check=True, capture_output=True)
        self.start = mock.Mock()
        self.up = selfupdate.Updater(self.live, self.start)

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()

    def push(self, text: str, path: str = "file.txt") -> str:
        (self.dev / path).write_text(text)
        self.git(self.dev, "add", "-A")
        self.git(self.dev, "commit", "-qm", "change")
        self.git(self.dev, "push", "-q", "origin", "HEAD:master")
        return self.git(self.dev, "rev-parse", "HEAD")

    def test_pulls_only_when_master_moved(self) -> None:
        self.assertEqual(self.up.prepare(), "")
        new = self.push("two")
        self.assertEqual(self.up.prepare(), new)
        self.assertEqual((self.live / "file.txt").read_text(), "two")
        self.up.restart()
        self.start.assert_called_once()

    def test_code_already_pulled_by_hand_still_restarts(self) -> None:
        new = self.push("two")
        self.git(self.live, "pull", "-q")
        self.assertEqual(self.up.prepare(), new)

    def test_never_touches_edits_or_another_branch(self) -> None:
        self.push("two")
        (self.live / "file.txt").write_text("mine")
        with self.assertRaisesRegex(selfupdate.UpdateSkipped, "uncommitted"):
            self.up.prepare()
        self.assertEqual((self.live / "file.txt").read_text(), "mine")
        self.git(self.live, "checkout", "-q", "--", "file.txt")
        self.git(self.live, "checkout", "-qb", "feature")
        with self.assertRaisesRegex(selfupdate.UpdateSkipped, "feature"):
            self.up.prepare()

    def test_code_that_does_not_load_is_not_started_or_retried(self) -> None:
        self.push("raise RuntimeError('broken')", "runner/__main__.py")
        with self.assertRaisesRegex(selfupdate.UpdateSkipped, "broken"):
            self.up.prepare()
        self.assertEqual(self.up.prepare(), "")
        fixed = self.push("", "runner/__main__.py")
        self.assertEqual(self.up.prepare(), fixed)


class TestSecretsStore(unittest.TestCase):
    TOKEN = "t" * 40

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"MAKERCHECKER_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch.object(cli, "configure_windowless_stdio"):
            code = cli.main(["secrets", *args])
        return code, out.getvalue()

    def test_clipboard_value_is_stored_cleared_and_never_shown(self) -> None:
        with mock.patch.object(secrets_store, "read_clipboard", return_value=self.TOKEN + "\r\n"), \
                mock.patch.object(secrets_store, "clear_clipboard") as clear:
            code, out = self.cli("set", "maker-cloudflare", "CLOUDFLARE_API_TOKEN")
        self.assertEqual(code, 0)
        clear.assert_called_once()
        self.assertEqual(secrets_store.maker_env(), {"CLOUDFLARE_API_TOKEN": self.TOKEN})
        self.assertNotIn(self.TOKEN, out + self.cli("list")[1])

    def test_wrong_clipboard_is_refused_without_echo_or_clearing(self) -> None:
        with mock.patch.object(secrets_store, "read_clipboard", return_value="some long message that was copied later on"), \
                mock.patch.object(secrets_store, "clear_clipboard") as clear:
            code, out = self.cli("set", "maker-cloudflare", "CLOUDFLARE_API_TOKEN")
        self.assertEqual((code, secrets_store.maker_env()), (1, {}))
        clear.assert_not_called()
        self.assertNotIn("copied later", out)

    @unittest.skipUnless(os.name == "nt", "Windows permissions")
    def test_only_this_user_and_system_can_read_it(self) -> None:
        secrets_store.set_value("app", "NAME", "value")
        for path in (secrets_store.store_dir(), secrets_store.store_dir() / "app.env"):
            acl = subprocess.run(["icacls", str(path)], capture_output=True, text=True).stdout
            self.assertEqual(acl.count(":("), 2, acl)

    def test_put_sends_the_value_on_stdin_only(self) -> None:
        secrets_store.set_value("inbox", "ALERT_FROM_EMAIL", "from@example.test")
        with mock.patch.object(secrets_store.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual(self.cli("put", "inbox", "ALERT_FROM_EMAIL")[0], 0)
            self.assertEqual(run.call_args.kwargs["input"], "from@example.test")
            self.assertNotIn("from@example.test", " ".join(run.call_args.args[0]))
            run.return_value = mock.Mock(returncode=1, stderr="bad from@example.test", stdout="")
            code, out = self.cli("put", "inbox", "ALERT_FROM_EMAIL")
        self.assertEqual(code, 1)
        self.assertNotIn("from@example.test", out)
        self.assertIn("OTHER", self.cli("put", "inbox", "OTHER")[1])

    def test_only_makers_get_the_cloudflare_login(self) -> None:
        secrets_store.set_value("maker-cloudflare", "CLOUDFLARE_API_TOKEN", self.TOKEN)
        with mock.patch.object(adapters, "find_agy_exe", return_value=Path("agy")), \
                mock.patch.object(adapters, "find_claude_exe", return_value=Path("claude")):
            for agent in ("claude", AGY1):
                self.assertEqual(adapters.build_cli_command(agent, "maker")[1]["CLOUDFLARE_API_TOKEN"], self.TOKEN)
                self.assertNotIn("CLOUDFLARE_API_TOKEN", adapters.build_cli_command(agent, "checker")[1] or {})
        prompt = adapters.build_maker_prompt("o/r", "master", 1, "T", "B", 1)
        self.assertNotIn(self.TOKEN, prompt)
        self.assertIn("merged, plus commands for Nick to run", prompt)


if __name__ == "__main__":
    unittest.main()
