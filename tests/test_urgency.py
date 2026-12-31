"""Acceptance tests for quota urgency: burn-rate math, "use next", explicit-first claims, and urgency fallback."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from runner import config, quota, urgency
from tests.test_quota_refresh import QuotaCase, ago
from tests.test_slots import A, AGY1, AGY2, AGY3, AGY4

NOW = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def snap(agent: str, weekly: float, hours: float, short: float = 100.0, checked_at: str | None = None,
         base: datetime | None = None) -> dict:
    """Snapshot in the real shape: a weekly window plus a short window that is nearly always steeper."""
    base = base or datetime.now(timezone.utc)
    name, short_min, weekly_min = ("session", 15.0, 10.0) if agent == "claude" else ("5h", 20.0, 15.0)
    windows = [quota.QuotaWindow(name, short, iso(base + timedelta(hours=5)), short_min),
               quota.QuotaWindow("weekly", weekly, iso(base + timedelta(hours=hours)), weekly_min)]
    res = quota.QuotaCheckResult(agent, all(w.ok for w in windows), checked_at or iso(base), windows)
    return quota.merge_snapshot(None, res.to_dict())


def seeded(**kw) -> dict:
    """The accounts as seen on 2026-12-30, plus made-up low-urgency figures for the later AGY4."""
    return {"claude": snap("claude", 69.0, 95, 91.0, **kw), AGY1: snap(AGY1, 81.6, 94, 93.6, **kw),
            AGY2: snap(AGY2, 43.8, 26, **kw), AGY3: snap(AGY3, 89.3, 94, **kw),
            "grok": snap("grok", 50.0, 120, **kw), AGY4: snap(AGY4, 20.0, 94, **kw)}


class TestBurnMath(unittest.TestCase):
    def compute(self, agent: str = AGY3, warn: float = 2.0, expires_on: str | None = None, now: datetime = NOW, **kw):
        args = {"weekly": 43.8, "hours": 26, "base": NOW, **kw}
        return urgency.compute_urgency(agent, snap(agent, **args), warn, now, expires_on)

    def test_a2_rate_is_remaining_over_hours_to_reset(self) -> None:
        u = self.compute()
        self.assertAlmostEqual(u["pct_per_hour"], 43.8 / 26, places=3)
        self.assertAlmostEqual(u["pct_per_day"], 43.8 / 26 * 24, places=1)
        self.assertEqual(u["text"], "Burn 1.7%/hr (40%/day) or lose it — resets in 26h")
        short = self.compute(weekly=12.0, hours=6)
        self.assertIsNone(short["pct_per_day"])  # deadline within 24h
        self.assertEqual(short["text"], "Burn 2.0%/hr or lose it — resets in 6h")

    def test_a2_expiry_before_reset_is_the_deadline(self) -> None:
        expiry = datetime(2026, 12, 31).astimezone()
        u = self.compute(weekly=50.0, hours=94, expires_on="2026-12-31")
        self.assertEqual((u["deadline_kind"], u["deadline"]), ("expiry", iso(expiry)))
        self.assertAlmostEqual(u["pct_per_hour"], 50.0 / ((expiry - NOW).total_seconds() / 3600), places=3)
        self.assertIn("account expires in", u["text"])
        for later_or_past in ("2027-03-14", "2026-12-01"):
            self.assertEqual(self.compute(expires_on=later_or_past)["deadline_kind"], "reset")

    def test_a2_known_promo_dates_apply_without_being_passed_in(self) -> None:
        now = datetime(2027, 1, 13, 18, tzinfo=timezone.utc)
        u = self.compute(agent=AGY1, base=now, now=now, hours=100)
        self.assertEqual(u["deadline_kind"], "expiry")

    def test_a2_binding_window_is_weekly_even_when_the_short_window_is_steeper(self) -> None:
        u = self.compute(short=100.0)  # 5h window: 100% in 5h = 20%/hr
        self.assertEqual(u["window"], "weekly")
        self.assertLess(u["pct_per_hour"], 2)

    def test_a2_claude_text_reset_times(self) -> None:
        def local(*args: int) -> datetime:
            return datetime(*args).astimezone()

        checked = local(2026, 12, 30, 9, 35)
        for text, want in {
            "Jan 3, 2027, 9am": local(2027, 1, 3, 9), "Dec 30, 2pm": local(2026, 12, 30, 14),
            "Jan 3, 6:50pm": local(2027, 1, 3, 18, 50), "Jan 3 at 12am": local(2027, 1, 3),
            "2pm": local(2026, 12, 30, 14), "8am": local(2026, 12, 31, 8),
            "2026-12-31T18:01:45Z": datetime(2026, 12, 31, 18, 1, 45, tzinfo=timezone.utc),
        }.items():
            self.assertEqual(urgency.parse_reset_time(text, checked), want, text)
        for bad in ("", "soon", "Foo 3, 9am", "Feb 31, 9am", "2026-99-99"):
            self.assertIsNone(urgency.parse_reset_time(bad, checked), bad)

    def test_unknown_after_reset_or_without_figures(self) -> None:
        self.assertIsNone(self.compute(now=NOW + timedelta(hours=27)))
        self.assertIsNone(urgency.compute_urgency("claude", None, 2.0))
        failed = quota.merge_snapshot(None, quota.QuotaCheckResult("claude", False, error="x").to_dict())
        self.assertIsNone(urgency.compute_urgency("claude", failed, 2.0))

    def test_stale_after_one_hour(self) -> None:
        self.assertFalse(self.compute(now=NOW + timedelta(minutes=59))["stale"])
        self.assertTrue(self.compute(now=NOW + timedelta(minutes=61))["stale"])

    def test_a4_warning_threshold_is_configurable(self) -> None:
        self.assertFalse(self.compute()["warning"])
        self.assertTrue(self.compute(warn=1.5)["warning"])
        self.assertTrue(self.compute(weekly=80.0)["warning"])  # 3.1%/hr against the default 2
        cfg = config.RunnerConfig.from_dict({})
        self.assertEqual(cfg.burn_warning_pct_per_hour, 2.0)
        cfg.burn_warning_pct_per_hour = 1.5
        self.assertEqual(config.RunnerConfig.from_dict(cfg.to_dict()).burn_warning_pct_per_hour, 1.5)
        cfg.burn_warning_pct_per_hour = 0
        self.assertTrue(cfg.validate())


class TestDashboardUrgency(QuotaCase):
    def payload(self, snaps: dict) -> dict:
        self.eng.state["last_seen_quotas"] = snaps
        self.eng._persist(self.eng.state)
        return self.app().get_dashboard_payload()

    def test_a1_controlman_is_use_next_with_the_highest_rate(self) -> None:
        p = self.payload(seeded())
        self.assertEqual(p["use_next"], AGY2)
        self.assertEqual(p["urgency_order"], [AGY2, AGY3, AGY1, "claude", "grok", AGY4])
        rates = {a: u["pct_per_hour"] for a, u in p["quota_urgency"].items()}
        self.assertEqual(max(rates, key=rates.get), AGY2)
        self.assertIn("Burn 1.7%/hr", p["quota_urgency"][AGY2]["text"])
        self.assertFalse(any(u["warning"] for u in p["quota_urgency"].values()))

    def test_a4_configured_threshold_reaches_the_dashboard(self) -> None:
        self.write_config(burn_warning_pct_per_hour=1.5)
        p = self.payload(seeded())
        self.assertEqual([a for a, u in p["quota_urgency"].items() if u["warning"]], [AGY2])

    def test_unclaimable_or_unknown_account_is_never_use_next(self) -> None:
        snaps = seeded()
        snaps[AGY2] = snap(AGY2, 43.8, 26, short=5.0)
        del snaps["claude"]
        p = self.payload(snaps)
        self.assertEqual(p["use_next"], AGY3)
        self.assertEqual((p["urgency_order"][0], p["urgency_order"][-1]), (AGY2, "claude"))
        self.assertIsNone(self.payload({})["use_next"])


class TestUrgencyClaims(QuotaCase):
    def claim(self, snaps: dict, *labels: str, number: int = 1) -> dict:
        self.eng.state["last_seen_quotas"] = snaps
        self.gh.add(A, number, "issue", "needs-maker", *labels)
        self.held(A)
        slots = self.tick()["slots"]
        return slots["1"]["locked_assignment"] if slots else {}

    def test_explicit_assignment_beats_higher_urgency_pool_account(self) -> None:
        # lift_log#7 scenario: dashboard grok/claude, agy accounts much more urgent -> grok claims maker.
        self.write_config(maker="grok", checker="claude")
        self.assertEqual(self.claim(seeded()), {"maker": "grok", "checker": "claude"})
        self.assertEqual(self.quota_calls, [])  # all figures were fresh
        (entry,) = self.events("account_claimed")
        self.assertIn("maker grok (explicit; urgency 0.42%/hr", entry["message"])
        self.assertIn("checker claude (explicit; urgency 0.73%/hr", entry["message"])
        self.assertEqual(entry["data"]["dashboard_pair"], {"maker": "grok", "checker": "claude"})
        self.assertEqual(entry["data"]["claim_mode"], {"maker": "explicit", "checker": "explicit"})
        self.assertEqual(entry["data"]["fallback_reasons"], {})
        self.assertAlmostEqual(entry["data"]["pct_per_hour"]["maker"], 50.0 / 120, places=3)
        self.assertAlmostEqual(entry["data"]["pct_per_hour"]["checker"], 69.0 / 95, places=3)

    def test_explicit_same_family_checker_claims(self) -> None:
        # Explicit same-family pair is honored even though claude/grok are eligible.
        self.write_config(maker=AGY1, checker=AGY2)
        self.assertEqual(self.claim(seeded()), {"maker": AGY1, "checker": AGY2})
        (entry,) = self.events("account_claimed")
        self.assertEqual(entry["data"]["claim_mode"], {"maker": "explicit", "checker": "explicit"})
        self.assertEqual(entry["data"]["fallback_reasons"], {})

    def test_explicit_agent_not_in_pool_still_claims(self) -> None:
        self.write_config(maker="grok", checker="claude", agent_pool=["claude", AGY1, AGY2])
        self.assertEqual(self.claim(seeded()), {"maker": "grok", "checker": "claude"})

    def test_explicit_maker_low_falls_back_to_most_urgent_eligible(self) -> None:
        # Explicit maker (grok) is below threshold -> falls back to AGY2 (most urgent);
        # explicit checker (claude) is still honored.
        self.write_config(maker="grok", checker="claude")
        snaps = seeded()
        snaps["grok"] = snap("grok", 5.0, 120)
        self.assertEqual(self.claim(snaps), {"maker": AGY2, "checker": "claude"})
        (entry,) = self.events("account_claimed")
        self.assertIn(f"maker {AGY2} (fallback from grok: low; urgency 1.68%/hr", entry["message"])
        self.assertIn("checker claude (explicit; urgency 0.73%/hr", entry["message"])
        self.assertEqual(entry["data"]["claim_mode"], {"maker": "fallback", "checker": "explicit"})
        self.assertEqual(entry["data"]["fallback_reasons"], {"maker": "low"})

    def test_fallback_checker_prefers_other_family_then_most_urgent(self) -> None:
        # Explicit maker=claude is ok; explicit checker=grok is low -> fallback picks AGY2 (most urgent non-claude).
        self.write_config(maker="claude", checker="grok")
        snaps = seeded()
        snaps["grok"] = snap("grok", 5.0, 120)
        self.assertEqual(self.claim(snaps), {"maker": "claude", "checker": AGY2})
        (entry,) = self.events("account_claimed")
        self.assertEqual(entry["data"]["claim_mode"], {"maker": "explicit", "checker": "fallback"})
        self.assertEqual(entry["data"]["fallback_reasons"], {"checker": "low"})

    def test_fallback_checker_uses_maker_family_when_other_families_are_low(self) -> None:
        # Explicit maker=claude and explicit checker=grok are both low -> maker falls back to AGY2,
        # checker falls back to AGY3 (most urgent remaining since all non-agy are low).
        self.write_config(maker="claude", checker="grok")
        snaps = seeded()
        snaps["claude"] = snap("claude", 5.0, 95)
        snaps["grok"] = snap("grok", 5.0, 95)
        self.assertEqual(self.claim(snaps), {"maker": AGY2, "checker": AGY3})

    def test_fallback_never_claims_below_threshold_even_if_most_urgent(self) -> None:
        # Explicit maker=grok is low -> fallback skips AGY2 (most urgent but under minimum) and takes AGY3.
        self.write_config(maker="grok", checker="claude")
        for low in ({"weekly": 14.0, "hours": 1}, {"weekly": 43.8, "hours": 26, "short": 5.0}):
            with self.subTest(low):
                snaps = seeded()
                snaps["grok"] = snap("grok", 5.0, 120)
                snaps[AGY2] = snap(AGY2, **low)
                self.assertEqual(max(snaps, key=lambda a: urgency.rate_of(
                    urgency.compute_urgency(a, snaps[a], 2.0))), AGY2)
                self.assertEqual(self.claim(snaps), {"maker": AGY3, "checker": "claude"})
                self.release_all()
                self.eng = self.make_engine()

    def test_stale_fallback_favourite_is_refreshed_first_and_then_decided(self) -> None:
        # Explicit maker=grok is low -> fallback checks stale top candidate AGY2 first, sees lower rate, takes AGY3.
        self.write_config(maker="grok", checker="claude")
        snaps = seeded()
        snaps["grok"] = snap("grok", 5.0, 120)
        snaps[AGY2] = snap(AGY2, 43.8, 26, checked_at=ago(minutes=16))
        fresh = snap(AGY2, 16.0, 26)  # used up elsewhere since: 0.6%/hr, no longer the most urgent
        self.low[AGY2] = quota.QuotaCheckResult(AGY2, True, windows=[
            quota.QuotaWindow(w["name"], w["remaining_pct"], w["reset_time"], w["threshold_pct"])
            for w in fresh["windows"]])
        self.assertEqual(self.claim(snaps), {"maker": AGY3, "checker": "claude"})
        self.assertEqual([a for a, _ in self.quota_calls], [AGY2])  # only the stale fallback favourite was checked

    def test_explicit_maker_gui_falls_back_to_eligible_pool_account(self) -> None:
        # Explicit maker=AGY1 blocked by Antigravity GUI -> falls back to claude (non-agy, ok).
        self.write_config(maker=AGY1, checker="grok")
        snaps = seeded()
        snaps[AGY1] = snap(AGY1, 81.6, 94, checked_at=ago(minutes=20))
        snaps[AGY2] = snap(AGY2, 43.8, 26, checked_at=ago(minutes=20))
        snaps[AGY3] = snap(AGY3, 89.3, 94, checked_at=ago(minutes=20))
        for agy in (AGY1, AGY2, AGY3):
            self.low[agy] = quota.QuotaCheckResult(agy, False, deferred_gui=True, error="Antigravity GUI is running")
        self.assertEqual(self.claim(snaps), {"maker": "claude", "checker": "grok"})
        (entry,) = self.events("account_claimed")
        self.assertEqual(entry["data"]["claim_mode"], {"maker": "fallback", "checker": "explicit"})
        self.assertEqual(entry["data"]["fallback_reasons"], {"maker": "gui"})

    def test_round_robin_due_pair_is_honored_over_urgency(self) -> None:
        # Round-robin swaps grok/claude across items even while AGY2 has the highest urgency.
        self.write_config(maker="grok", checker="claude", mode="round_robin")
        self.assertEqual(self.claim(seeded(), number=1), {"maker": "grok", "checker": "claude"})
        self.release_all()
        self.gh.items[(A, 1)]["labels"].clear()  # finish item 1 so repo A is free
        self.eng._finished_at.clear()
        self.assertEqual(self.claim(seeded(), number=2), {"maker": "claude", "checker": "grok"})

    def test_locked_item_keeps_its_pair(self) -> None:
        self.eng.state["item_history"][f"{A}#1"] = {"locked_assignment": {"maker": AGY1, "checker": "claude"}}
        self.assertEqual(self.claim(seeded()), {"maker": AGY1, "checker": "claude"})
        self.assertEqual(self.events("account_claimed"), [])


if __name__ == "__main__":
    unittest.main()
