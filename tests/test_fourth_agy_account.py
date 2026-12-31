"""The fourth Antigravity account: selectable everywhere, its expiry counts, and it joins an existing pool once."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from dashboard import mcp
from dashboard.server import ACCOUNT_METADATA
from runner import config, urgency
from tests.test_quota_refresh import QuotaCase
from tests.test_slots import A, AGY1, AGY2, AGY3, AGY4
from tests.test_urgency import iso, snap

HUNT = "agy:hunt4332yes@gmail.com"


class TestAccount(QuotaCase):
    def test_order_expiry_dates_and_metadata(self) -> None:
        self.assertEqual(AGY4, HUNT)
        self.assertEqual(config.VALID_AGENTS[-1], "grok")
        self.assertEqual(config.ACCOUNT_EXPIRES_ON, {
            "agy:trumpernickel2@yahoo.com": "2027-01-15", "agy:controlman756@gmail.com": "2027-03-14",
            HUNT: "2027-02-28", "grok": "2027-01-13"})
        self.assertEqual(set(ACCOUNT_METADATA), set(config.VALID_AGENTS))
        for agent, meta in ACCOUNT_METADATA.items():
            self.assertEqual(meta["expires_on"], config.ACCOUNT_EXPIRES_ON.get(agent), agent)
        self.assertEqual(ACCOUNT_METADATA[HUNT]["email"], "hunt4332yes@gmail.com")
        self.assertEqual(ACCOUNT_METADATA[HUNT]["clock_note"], "$9.99 x 2 promo expires Feb 28, 2027")

    def test_selectable_as_maker_and_checker(self) -> None:
        app = self.app()
        for maker, checker in ((HUNT, "claude"), ("claude", HUNT), (HUNT, AGY1)):
            payload = app.update_assignment({"maker": maker, "checker": checker})
            self.assertEqual((payload["config"]["maker"], payload["config"]["checker"]), (maker, checker))
            saved = config.load_config(self.home)
            self.assertEqual((saved.maker, saved.checker), (maker, checker))
        self.assertIn(HUNT, payload["valid_agents"])
        with self.assertRaises(ValueError):
            app.update_assignment({"maker": HUNT, "checker": HUNT})

    def test_mcp_tools_offer_it(self) -> None:
        tool = next(t for t in mcp._tool_definitions() if t["name"] == "update_assignment")
        for role in ("maker", "checker"):
            self.assertIn(HUNT, tool["inputSchema"]["properties"][role]["enum"])

    def test_a_maker_session_runs_on_its_login_and_the_old_one_comes_back(self) -> None:
        self.write_config(maker=HUNT, checker="claude")
        before = self.active
        self.held(A)
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        self.assertEqual(self.sessions, [(HUNT, "maker", A)])
        self.assertEqual(self.active, "hunt4332yes@gmail.com")
        self.hold[A].set()
        for t in list(self.eng._threads.values()):
            t.join(5)
        self.assertEqual(self.active, before)

    def test_expiry_is_the_deadline_when_it_comes_before_the_weekly_reset(self) -> None:
        now = datetime(2027, 2, 26, 18, tzinfo=timezone.utc)
        expiry = datetime(2027, 2, 28).astimezone()
        u = urgency.compute_urgency(HUNT, snap(HUNT, 50.0, 120, base=now), 2.0, now)
        self.assertEqual((u["deadline_kind"], u["deadline"]), ("expiry", iso(expiry)))
        self.assertAlmostEqual(u["pct_per_hour"], 50.0 / ((expiry - now) / timedelta(hours=1)), places=3)
        early = now - timedelta(days=30)
        u = urgency.compute_urgency(HUNT, snap(HUNT, 50.0, 120, base=early), 2.0, early)
        self.assertEqual(u["deadline_kind"], "reset")


class TestPoolMigration(QuotaCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = config.get_config_path(self.home)

    def write_raw(self, **kw) -> None:
        config.atomic_write_json(self.path, {"maker": AGY1, "checker": "claude", "mode": "persistent", **kw})

    def test_joins_an_existing_pool_once_and_stays_removed(self) -> None:
        # the live config on 2026-12-31: grok was migrated already
        old_pool = ["claude", AGY1, AGY2, AGY3, "grok"]
        self.write_raw(agent_pool=old_pool, pool_migrated_agents=["grok"])
        self.assertEqual(config.load_config(self.home).agent_pool, [*old_pool, HUNT])
        raw = config.read_json(self.path)
        self.assertEqual((raw["agent_pool"], raw["pool_migrated_agents"]), ([*old_pool, HUNT], ["grok", HUNT]))
        self.assertEqual(config.load_config(self.home).agent_pool, [*old_pool, HUNT])  # not added twice

        self.app().update_assignment({"agent_pool": old_pool})  # the dashboard's pool checkbox
        for _ in range(2):
            self.assertEqual(config.load_config(self.home).agent_pool, old_pool)

    def test_a_removed_grok_stays_removed_when_this_account_joins(self) -> None:
        self.write_raw(agent_pool=["claude", AGY1], pool_migrated_agents=["grok"])
        self.assertEqual(config.load_config(self.home).agent_pool, ["claude", AGY1, HUNT])

    def test_already_in_the_pool_or_a_new_config(self) -> None:
        self.write_raw(agent_pool=[HUNT, "claude"], pool_migrated_agents=["grok"])
        self.assertEqual(config.load_config(self.home).agent_pool, [HUNT, "claude"])
        self.path.unlink()
        config.init_default_config(self.home)
        raw = config.read_json(self.path)
        self.assertEqual(raw["agent_pool"], list(config.VALID_AGENTS))
        self.assertEqual(config.load_config(self.home).to_dict(), raw)


if __name__ == "__main__":
    unittest.main()
