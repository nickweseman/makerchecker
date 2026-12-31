"""Regression tests for bug fixes across runner, CI gate, self-update, dashboard, MCP, and OAuth."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from dashboard.mcp import MCPDispatcher
from dashboard.oauth import OAuthProvider, SCOPE_READ
from dashboard.server import DashboardApp, create_server
from runner import accounts, adapters, ci, config, git_ops, notify, quota, secrets_store, selfupdate, state, urgency
from runner.github_ops import GitHubClient
from tests.test_ops import check
from tests.test_slots import A, AGY1, AGY2, AGY3, NOT_ACQUIRED, SHA, SUPERSEDED, EngineCase, job_json, run_json


class TestRunnerLoopBugfixes(EngineCase):
    def test_release_login_clears_restore_to_after_restore(self) -> None:
        self.write_config(maker=AGY2, checker="claude")
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.tick()
        self.assertEqual(self.active, AGY1.split(":")[1])
        self.assertIsNone(self.eng.state["quota_refresh"].get("restore_to"))
        self.assertIsNone(self.eng.state["quota_refresh"].get("restore_from"))
        # If the user later switches manually to AGY2, the next poll must not switch them back
        self.active = AGY2.split(":")[1]
        self.tick()
        self.assertEqual(self.active, AGY2.split(":")[1])

    def test_gui_open_on_non_first_candidate_parks_as_gui_not_quota(self) -> None:
        self.write_config(agent_pool=["claude", AGY1, AGY2, AGY3])  # grok would simply take over
        self.low["claude"] = quota.QuotaCheckResult("claude", False, reset_time="2099-01-01T00:00:00Z")
        for agy in (AGY1, AGY2, AGY3):
            self.low[agy] = quota.QuotaCheckResult(
                agy, False, deferred_gui=True, error="Deferred: Antigravity GUI is running"
            )
        self.gh.add(A, 1, "issue", "needs-maker")
        st = self.tick()
        self.assertEqual(self.sessions, [])
        self.assertEqual(st["parked"][f"{A}#1"]["kind"], "gui")
        self.assertEqual(st["runner"]["status"], "paused_gui")
        self.assertEqual(self.gh.comments, [])  # must not post a false quota pause comment

    def test_maker_missing_status_is_retried_and_never_advances(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.reply["maker"] = "I finished looking at it, see notes above."
        self.tick()
        self.assertEqual(self.gh.labels(A, 1), {"needs-maker"})
        self.tick()
        self.no_retry_wait()
        self.tick()
        self.assertEqual(len(self.sessions), 3)
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})
        self.assertEqual(self.gh.labels(A, 2), set())
        self.assertTrue(any("valid final MAKER_STATUS" in c[2] for c in self.gh.comments))

    def test_checker_fallback_ignores_prior_round_comment_and_runner_warning(self) -> None:
        # Case 1: old comment has VERDICT: DEFECTS; checker gives unparseable output and no new comment -> retry
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 2, "pr", "needs-checker", branch="mc/issue-1", body="Closes #1")
        self.gh.comment(A, "pr", 2, "Old review\nVERDICT: DEFECTS")
        self.reply["checker"] = "Looks fine I guess"
        self.tick()
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})  # retried, did NOT reuse old DEFECTS

        # Case 2: checker modifies files (runner posts warning) AND posts its own APPROVED comment
        self.enforce_checker_readonly.side_effect = [[" M dirty.txt"]]

        def checker_posts_comment(agent, role, prompt, cwd, timeout, on_pid):
            on_pid(os.getpid())
            self.gh.comment(A, "pr", 2, "Independent check passed.\nVERDICT: APPROVED")
            return adapters.AgentRunResult(True, agent, role, "Posted my review on the PR.", 0)

        self.eng.agent_runner = checker_posts_comment
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertTrue(any("Checker modified files" in c[2] for c in self.gh.comments))

    def test_unmerged_approved_pr_does_not_block_second_approved_pr_in_same_repo(self) -> None:
        self.gh.add(A, 2, "pr", "approved", branch="mc/issue-1", body="Closes #1")
        self.gh.add(A, 3, "pr", "approved", branch="mc/issue-4", body="Closes #4")
        self.gh.items[(A, 2)]["mergeable"] = "UNKNOWN"
        self.gh.items[(A, 3)]["mergeable"] = "MERGEABLE"
        st = self.tick()
        self.assertEqual(self.gh.merged, [(A, 3)])
        self.assertEqual(len(st["queue"]), 1)
        self.assertEqual(st["queue"][0]["number"], 2)

        # Two MERGEABLE PRs still merge at most one per repo per poll
        self.gh.add(A, 5, "pr", "approved", branch="mc/issue-6", body="Closes #6")
        self.gh.items[(A, 2)]["mergeable"] = "MERGEABLE"
        self.gh.items[(A, 5)]["mergeable"] = "MERGEABLE"
        self.tick()
        self.assertEqual(len(self.gh.merged), 2)

    def test_multiple_superseded_workflows_both_replaced(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.reply["maker"] = "CI_RUNS: 1000010, 1000020\nMAKER_STATUS: CI_PENDING"
        self.tick()

        self.gh.runs[1000010] = run_json(1000010, conclusion="cancelled", workflow_id=7)
        self.gh.runs[1000020] = run_json(1000020, conclusion="cancelled", workflow_id=8)
        self.gh.jobs[1000010] = [job_json(31, "wf7", "cancelled")]
        self.gh.jobs[1000020] = [job_json(32, "wf8", "cancelled")]
        self.gh.annotations[31] = [SUPERSEDED]
        self.gh.annotations[32] = [SUPERSEDED]
        # Note 1000015 < 1000020: previously `> max(old)` skipped 1000015 and `[:1]` dropped the second workflow
        self.gh.runs[1000015] = run_json(1000015, "in_progress", None, workflow_id=7)
        self.gh.runs[1000025] = run_json(1000025, "in_progress", None, workflow_id=8)

        st = self.tick()
        self.assertEqual(sorted(st["ci_pending"][f"{A}#1"]["run_ids"]), [1000015, 1000025])
        self.assertEqual(self.gh.labels(A, 1), set())
        self.assertNotIn("needs-nick", self.gh.labels(A, 2))

    def test_capacity_rerun_network_error_does_not_burn_attempt(self) -> None:
        self.start_ci_wait()
        self.gh.runs[1000001] = run_json(1000001, conclusion="cancelled", attempt=1)
        self.gh.jobs[1000001] = [job_json(11, "sim", "cancelled")]
        self.gh.annotations[11] = [NOT_ACQUIRED]
        with mock.patch.object(self.gh, "rerun_failed_jobs", side_effect=RuntimeError("HTTP 502")):
            st = self.tick()
        tries = st["ci_pending"][f"{A}#1"]["reruns"].get("1000001", {})
        self.assertEqual(tries.get("count", 0), 0)
        self.assertEqual(tries.get("evidence", []), [])

    def test_preexisting_parked_item_cleared_when_closed(self) -> None:
        self.write_config(
            watched_repos=[config.WatchedRepo(repo=A, added_at="2026-12-30T12:00:00Z")]
        )
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.items[(A, 1)]["at"] = "2026-12-20T00:00:00Z"
        st = self.tick()
        self.assertIn(f"{A}#1", st["parked"])
        self.gh.items[(A, 1)]["state"] = "CLOSED"
        st2 = self.tick()
        self.assertNotIn(f"{A}#1", st2["parked"])

    def test_fast_lane_ci_green_populates_watch_pr_number(self) -> None:
        self.write_config(watched_repos=[config.WatchedRepo(repo=A, test_command="run-tests")])
        self.gh.add(A, 1, "issue", "needs-maker", "fast-lane")
        self.reply["maker"] = "CI_RUNS: 1000001\nMAKER_STATUS: CI_PENDING"
        self.tick()
        self.assertIsNone(self.eng.state["ci_pending"][f"{A}#1"]["pr_number"])
        # PR is opened and CI goes green
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.gh.runs[1000001] = run_json(1000001)
        seen_slot_pr: list[int | None] = []
        orig_advance = self.eng._advance_after_maker

        def capture(*args, **kwargs):
            seen_slot_pr.append(self.eng.state["ci_pending"][f"{A}#1"]["pr_number"])
            return orig_advance(*args, **kwargs)

        with mock.patch.object(self.eng, "_advance_after_maker", side_effect=capture), \
                mock.patch.object(git_ops, "run_test_command", return_value=(True, "ok")):
            self.tick()
        self.assertEqual(seen_slot_pr, [2])

    def test_ci_gate_replacement_run_without_check_runs_stays_pending(self) -> None:
        self.gh.runs = {
            12: run_json(12, conclusion="cancelled"),
            13: run_json(13, status="in_progress", conclusion=None),
        }
        self.gh.checks = [check("simulator", "cancelled", 12)]
        res = ci.evaluate_checks(self.gh, A, SHA)
        self.assertEqual(res.outcome, "pending")


class TestSelfUpdateRollback(unittest.TestCase):
    def test_broken_commit_rolls_back_working_tree(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            base = Path(tmp)
            live, dev = base / "live", base / "dev"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(base / "origin.git")], check=True)
            subprocess.run(["git", "clone", "-q", str(base / "origin.git"), str(dev)], check=True, capture_output=True)
            for pkg in ("runner", "dashboard"):
                (dev / pkg).mkdir()
                (dev / pkg / "__init__.py").touch()
                (dev / pkg / "__main__.py").touch()

            def git(cwd: Path, *args: str) -> str:
                return subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                    cwd=cwd, check=True, capture_output=True, text=True,
                ).stdout.strip()

            git(dev, "add", "-A")
            git(dev, "commit", "-qm", "good")
            git(dev, "push", "-q", "origin", "HEAD:master")
            good_sha = git(dev, "rev-parse", "HEAD")
            subprocess.run(["git", "clone", "-q", str(base / "origin.git"), str(live)], check=True, capture_output=True)
            up = selfupdate.Updater(live, mock.Mock())

            (dev / "runner" / "__main__.py").write_text("raise RuntimeError('broken')\n")
            git(dev, "add", "-A")
            git(dev, "commit", "-qm", "broken")
            git(dev, "push", "-q", "origin", "HEAD:master")

            with self.assertRaisesRegex(selfupdate.UpdateSkipped, "broken"):
                up.prepare()
            # Live checkout must be rolled back to the last good commit, not left broken
            self.assertEqual(git(live, "rev-parse", "HEAD"), good_sha)
            self.assertEqual((live / "runner" / "__main__.py").read_text(), "")


class TestUtilityBugfixes(unittest.TestCase):
    def test_notify_crlf_charter_and_empty_secret_redact(self) -> None:
        comment = "Should we proceed?\r\n\r\nThis is outside the charter because it costs money.\r\n\r\nMore details."
        body = notify.build_body(A, 1, "https://example.test/1", [{"body": comment}])
        self.assertIn("Why the orchestrator could not handle it:\nThis is outside the charter because it costs money.\n\n", body)
        self.assertNotIn("Why the orchestrator could not handle it:\nShould we proceed?", body)
        self.assertEqual(notify._redact(notify.AlertConfig(token="", to_email=""), "HTTP 500"), "HTTP 500")

    def test_quota_both_windows_low_and_naive_ts_and_bad_hours(self) -> None:
        claude_both_low = json.dumps({
            "is_error": False,
            "usage": {"output_tokens": 0},
            "result": (
                "Current session: 90% used · resets Dec 30, 2pm (America/Chicago)\n"
                "Current week (all models): 95% used · resets Jan 3, 2027, 9am (America/Chicago)\n"
            ),
        })
        res = quota.parse_claude_usage_json(claude_both_low)
        self.assertFalse(res.ok)
        self.assertIn("Jan 3, 2027", res.reset_time)

        agy_both_low = json.dumps({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
                {"window": "5h", "remaining_fraction": 0.05, "reset_time": "2026-12-30T22:00:00Z"},
                {"window": "weekly", "remaining_fraction": 0.05, "reset_time": "2027-01-04T00:00:00Z"},
            ]}]}},
        })
        res_agy = quota.parse_agy_usage_json(agy_both_low, AGY1)
        self.assertFalse(res_agy.ok)
        self.assertEqual(res_agy.reset_time, "2027-01-04T00:00:00Z")

        self.assertFalse(quota.parse_agy_usage_json("null", AGY1).ok)
        self.assertFalse(quota.parse_claude_usage_json("[]").ok)

        # Naive checked_at should not raise TypeError
        now = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)
        snap = {"checked_at": "2026-12-30T15:50:00", "windows": [
            {"name": "weekly", "remaining_pct": 50.0, "reset_time": "2027-01-03T16:00:00Z", "ok": True}
        ]}
        self.assertEqual(quota.snapshot_age_seconds(snap, now), 600)
        self.assertIsNotNone(urgency.compute_urgency(AGY3, snap, 2.0, now))

        # Invalid 12-hour clock values must be rejected
        self.assertIsNone(urgency.parse_reset_time("0pm", now))
        self.assertIsNone(urgency.parse_reset_time("13am", now))

    def test_github_create_issue_uses_stdin(self) -> None:
        gh = GitHubClient()
        with mock.patch.object(gh, "_run", return_value="https://github.com/o/r/issues/9\n") as run:
            out = gh.create_issue("o/r", "Title", "Body with & special chars", ["needs-maker"])
        self.assertEqual(out["number"], 9)
        self.assertIn("--body-file", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["input_text"], "Body with & special chars")

    def test_worktree_recovers_from_non_git_leftover_dirs(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            home = Path(tmp)
            origin = home / "origin.git"

            def git(cwd: Path, *args: str) -> str:
                return subprocess.run(
                    ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                    cwd=cwd, check=True, capture_output=True, text=True,
                ).stdout.strip()

            git(home, "init", "--bare", "-b", "master", str(origin))
            base = git_ops.repo_clone_dir("o/r", home=home)
            base.parent.mkdir(parents=True)
            git(home, "clone", str(origin), str(base))
            git(base, "checkout", "-B", "master")
            (base / "f.txt").write_text("one\n")
            git(base, "add", ".")
            git(base, "commit", "-m", "one")
            git(base, "push", "origin", "master")

            maker_dir = git_ops.item_worktree_dir("o/r", 1, "maker", home=home)
            maker_dir.mkdir(parents=True)
            (maker_dir / "note.txt").write_text("keep")
            path, preserved = git_ops.prepare_maker_worktree("o/r", "master", "mc/issue-1", 1, False, home=home)
            self.assertEqual(path, maker_dir)
            self.assertIsNotNone(preserved)
            self.assertEqual((preserved / "note.txt").read_text(), "keep")

            checker_dir = git_ops.item_worktree_dir("o/r", 1, "checker", home=home)
            checker_dir.mkdir(parents=True)
            (checker_dir / "junk.txt").write_text("trash")
            git(path, "push", "origin", "mc/issue-1")
            cpath = git_ops.prepare_checker_checkout("o/r", "mc/issue-1", 1, home=home)
            self.assertEqual(cpath, checker_dir)
            self.assertFalse((cpath / "junk.txt").exists())

    def test_secrets_store_redacts_maker_token_and_cleans_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            maker_tok = "m" * 40
            secrets_store.set_value("maker-cloudflare", "CLOUDFLARE_API_TOKEN", maker_tok, home=home)
            secrets_store.set_value("app", "MY_KEY", "supersecret", home=home)
            with mock.patch.object(
                secrets_store.subprocess, "run",
                return_value=mock.Mock(returncode=1, stderr=f"err {maker_tok} supersecret", stdout=""),
            ) as run:
                with self.assertRaises(secrets_store.SecretsError) as ctx:
                    secrets_store.put_in_cloudflare("app", ["MY_KEY"], home=home)
            self.assertNotIn(maker_tok, str(ctx.exception))
            self.assertNotIn("supersecret", str(ctx.exception))
            self.assertEqual(run.call_args.kwargs["timeout"], 120)

            with mock.patch.object(secrets_store.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    secrets_store.set_value("app", "OTHER", "val", home=home)
            self.assertEqual(list(secrets_store.store_dir(home).glob("*.tmp")), [])


class TestDashboardMCPOAuthBugfixes(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["MAKERCHECKER_DASHBOARD_QUIET"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def test_list_repos_does_not_block_get_dashboard_payload(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def slow_repos() -> list[dict]:
            started.set()
            release.wait(5)
            return [{"full_name": "o/r", "private": False, "archived": False, "default_branch": "master", "updated_at": "", "description": ""}]

        app = DashboardApp(
            home=self.home,
            repo_lister=slow_repos,
            active_agy_getter=lambda: None,
            gui_detector=lambda: accounts.GuiStatus(False, 0, [], 0),
        )
        t = threading.Thread(target=app.list_repos, kwargs={"force_refresh": True}, daemon=True)
        t.start()
        self.assertTrue(started.wait(2))
        t0 = time.monotonic()
        payload = app.get_dashboard_payload()
        elapsed = time.monotonic() - t0
        release.set()
        t.join(2)
        self.assertIn("now", payload)
        self.assertLess(elapsed, 1.0)

    def test_mcp_get_status_log_lines_over_50_and_null_args(self) -> None:
        st = state.default_state()
        st["log_tail"] = [{"ts": "2026-12-30T00:00:00Z", "event": "e", "message": f"m{i}"} for i in range(120)]
        state.save_state(st, self.home)
        app = DashboardApp(
            home=self.home,
            active_agy_getter=lambda: None,
            gui_detector=lambda: accounts.GuiStatus(False, 0, [], 0),
        )
        disp = MCPDispatcher(app)
        _, resp = disp.handle_payload(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_status", "arguments": {"log_lines": 80}}}
        )
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(len(data["log_tail"]), 80)

        _, resp_null = disp.handle_payload(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_status", "arguments": {"log_lines": None}}}
        )
        self.assertFalse(resp_null["result"]["isError"])
        self.assertEqual(len(json.loads(resp_null["result"]["content"][0]["text"])["log_tail"]), 25)

    def test_oauth_non_ascii_verifier_and_json_null_client_secret(self) -> None:
        app = DashboardApp(
            home=self.home,
            active_agy_getter=lambda: None,
            gui_detector=lambda: accounts.GuiStatus(False, 0, [], 0),
        )
        oauth = OAuthProvider(home=self.home, use_credential_manager=False)
        server = create_server(host="127.0.0.1", port=0, app=app, oauth_provider=oauth)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))

        status, reg = oauth.register_client({
            "client_name": "ConfClient",
            "redirect_uris": ["https://client.example.com/cb"],
            "token_endpoint_auth_method": "client_secret_basic",
        })
        self.assertEqual(status, 201)
        cid, csec = reg["client_id"], reg["client_secret"]

        verifier = "valid-ascii-verifier-123456789012345678901234567890"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        # Create an auth code directly
        oauth._auth_codes["code_nonascii"] = {
            "client_id": cid, "redirect_uri": "https://client.example.com/cb",
            "code_challenge": challenge, "scopes": [SCOPE_READ], "exp": time.time() + 300,
        }
        basic = base64.b64encode(f"{urllib.parse.quote_plus(cid)}:{urllib.parse.quote_plus(csec)}".encode()).decode()

        # Non-ASCII code_verifier must return 400 invalid_grant, never 500
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/oauth/token",
            data=json.dumps({
                "grant_type": "authorization_code",
                "code": "code_nonascii",
                "redirect_uri": "https://client.example.com/cb",
                "code_verifier": "café-non-ascii",
                "client_secret": None,
            }).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Basic {basic}"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)
        body = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertEqual(body["error"], "invalid_grant")

        # Valid JSON body with client_secret: null must still accept Basic auth
        oauth._auth_codes["code_ok"] = {
            "client_id": cid, "redirect_uri": "https://client.example.com/cb",
            "code_challenge": challenge, "scopes": [SCOPE_READ], "exp": time.time() + 300,
        }
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/oauth/token",
            data=json.dumps({
                "grant_type": "authorization_code",
                "code": "code_ok",
                "redirect_uri": "https://client.example.com/cb",
                "code_verifier": verifier,
                "client_secret": None,
            }).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Basic {basic}"},
        )
        with urllib.request.urlopen(req2, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            tok = json.loads(resp.read().decode("utf-8"))
            self.assertIn("access_token", tok)


if __name__ == "__main__":
    unittest.main()
