"""Acceptance tests for quota freshness: ages, refresh-all, refresh-before-claim, failure honesty."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from dashboard.server import DashboardApp
from runner import accounts, config, quota
from tests.test_slots import A, AGY1, AGY2, AGY3, AGY4, EngineCase


def ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def snapshot(agent: str, checked_at: str, ok: bool = True) -> dict:
    res = quota.QuotaCheckResult(agent, ok, checked_at, [quota.QuotaWindow("5h", 72.0, "2099-01-01T00:00:00Z", 20.0)])
    return quota.merge_snapshot(None, res.to_dict())


class QuotaCase(EngineCase):
    def snaps(self) -> dict:
        return self.eng.state["last_seen_quotas"]

    def app(self) -> DashboardApp:
        return DashboardApp(home=self.home, gh=self.gh, active_agy_getter=lambda: self.active,
                            gui_detector=lambda: accounts.GuiStatus(False, 0, [], 0))


class TestRefreshAll(QuotaCase):
    def test_a1_dashboard_reports_age_and_never_checked(self) -> None:
        self.eng.state["last_seen_quotas"] = {
            "claude": snapshot("claude", ago(hours=14)),
            AGY1: snapshot(AGY1, ago(minutes=3)),
            # shape written by the previous runner version: an error that had replaced the figures
            AGY2: quota.QuotaCheckResult(AGY2, False, error="inactive; switching disallowed").to_dict(),
        }
        self.eng._persist(self.eng.state)
        payload = self.app().get_dashboard_payload()
        status = payload["quota_status"]
        self.assertEqual(set(status), set(config.VALID_AGENTS))
        self.assertAlmostEqual(status["claude"]["age_seconds"], 14 * 3600, delta=5)
        self.assertTrue(status["claude"]["stale"])
        self.assertFalse(status[AGY1]["stale"])
        self.assertEqual(payload["quotas"][AGY1]["windows"][0]["remaining_pct"], 72.0)
        self.assertTrue(payload["quotas"][AGY1]["windows"][0]["reset_time"])
        self.assertTrue(status[AGY2]["never_checked"] and status[AGY2]["error"])
        self.assertTrue(status[AGY3]["never_checked"])
        self.assertIsNone(payload["quotas"][AGY3])

    def test_a2_button_refreshes_every_account_once(self) -> None:
        app = self.app()
        self.assertTrue(app.request_quota_refresh()["quota_refresh"]["waiting_for_runner"])
        self.eng.refresh_quotas_if_due(config.load_config(self.home), self.eng.state)
        self.assertEqual({a for a, _ in self.quota_calls}, set(config.VALID_AGENTS))
        payload = app.get_dashboard_payload()
        self.assertFalse(payload["quota_refresh"]["waiting_for_runner"])
        self.assertTrue(payload["quota_refresh"]["completed_at"])
        self.assertTrue(all(s["age_seconds"] < 5 for s in payload["quota_status"].values()))
        self.eng.refresh_quotas_if_due(config.load_config(self.home), self.eng.state)
        self.assertEqual(len(self.quota_calls), len(config.VALID_AGENTS))  # one request, one refresh

    def test_failed_refresh_keeps_last_good_value_and_shows_error(self) -> None:
        old = ago(hours=2)
        self.eng.state["last_seen_quotas"] = {AGY2: snapshot(AGY2, old)}
        self.low[AGY2] = self.low[AGY3] = quota.QuotaCheckResult("x", False, error="agy usage failed (1)")
        app = self.app()
        app.request_quota_refresh()
        self.eng.refresh_quotas_if_due(config.load_config(self.home), self.eng.state)
        payload = app.get_dashboard_payload()
        self.assertEqual(payload["quotas"][AGY2]["checked_at"], old)
        self.assertEqual(payload["quotas"][AGY2]["windows"][0]["remaining_pct"], 72.0)
        self.assertEqual(payload["quota_status"][AGY2]["error"], "agy usage failed (1)")
        self.assertTrue(payload["quota_status"][AGY3]["never_checked"])
        self.assertEqual(payload["quota_status"][AGY3]["error"], "agy usage failed (1)")

    def test_schedule_and_off_switch(self) -> None:
        n = len(config.VALID_AGENTS)
        self.write_config(quota_refresh_minutes=60)
        self.tick()
        self.assertEqual(len(self.quota_calls), n)
        self.tick()
        self.assertEqual(len(self.quota_calls), n)
        self.eng.state["quota_refresh"]["started_at"] = ago(minutes=61)
        self.tick()
        self.assertEqual(len(self.quota_calls), 2 * n)
        self.write_config(quota_refresh_minutes=0)
        self.eng.state["quota_refresh"]["started_at"] = ago(days=1)
        self.tick()
        self.assertEqual(len(self.quota_calls), 2 * n)

    def test_a3_refresh_never_switches_under_a_running_session(self) -> None:
        self.write_config(maker=AGY2, checker="claude", quota_refresh_minutes=60)
        self.held(A)
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        running_login = AGY2.split(":")[1]
        self.assertEqual(self.active, running_login)
        self.quota_calls.clear()
        self.app().request_quota_refresh()
        st = self.tick()
        self.assertEqual(self.active, running_login)
        self.assertEqual(sorted(self.quota_calls), sorted([("claude", True), (AGY2, False), ("grok", True)]))  # False = may not switch
        self.assertEqual(st["quota_refresh"]["pending"], [AGY1, AGY3, AGY4])
        self.assertIn("Not checked: agy login is in use", self.snaps()[AGY3]["last_error"])

        self.hold[A].set()
        for t in list(self.eng._threads.values()):
            t.join(5)
        self.assertEqual(self.active, AGY1.split(":")[1])  # login from before the session
        st = self.tick()  # the waiting accounts are caught up without another request
        self.assertEqual(st["quota_refresh"]["pending"], [])
        self.assertEqual(self.snaps()[AGY3]["last_error"], "")
        self.assertEqual(self.active, AGY1.split(":")[1])

    def test_a3_login_is_put_back_after_a_crash_mid_check(self) -> None:
        self.active = AGY3.split(":")[1]
        self.eng.state["quota_refresh"] = {"restore_to": AGY1.split(":")[1], "restore_from": self.active}
        self.tick()
        self.assertEqual(self.active, AGY1.split(":")[1])
        # but never over a login someone chose since
        self.active = AGY2.split(":")[1]
        self.eng.state["quota_refresh"] = {"restore_to": AGY1.split(":")[1], "restore_from": AGY3.split(":")[1]}
        self.tick()
        self.assertEqual(self.active, AGY2.split(":")[1])

    def test_a4_claim_refreshes_only_when_older_than_15_minutes(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.held(A)
        self.eng.state["last_seen_quotas"] = {
            "claude": snapshot("claude", ago(minutes=16)), AGY1: snapshot(AGY1, ago(minutes=14))}
        self.tick()
        self.assertEqual(self.quota_calls, [("claude", True)])
        self.assertLess(quota.snapshot_age_seconds(self.snaps()["claude"]), 5)

    def test_a4_stale_ok_figure_cannot_win_a_claim(self) -> None:
        self.write_config(agent_pool=["claude"])
        self.gh.add(A, 1, "issue", "needs-maker")
        self.eng.state["last_seen_quotas"] = {"claude": snapshot("claude", ago(hours=14))}
        self.low["claude"] = quota.QuotaCheckResult("claude", False, windows=[quota.QuotaWindow("session", 2.0, "", 15.0)])
        self.tick()
        self.assertEqual(self.sessions, [])


class TestAgyCheck(unittest.TestCase):
    def test_result_is_discarded_if_login_changed_during_check(self) -> None:
        with (
            mock.patch.object(quota, "find_agy_exe", return_value="agy"),
            mock.patch.object(quota, "get_active_agy_account", side_effect=["a@example.test", "b@example.test"]),
            mock.patch.object(quota.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="{}")),
        ):
            res = quota.check_agy_quota("agy:a@example.test", allow_switch=False)
        self.assertFalse(res.ok)
        self.assertIn("changed", res.error)


if __name__ == "__main__":
    unittest.main()
