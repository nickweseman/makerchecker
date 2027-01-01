"""Unit and integration tests for Grok Build as a fifth Maker-Checker agent."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from dashboard.server import DashboardApp
from runner import accounts, adapters, config, quota, urgency
from tests.test_slots import A, AGY1, AGY2, AGY3, AGY4, EngineCase


class TestGrokConfigAndMigration(unittest.TestCase):
    def test_valid_agents_and_family_and_expiry(self) -> None:
        self.assertIn("grok", config.VALID_AGENTS)
        self.assertEqual(config.ACCOUNT_EXPIRES_ON["grok"], "2027-01-13")
        self.assertEqual(config.agent_family("claude"), "claude")
        self.assertEqual(config.agent_family("grok"), "grok")
        self.assertEqual(config.agent_family(AGY1), "agy")
        self.assertEqual(config.agent_family(AGY2), "agy")

    def test_grok_model_validation_blocks_third_party_models(self) -> None:
        for allowed in config.INCLUDED_GROK_MODELS:
            cfg = config.RunnerConfig(grok_model=allowed)
            self.assertEqual(cfg.validate(), [], f"Expected {allowed} to be valid")
        for forbidden in ("claude-opus-4-6", "gpt-5.4", "gemini-3.1-pro", "default", ""):
            cfg = config.RunnerConfig(grok_model=forbidden)
            errs = cfg.validate()
            self.assertTrue(any("grok_model" in e for e in errs), f"Expected {forbidden!r} to be rejected")

    def test_pool_migration_appends_grok_once_and_respects_removal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            legacy_cfg = {
                "maker": AGY1,
                "checker": "claude",
                "mode": "persistent",
                "watched_repos": [],
                "agent_pool": ["claude", AGY1, AGY2, AGY3],
            }
            cfg_path = config.get_config_path(home)
            config.atomic_write_json(cfg_path, legacy_cfg)

            loaded = config.load_config(home)
            self.assertEqual(loaded.maker, AGY1)
            self.assertEqual(loaded.checker, "claude")
            self.assertEqual(loaded.agent_pool, ["claude", AGY1, AGY2, AGY3, "grok", AGY4])
            self.assertIn("grok", loaded.pool_migrated_agents)

            # Persisted on disk with migration marker
            raw = config.read_json(cfg_path)
            self.assertIn("grok", raw["agent_pool"])
            self.assertIn("grok", raw["pool_migrated_agents"])

            # If Nick later removes grok from agent_pool, load_config must NOT re-add it
            raw["agent_pool"] = [a for a in raw["agent_pool"] if a != "grok"]
            config.atomic_write_json(cfg_path, raw)
            reloaded = config.load_config(home)
            self.assertNotIn("grok", reloaded.agent_pool)
            self.assertIn("grok", reloaded.pool_migrated_agents)


class TestGrokAdapter(unittest.TestCase):
    def test_build_cli_command_maker_vs_checker_and_env(self) -> None:
        with (
            mock.patch.dict(os.environ, {"XAI_API_KEY": "xai-secret-should-be-stripped"}, clear=False),
            mock.patch.object(adapters, "find_grok_exe", return_value=Path(r"C:\fake\grok.exe")),
            mock.patch.object(
                adapters.secrets_store,
                "maker_env",
                return_value={"CLOUDFLARE_API_TOKEN": "cf-tok", "CLOUDFLARE_ACCOUNT_ID": "cf-acc"},
            ),
        ):
            maker_cmd, maker_env = adapters.build_cli_command(
                "grok", "maker", grok_model="grok-4.7", prompt_file=Path("p.txt")
            )
            checker_cmd, checker_env = adapters.build_cli_command(
                "grok", "checker", grok_model="grok-4.6", prompt_file=Path("p.txt")
            )

        self.assertEqual(maker_cmd[:6], [r"C:\fake\grok.exe", "--output-format", "json", "-m", "grok-4.7", "--always-approve"])
        self.assertIn("--prompt-file", maker_cmd)
        self.assertNotIn("--disallowed-tools", maker_cmd)
        self.assertNotIn("XAI_API_KEY", maker_env or {})
        self.assertEqual((maker_env or {}).get("CLOUDFLARE_API_TOKEN"), "cf-tok")

        self.assertIn("-m", checker_cmd)
        self.assertEqual(checker_cmd[checker_cmd.index("-m") + 1], "grok-4.6")
        self.assertIn("--always-approve", checker_cmd)
        self.assertIn("--disallowed-tools", checker_cmd)
        self.assertEqual(
            checker_cmd[checker_cmd.index("--disallowed-tools") + 1],
            adapters.GROK_CHECKER_DISALLOWED_TOOLS,
        )
        self.assertNotIn("XAI_API_KEY", checker_env or {})
        self.assertNotIn("CLOUDFLARE_API_TOKEN", checker_env or {})

    def test_build_cli_command_rejects_third_party_model(self) -> None:
        with mock.patch.object(adapters, "find_grok_exe", return_value=Path(r"C:\fake\grok.exe")):
            with self.assertRaises(ValueError):
                adapters.build_cli_command("grok", "maker", grok_model="claude-opus-4-6")

    def test_extract_cli_response_grok_shapes(self) -> None:
        ok_json = json.dumps(
            {
                "text": "Smoke test OK\nMAKER_STATUS: READY",
                "stopReason": "end_turn",
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "Smoke test OK\nMAKER_STATUS: READY",
            }
        )
        ok, text, err = adapters.extract_cli_response("grok", ok_json)
        self.assertTrue(ok)
        self.assertEqual(err, "")
        self.assertEqual(adapters.parse_maker_status(text), "READY")

        err_json = json.dumps({"text": "Rate limit exceeded", "is_error": True, "subtype": "error"})
        ok, text, err = adapters.extract_cli_response("grok", err_json)
        self.assertFalse(ok)
        self.assertIn("Rate limit exceeded", err)

        ok, text, err = adapters.extract_cli_response("grok", "not json at all")
        self.assertFalse(ok)
        self.assertIn("Non-JSON", err)

        ok, text, err = adapters.extract_cli_response("grok", "[]")
        self.assertFalse(ok)
        self.assertIn("not an object", err)

    def test_run_agent_cli_uses_temp_prompt_file_and_cleans_up(self) -> None:
        seen: dict[str, object] = {}

        class FakeProc:
            pid = 43210
            returncode = 0

            def communicate(self, input=None, timeout=None):
                seen["stdin_input"] = input
                pf = Path(str(seen["prompt_file"]))
                seen["file_contents"] = pf.read_text(encoding="utf-8")
                return json.dumps({"text": "Done\nMAKER_STATUS: READY", "is_error": False, "subtype": "success"}), ""

        def fake_popen(cmd, **kwargs):
            idx = cmd.index("--prompt-file")
            seen["prompt_file"] = cmd[idx + 1]
            seen["cmd"] = cmd
            seen["stdin"] = kwargs.get("stdin")
            return FakeProc()

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(adapters, "find_grok_exe", return_value=Path(r"C:\fake\grok.exe")),
            mock.patch.object(adapters.subprocess, "Popen", side_effect=fake_popen),
        ):
            res = adapters.run_agent_cli("grok", "maker", "hello prompt", Path(td), 30, grok_model="grok-4.7")

        self.assertTrue(res.ok)
        self.assertEqual(adapters.parse_maker_status(res.response_text), "READY")
        self.assertIsNone(seen["stdin_input"])
        self.assertEqual(seen["file_contents"], "hello prompt")
        self.assertFalse(Path(str(seen["prompt_file"])).exists(), "Temp prompt file must be deleted after run")


class TestGrokQuotaAndUrgency(unittest.TestCase):
    def test_parse_grok_usage_json_ok_and_low_and_errors(self) -> None:
        ok_raw = json.dumps(
            {
                "status": "ok",
                "plan": "Premium",
                "period": "weekly",
                "usedPercent": 12.5,
                "resetsAt": "2027-01-06T21:41:50Z",
                "payAsYouGo": {"mode": "unlimited", "usedCents": 0},
                "partialFailure": None,
            }
        )
        res = quota.parse_grok_usage_json(ok_raw)
        self.assertTrue(res.ok)
        self.assertEqual(res.agent, "grok")
        self.assertEqual(len(res.windows), 1)
        self.assertEqual(res.windows[0].name, "weekly")
        self.assertEqual(res.windows[0].remaining_pct, 87.5)
        self.assertEqual(res.windows[0].threshold_pct, quota.GROK_MIN_WEEKLY_PCT)
        self.assertEqual(res.windows[0].reset_time, "2027-01-06T21:41:50Z")
        self.assertEqual(res.reset_time, "")

        low_raw = json.dumps({"status": "ok", "usedPercent": 90.0, "resetsAt": "2027-01-06T21:41:50Z"})
        low = quota.parse_grok_usage_json(low_raw)
        self.assertFalse(low.ok)
        self.assertEqual(low.windows[0].remaining_pct, 10.0)
        self.assertEqual(low.reset_time, "2027-01-06T21:41:50Z")

        err = quota.parse_grok_usage_json(json.dumps({"status": "error", "message": "not supported"}))
        self.assertFalse(err.ok)
        self.assertIn("not supported", err.error)

        bad = quota.parse_grok_usage_json(json.dumps({"status": "ok"}))
        self.assertFalse(bad.ok)
        self.assertIn("usedPercent", bad.error)

    def test_grok_urgency_uses_trial_expiry_deadline(self) -> None:
        now = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
        snap = quota.merge_snapshot(
            None,
            quota.QuotaCheckResult(
                "grok",
                True,
                checked_at="2027-01-10T11:55:00Z",
                windows=[quota.QuotaWindow("weekly", 90.0, "2027-01-17T12:00:00Z", quota.GROK_MIN_WEEKLY_PCT)],
            ).to_dict(),
        )
        u = urgency.compute_urgency("grok", snap, warn_pct_per_hour=2.0, now=now)
        self.assertIsNotNone(u)
        self.assertEqual(u["deadline_kind"], "expiry")
        self.assertGreater(u["pct_per_hour"], 1.0)


class TestGrokFamilyRankingAndDashboard(EngineCase):
    def test_grok_maker_prefers_non_grok_checker_and_vice_versa(self) -> None:
        # Explicit assignment beats urgency; test fallback checker family preference by setting
        # explicit maker=grok and marking explicit checker=claude low so checker falls back to pool.
        self.write_config(maker="grok", checker="claude")
        now_iso = config.utc_now_iso()
        self.eng.state["last_seen_quotas"] = {
            "grok": quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    "grok", True, now_iso, [quota.QuotaWindow("weekly", 100.0, "2027-01-01T00:00:00Z", 15.0)]
                ).to_dict(),
            ),
            AGY1: quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    AGY1, True, now_iso, [quota.QuotaWindow("weekly", 90.0, "2027-01-02T00:00:00Z", 15.0)]
                ).to_dict(),
            ),
            AGY2: quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    AGY2, True, now_iso, [quota.QuotaWindow("weekly", 40.0, "2027-01-05T00:00:00Z", 15.0)]
                ).to_dict(),
            ),
            AGY3: quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    AGY3, True, now_iso, [quota.QuotaWindow("weekly", 30.0, "2027-01-05T00:00:00Z", 15.0)]
                ).to_dict(),
            ),
            "claude": quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    "claude", False, now_iso, [quota.QuotaWindow("weekly", 5.0, "2027-01-06T00:00:00Z", 10.0)]
                ).to_dict(),
            ),
        }
        self.gh.add(A, 1, "issue", "needs-maker")
        self.held(A)
        st = self.tick()
        locked = st["item_history"][f"{A}#1"]["locked_assignment"]
        self.assertEqual(locked["maker"], "grok")
        self.assertNotEqual(config.agent_family(locked["checker"]), "grok")
        self.assertEqual(locked["checker"], AGY1)

    def test_agy_maker_prefers_grok_over_another_agy_checker(self) -> None:
        # Explicit maker=AGY1, explicit checker=claude is low -> fallback checker prefers grok
        # (other family) over AGY2 even though AGY2 is more urgent.
        self.write_config(maker=AGY1, checker="claude")
        now_iso = config.utc_now_iso()
        self.eng.state["last_seen_quotas"] = {
            AGY1: quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    AGY1, True, now_iso, [quota.QuotaWindow("weekly", 100.0, "2027-01-01T00:00:00Z", 15.0)]
                ).to_dict(),
            ),
            AGY2: quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    AGY2, True, now_iso, [quota.QuotaWindow("weekly", 95.0, "2027-01-01T06:00:00Z", 15.0)]
                ).to_dict(),
            ),
            AGY3: quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    AGY3, True, now_iso, [quota.QuotaWindow("weekly", 90.0, "2027-01-01T12:00:00Z", 15.0)]
                ).to_dict(),
            ),
            "grok": quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    "grok", True, now_iso, [quota.QuotaWindow("weekly", 80.0, "2027-01-03T00:00:00Z", 15.0)]
                ).to_dict(),
            ),
            "claude": quota.merge_snapshot(
                None,
                quota.QuotaCheckResult(
                    "claude", False, now_iso, [quota.QuotaWindow("weekly", 5.0, "2027-01-06T00:00:00Z", 10.0)]
                ).to_dict(),
            ),
        }
        self.gh.add(A, 1, "issue", "needs-maker")
        self.held(A)
        st = self.tick()
        locked = st["item_history"][f"{A}#1"]["locked_assignment"]
        self.assertEqual(locked["maker"], AGY1)
        self.assertEqual(locked["checker"], "grok")

    def test_dashboard_includes_grok_and_pool_toggle(self) -> None:
        app = DashboardApp(
            home=self.home,
            gh=self.gh,
            active_agy_getter=lambda: self.active,
            gui_detector=lambda: accounts.GuiStatus(False, 0, [], 0),
            claude_quota_fn=lambda: quota.QuotaCheckResult("claude", True, windows=[quota.QuotaWindow("weekly", 80.0, "", 10.0)]),
            agy_quota_fn=lambda a, s: quota.QuotaCheckResult(a, True, windows=[quota.QuotaWindow("weekly", 70.0, "", 15.0)]),
            grok_quota_fn=lambda: quota.QuotaCheckResult("grok", True, windows=[quota.QuotaWindow("weekly", 95.0, "2027-01-06T21:41:50Z", 15.0)]),
        )
        payload = app.refresh_active_quotas()
        self.assertEqual(len(payload["valid_agents"]), 6)
        self.assertIn("grok", payload["valid_agents"])
        self.assertIn("grok", payload["accounts"])
        self.assertEqual(payload["quotas"]["grok"]["windows"][0]["remaining_pct"], 95.0)
        self.assertFalse(payload["same_model_warning"])

        # Selecting grok + claude has no same-model warning
        payload = app.update_assignment({"maker": "grok", "checker": "claude"})
        self.assertFalse(payload["same_model_warning"])

        # Pool toggle removes grok and persists
        payload = app.update_assignment({"agent_pool": ["claude", AGY1, AGY2, AGY3]})
        self.assertNotIn("grok", payload["config"]["agent_pool"])
        self.assertNotIn("grok", config.load_config(self.home).agent_pool)


class TestGrokUsageRetry(unittest.TestCase):
    GOOD = json.dumps({"status": "ok", "usedPercent": 7, "resetsAt": "2027-01-06T21:41:50Z"})

    def run_check(self, outcomes: list) -> tuple[quota.QuotaCheckResult, list, list[str]]:
        calls: list = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            Path(cmd[cmd.index("--debug-file") + 1]).write_text(f"debug of run {len(calls)}", encoding="utf-8")
            outcome = outcomes[len(calls) - 1]
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, *outcome)

        with (
            tempfile.TemporaryDirectory() as home,
            mock.patch.dict(os.environ, {"MAKERCHECKER_HOME": home}),
            mock.patch.object(quota, "find_grok_exe", return_value=Path("grok.exe")),
            mock.patch.object(quota.subprocess, "run", side_effect=fake_run),
        ):
            res = quota.check_grok_quota()
            logs = config.get_log_path().parent
            kept = [p.read_text(encoding="utf-8") for p in sorted(logs.glob("grok-usage-failed-*.log"))]
        return res, calls, kept

    def test_good_check_runs_once_and_keeps_no_log(self) -> None:
        res, calls, kept = self.run_check([(0, self.GOOD, "")])
        self.assertTrue(res.ok)
        self.assertEqual((len(calls), kept), (1, []))
        self.assertEqual(calls[0][1]["timeout"], 60)

    def test_timeout_is_tried_again_and_its_debug_log_kept(self) -> None:
        res, calls, kept = self.run_check(["timeout", (0, self.GOOD, "")])
        self.assertTrue(res.ok)
        self.assertEqual(res.error, "")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(kept), 1)
        self.assertIn("debug of run 1", kept[0])

    def test_two_timeouts_report_an_error_naming_the_log(self) -> None:
        res, calls, kept = self.run_check(["timeout", "timeout"])
        self.assertFalse(res.ok)
        self.assertIn("no answer within 60 seconds (attempt 2 of 2)", res.error)
        self.assertIn("grok-usage-failed-", res.error)
        self.assertEqual((len(calls), len(kept)), (2, 2))

    def test_other_failures_are_not_tried_again(self) -> None:
        res, calls, kept = self.run_check([(1, "", "not signed in")])
        self.assertIn("not signed in", res.error)
        self.assertEqual((len(calls), len(kept)), (1, 1))

    def test_only_the_newest_debug_logs_are_kept(self) -> None:
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"MAKERCHECKER_HOME": home}):
            logs = config.get_log_path().parent
            logs.mkdir(parents=True, exist_ok=True)
            for day in range(10, 25):
                (logs / f"grok-usage-failed-202612{day}T000000000000Z.log").write_text("old", encoding="utf-8")
            quota._keep_grok_debug(Path(home) / "missing.log", "new")
            names = sorted(p.name for p in logs.glob("grok-usage-failed-*.log"))
        self.assertEqual(len(names), quota.GROK_DEBUG_LOGS_KEPT)
        self.assertNotIn("grok-usage-failed-20261210T000000000000Z.log", names)


if __name__ == "__main__":
    unittest.main()
