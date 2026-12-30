"""Unit and HTTP integration tests for the Phase 4 Maker-Checker dashboard."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from dashboard import server
from dashboard.server import DashboardApp, create_server
from runner import accounts, config, quota


class FakeGH:
    def __init__(self) -> None:
        self.ensured: list[str] = []

    def ensure_labels(self, repo: str) -> list[str]:
        self.ensured.append(repo)
        return ["needs-maker", "needs-checker", "needs-nick", "approved"]


class TestDashboardHTTP(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["MAKERCHECKER_DASHBOARD_QUIET"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.gh = FakeGH()
        self.cloned: list[str] = []
        self.repos = [
            {
                "full_name": "nickweseman/lift_log",
                "private": False,
                "archived": False,
                "default_branch": "master",
                "updated_at": "2026-12-27T00:00:00Z",
                "description": "Lift Log",
            },
            {
                "full_name": "nickweseman/old_archive",
                "private": True,
                "archived": True,
                "default_branch": "main",
                "updated_at": "2025-01-01T00:00:00Z",
                "description": "Archived",
            },
        ]
        self.app = DashboardApp(
            home=self.home,
            gh=self.gh,
            repo_lister=lambda: list(self.repos),
            clone_preparer=lambda repo, role="maker", home=None: (self.cloned.append(repo) or self.home),
            active_agy_getter=lambda: "controlman756@gmail.com",
            gui_detector=lambda: accounts.GuiStatus(True, 5, ["Antigravity"], 100),
            claude_quota_fn=lambda: quota.QuotaCheckResult(
                agent="claude",
                ok=True,
                windows=[quota.QuotaWindow("session", 90.0, "", 15.0), quota.QuotaWindow("weekly", 95.0, "", 10.0)],
            ),
            agy_quota_fn=lambda agent, allow_switch=False: quota.QuotaCheckResult(
                agent=agent,
                ok=True,
                windows=[quota.QuotaWindow("5h", 50.0, "", 20.0), quota.QuotaWindow("weekly", 80.0, "", 15.0)],
            ),
        )
        self.server = create_server(host="127.0.0.1", port=0, app=self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_health_and_static_index(self) -> None:
        status, data = self._req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            self.assertIn("Maker-Checker", html)
            self.assertIn(f"/static/app.js?v={server.static_asset_version('app.js')}", html)
            self.assertIn(f"/static/style.css?v={server.static_asset_version('style.css')}", html)
            self.assertIn("Next to claim", html)
            self.assertNotIn("Preferred pair", html)
            self.assertIn('id="updatedAt"', html)
            self.assertIn('id="staleBanner"', html)

        status, st = self._req("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(st["asset_version"], server.static_asset_version("app.js"))
        self.assertEqual(st["asset_versions"]["app.js"], server.static_asset_version("app.js"))
        self.assertEqual(st["asset_versions"]["style.css"], server.static_asset_version("style.css"))

    def test_static_asset_version_changes_when_app_js_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            static_dir = Path(td)
            (static_dir / "index.html").write_text(
                '<link rel="stylesheet" href="/static/style.css?v=1" />'
                '<script src="/static/app.js?v=1"></script>',
                encoding="utf-8",
            )
            (static_dir / "style.css").write_text("body { color: #fff; }\n", encoding="utf-8")
            (static_dir / "app.js").write_text("console.log('v1');\n", encoding="utf-8")

            v1 = server.static_asset_version("app.js", static_dir)
            html1 = server.render_index_html(static_dir).decode("utf-8")
            self.assertIn(f"/static/app.js?v={v1}", html1)

            (static_dir / "app.js").write_text("console.log('v2');\n", encoding="utf-8")
            v2 = server.static_asset_version("app.js", static_dir)
            html2 = server.render_index_html(static_dir).decode("utf-8")
            self.assertNotEqual(v1, v2)
            self.assertIn(f"/static/app.js?v={v2}", html2)

    def test_config_assignment_validation_and_same_model_warning(self) -> None:
        # Identical choice blocked
        status, err = self._req("POST", "/api/config", {"maker": "claude", "checker": "claude", "mode": "persistent"})
        self.assertEqual(status, 400)
        self.assertIn("identical", err["error"])

        # agy-vs-agy on 2 different accounts allowed with same_model_warning=True
        status, data = self._req(
            "POST",
            "/api/config",
            {
                "maker": "agy:trumpernickel2@yahoo.com",
                "checker": "agy:controlman756@gmail.com",
                "mode": "round_robin",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["same_model_warning"])
        self.assertEqual(data["config"]["mode"], "round_robin")

        # Persisted to config.json
        saved = config.load_config(self.home)
        self.assertEqual(saved.maker, "agy:trumpernickel2@yahoo.com")
        self.assertEqual(saved.checker, "agy:controlman756@gmail.com")
        self.assertEqual(saved.mode, "round_robin")

    def test_state_poll_is_read_only(self) -> None:
        quota_calls = {"claude": 0, "agy": 0}

        def claude_quota():
            quota_calls["claude"] += 1
            return quota.QuotaCheckResult(
                agent="claude",
                ok=True,
                windows=[quota.QuotaWindow("session", 90.0, "", 15.0), quota.QuotaWindow("weekly", 95.0, "", 10.0)],
            )

        def agy_quota(agent, allow_switch=False):
            quota_calls["agy"] += 1
            return quota.QuotaCheckResult(
                agent=agent,
                ok=True,
                windows=[quota.QuotaWindow("5h", 50.0, "", 20.0), quota.QuotaWindow("weekly", 80.0, "", 15.0)],
            )

        self.app.claude_quota_fn = claude_quota
        self.app.agy_quota_fn = agy_quota
        status, st = self._req("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("asset_version", st)
        self.assertEqual(quota_calls, {"claude": 0, "agy": 0})

    def test_dashboard_js_autorefresh(self) -> None:
        script = Path(__file__).resolve().parent / "test_dashboard_refresh.mjs"
        proc = subprocess.run(
            ["node", str(script)],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("passed", proc.stdout)

    def test_refresh_active_quotas_does_not_switch_accounts(self) -> None:
        status, data = self._req("POST", "/api/quotas/refresh", {})
        self.assertEqual(status, 200)
        self.assertIsNotNone(data["quotas"]["claude"])
        self.assertIsNotNone(data["quotas"]["agy:controlman756@gmail.com"])
        # Inactive agy accounts remain None (no background refresh / switch)
        self.assertIsNone(data["quotas"]["agy:trumpernickel2@yahoo.com"])
        self.assertIsNone(data["quotas"]["agy:nick.weseman@gmail.com"])

    def test_watched_repos_add_remove_and_self_repo_blocked(self) -> None:
        # Self-repo excluded
        status, err = self._req("POST", "/api/watched-repos", {"repo": "nickweseman/makerchecker"})
        self.assertEqual(status, 400)
        self.assertIn("Cannot watch", err["error"])

        # Add Lift Log -> ensures labels, prepares clone, persists config
        status, data = self._req(
            "POST",
            "/api/watched-repos",
            {"repo": "nickweseman/lift_log", "test_command": "npm test"},
        )
        self.assertEqual(status, 201)
        entry = self._wait_for_setup()
        self.assertEqual((entry["labels_status"], entry["clone_status"]), ("ready", "ready"))
        self.assertIn("needs-maker", entry["created_labels"])
        self.assertEqual(self.gh.ensured, ["nickweseman/lift_log"])
        self.assertEqual(self.cloned, ["nickweseman/lift_log"])

        # Repos endpoint marks lift_log as watched
        status, rdata = self._req("GET", "/api/repos")
        self.assertEqual(status, 200)
        ll = next(r for r in rdata["repos"] if r["full_name"] == "nickweseman/lift_log")
        self.assertTrue(ll["watched"])

        # Confirm pre-existing item writes to config.json
        status, cdata = self._req("POST", "/api/parked/confirm", {"repo": "nickweseman/lift_log", "number": 7})
        self.assertEqual(status, 200)
        saved = config.load_config(self.home)
        self.assertEqual(saved.watched_repos[0].confirmed_preexisting, [7])

        # Reassign parked item writes reassign_requests to config.json
        status, pdata = self._req("POST", "/api/parked/reassign", {"key": "nickweseman/lift_log#10"})
        self.assertEqual(status, 200)
        saved = config.load_config(self.home)
        self.assertIn("nickweseman/lift_log#10", saved.reassign_requests)

        # Remove repo
        status, ddata = self._req("DELETE", "/api/watched-repos/nickweseman%2Flift_log")
        self.assertEqual(status, 200)
        self.assertEqual(ddata["config"]["watched_repos"], [])

    def _wait_for_setup(self) -> dict:
        deadline = time.monotonic() + 5
        while True:
            _, st = self._req("GET", "/api/state")
            entry = st["config"]["watched_repos"][0]
            busy = entry["labels_status"] == "running" or entry["clone_status"] == "cloning"
            if not busy or time.monotonic() > deadline:
                return entry
            time.sleep(0.02)

    def test_add_repo_does_not_wait_for_github_and_reports_failures(self) -> None:
        release = threading.Event()

        def blocked_then_fail(what: str):
            def run(*_args: object, **_kw: object) -> None:
                release.wait(10)
                raise RuntimeError(f"{what} boom")

            return run

        self.app.clone_preparer = blocked_then_fail("clone")
        self.gh.ensure_labels = blocked_then_fail("label")
        try:
            # Responds (and saves the repo) while all GitHub work is still blocked
            status, data = self._req("POST", "/api/watched-repos", {"repo": "nickweseman/lift_log"})
            self.assertEqual(status, 201)
            entry = data["state"]["config"]["watched_repos"][0]
            self.assertEqual((entry["labels_status"], entry["clone_status"]), ("running", "cloning"))
            self.assertEqual(config.load_config(self.home).watched_repos[0].repo, "nickweseman/lift_log")
        finally:
            release.set()
        entry = self._wait_for_setup()
        self.assertEqual((entry["labels_status"], entry["clone_status"]), ("error", "error"))
        self.assertIn("label boom", entry["label_error"])
        self.assertIn("clone boom", entry["clone_error"])

    def test_add_repo_default_waits_for_labels(self) -> None:
        # MCP path: labels must exist on return so create_task_issue can use them right away
        res = self.app.add_watched_repo({"repo": "nickweseman/lift_log"})
        self.assertEqual(res["labels_status"], "ready")
        self.assertIn("needs-maker", res["created_labels"])


if __name__ == "__main__":
    unittest.main()
