"""Unit and HTTP integration tests for the Maker-Checker MCP Streamable HTTP endpoint (/mcp)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from dashboard.oauth import OAuthProvider, SCOPE_READ, SCOPE_WRITE
from dashboard.server import DashboardApp, create_server
from runner import accounts, config, quota, state


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FakeMCPGH:
    def __init__(self) -> None:
        self.ensured: list[str] = []
        self.created_issues: list[dict] = []

    def ensure_labels(self, repo: str) -> list[str]:
        self.ensured.append(repo)
        return ["needs-maker", "needs-checker", "needs-nick", "approved", "fast-lane"]

    def create_issue(self, repo: str, title: str, body: str, labels: list[str] | None = None) -> dict:
        num = len(self.created_issues) + 1
        rec = {
            "repo": repo,
            "number": num,
            "url": f"https://github.com/{repo}/issues/{num}",
            "title": title,
            "body": body,
            "labels": list(labels or []),
        }
        self.created_issues.append(rec)
        return {k: v for k, v in rec.items() if k != "body"}


class TestMCPEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["MAKERCHECKER_DASHBOARD_QUIET"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.gh = FakeMCPGH()
        self.cloned: list[str] = []
        self.repos = [
            {
                "full_name": "nickweseman/lift_log",
                "private": False,
                "archived": False,
                "default_branch": "master",
                "updated_at": "2026-12-28T00:00:00Z",
                "description": "Lift Log",
            }
        ]
        # Seed state with a few audit log entries
        st = state.default_state()
        st["log_tail"] = [
            {"ts": "2026-12-28T10:00:00Z", "event": "poll_start", "message": "Polling watched repos"},
            {"ts": "2026-12-28T10:01:00Z", "event": "pr_merged", "message": "Merged PR #2 on lift_log"},
        ]
        state.save_state(st, self.home)

        self.app = DashboardApp(
            home=self.home,
            gh=self.gh,
            repo_lister=lambda: list(self.repos),
            clone_preparer=lambda repo, role="maker", home=None: (self.cloned.append(repo) or self.home),
            active_agy_getter=lambda: "controlman756@gmail.com",
            gui_detector=lambda: accounts.GuiStatus(False, 0, [], 5000),
            claude_quota_fn=lambda: quota.QuotaCheckResult(
                agent="claude",
                ok=True,
                windows=[quota.QuotaWindow("session", 92.0, "", 15.0)],
            ),
            agy_quota_fn=lambda agent, allow_switch=False: quota.QuotaCheckResult(
                agent=agent,
                ok=True,
                windows=[quota.QuotaWindow("5h", 80.0, "", 20.0)],
            ),
        )
        self.oauth = OAuthProvider(
            home=self.home,
            public_origin="https://makerchecker.nickweseman.com",
            use_credential_manager=False,
        )
        self.token = self.oauth.mint_bearer_token(clipboard=False)
        self.server = create_server(host="127.0.0.1", port=0, app=self.app, oauth_provider=self.oauth)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _raw_req(
        self,
        method: str,
        path: str = "/mcp",
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        with_auth: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        url = f"http://127.0.0.1:{self.port}{path}"
        hdrs = {"Content-Type": "application/json"}
        if with_auth:
            hdrs["Authorization"] = f"Bearer {self.token}"
        hdrs.update(headers or {})
        req = urllib.request.Request(url, data=raw_body, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read()

    def _rpc(
        self,
        payload: dict | list,
        headers: dict[str, str] | None = None,
        with_auth: bool = True,
    ) -> tuple[int, dict | list | None]:
        status, _, body = self._raw_req(
            "POST",
            "/mcp",
            json.dumps(payload).encode("utf-8"),
            headers=headers,
            with_auth=with_auth,
        )
        if not body:
            return status, None
        return status, json.loads(body.decode("utf-8"))

    def test_bearer_auth_required(self) -> None:
        # Static bearer token must never be stored in plaintext on disk
        secrets_text = (self.home / "oauth_secrets.json").read_text(encoding="utf-8")
        self.assertNotIn(self.token, secrets_text)
        self.assertIn("scrypt$", secrets_text)

        # Missing Authorization header -> 401 with resource_metadata
        status, headers, _ = self._raw_req(
            "POST",
            "/mcp",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
            with_auth=False,
        )
        self.assertEqual(status, 401)
        www_auth = headers.get("WWW-Authenticate", "")
        self.assertIn("Bearer", www_auth)
        self.assertIn('resource_metadata="https://makerchecker.nickweseman.com/.well-known/oauth-protected-resource"', www_auth)

        # Wrong token -> 401
        status, _ = self._rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(status, 401)

        # Valid token -> 200
        status, resp = self._rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(status, 200)
        assert isinstance(resp, dict)
        self.assertEqual(resp["result"], {})

    def _pkce_pair(self) -> tuple[str, str]:
        verifier = "test-pkce-verifier-string-with-enough-entropy-1234567890"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        return verifier, challenge

    def _complete_oauth_flow(self, scopes: list[str]) -> dict:
        # 1. Dynamic Client Registration
        status, _, body = self._raw_req(
            "POST",
            "/oauth/register",
            json.dumps(
                {
                    "client_name": "Test Gemini Client",
                    "redirect_uris": ["https://client.example.com/callback"],
                    "token_endpoint_auth_method": "none",
                }
            ).encode("utf-8"),
            with_auth=False,
        )
        self.assertEqual(status, 201)
        reg = json.loads(body.decode("utf-8"))
        client_id = reg["client_id"]

        verifier, challenge = self._pkce_pair()
        qs = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "https://client.example.com/callback",
                "state": "xyz123",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": " ".join(scopes),
            }
        )
        # 2. GET /oauth/authorize (consent page + CSRF cookie)
        status, headers, html_bytes = self._raw_req("GET", f"/oauth/authorize?{qs}", with_auth=False)
        self.assertEqual(status, 200)
        html_str = html_bytes.decode("utf-8")
        self.assertIn("Approve Maker-Checker MCP", html_str)
        # Write scope checkbox must NOT be pre-checked
        self.assertNotIn(f'value="{SCOPE_WRITE}" checked', html_str)
        m = re.search(r'name="csrf_token" value="([^"]+)"', html_str)
        self.assertIsNotNone(m)
        csrf_token = m.group(1)
        set_cookie = headers.get("Set-Cookie", "")
        cookie_pair = set_cookie.split(";", 1)[0]

        # 3. POST /oauth/authorize with CSRF cookie -> 302 redirect with code
        form_pairs = [
            ("response_type", "code"),
            ("client_id", client_id),
            ("redirect_uri", "https://client.example.com/callback"),
            ("state", "xyz123"),
            ("code_challenge", challenge),
            ("code_challenge_method", "S256"),
            ("csrf_token", csrf_token),
            ("decision", "approve"),
        ]
        for s in scopes:
            form_pairs.append(("scope", s))
        opener = urllib.request.build_opener(_NoRedirect())
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/oauth/authorize",
            data=urllib.parse.urlencode(form_pairs).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie_pair},
        )
        try:
            opener.open(req, timeout=5)
            self.fail("Expected 302 redirect from /oauth/authorize")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 302)
            loc = exc.headers.get("Location", "")
        parsed_loc = urllib.parse.urlparse(loc)
        loc_qs = urllib.parse.parse_qs(parsed_loc.query)
        self.assertEqual(loc_qs["state"][0], "xyz123")
        code = loc_qs["code"][0]

        # 4. POST /oauth/token -> access_token + refresh_token
        token_form = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "client_id": client_id,
                "redirect_uri": "https://client.example.com/callback",
                "code": code,
                "code_verifier": verifier,
            }
        ).encode("utf-8")
        status, _, tok_body = self._raw_req(
            "POST",
            "/oauth/token",
            token_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            with_auth=False,
        )
        self.assertEqual(status, 200)
        tok = json.loads(tok_body.decode("utf-8"))
        tok["client_id"] = client_id
        return tok

    def test_oauth_discovery_pkce_scopes_rotation_and_revocation(self) -> None:
        # Discovery endpoints return public issuer URL (never localhost)
        status, _, pr_raw = self._raw_req("GET", "/.well-known/oauth-protected-resource", with_auth=False)
        self.assertEqual(status, 200)
        pr = json.loads(pr_raw.decode("utf-8"))
        self.assertEqual(pr["resource"], "https://makerchecker.nickweseman.com/mcp")
        self.assertEqual(pr["authorization_servers"], ["https://makerchecker.nickweseman.com"])

        status, _, as_raw = self._raw_req("GET", "/.well-known/oauth-authorization-server", with_auth=False)
        self.assertEqual(status, 200)
        as_meta = json.loads(as_raw.decode("utf-8"))
        self.assertEqual(as_meta["issuer"], "https://makerchecker.nickweseman.com")
        self.assertEqual(as_meta["code_challenge_methods_supported"], ["S256"])

        # Reject plain PKCE on /oauth/authorize
        status, _, reg_body = self._raw_req(
            "POST",
            "/oauth/register",
            json.dumps({"redirect_uris": ["https://client.example.com/cb"]}).encode("utf-8"),
            with_auth=False,
        )
        cid = json.loads(reg_body.decode("utf-8"))["client_id"]
        bad_qs = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": cid,
                "redirect_uri": "https://client.example.com/cb",
                "code_challenge": "plain-challenge",
                "code_challenge_method": "plain",
            }
        )
        status, _, _ = self._raw_req("GET", f"/oauth/authorize?{bad_qs}", with_auth=False)
        self.assertEqual(status, 400)

        # Full flow with READ-ONLY scope
        tok_read = self._complete_oauth_flow([SCOPE_READ])
        # Refresh token is persisted hashed, never plaintext
        store_text = (self.home / "oauth_store.json").read_text(encoding="utf-8")
        self.assertNotIn(tok_read["refresh_token"], store_text)

        # Read tool succeeds
        st, resp = self._rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_queue", "arguments": {}}},
            headers={"Authorization": f"Bearer {tok_read['access_token']}"},
            with_auth=False,
        )
        self.assertEqual(st, 200)
        assert isinstance(resp, dict)
        self.assertFalse(resp["result"]["isError"])

        # Write tool is REJECTED for read-only token
        st, resp = self._rpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "update_assignment", "arguments": {"mode": "round_robin"}},
            },
            headers={"Authorization": f"Bearer {tok_read['access_token']}"},
            with_auth=False,
        )
        self.assertEqual(st, 200)
        assert isinstance(resp, dict)
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("Insufficient scope", resp["result"]["content"][0]["text"])

        # Wrong-audience and expired tokens are rejected with 401
        wrong_aud_jwt = self.oauth._sign_jwt(
            {
                "iss": "https://makerchecker.nickweseman.com",
                "sub": "nick",
                "aud": "https://other.nickweseman.com/mcp",
                "scope": SCOPE_READ,
                "exp": int(time.time()) + 3600,
            }
        )
        st, _ = self._rpc(
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            headers={"Authorization": f"Bearer {wrong_aud_jwt}"},
            with_auth=False,
        )
        self.assertEqual(st, 401)

        expired_jwt = self.oauth._sign_jwt(
            {
                "iss": "https://makerchecker.nickweseman.com",
                "sub": "nick",
                "aud": "https://makerchecker.nickweseman.com/mcp",
                "scope": SCOPE_READ,
                "exp": int(time.time()) - 10,
            }
        )
        st, _ = self._rpc(
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
            headers={"Authorization": f"Bearer {expired_jwt}"},
            with_auth=False,
        )
        self.assertEqual(st, 401)

        # Refresh token rotation + reuse-revokes-family
        rot_form = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "client_id": tok_read["client_id"],
                "refresh_token": tok_read["refresh_token"],
            }
        ).encode("utf-8")
        st, _, rot_body = self._raw_req(
            "POST",
            "/oauth/token",
            rot_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            with_auth=False,
        )
        self.assertEqual(st, 200)
        tok_rotated = json.loads(rot_body.decode("utf-8"))
        self.assertNotEqual(tok_rotated["refresh_token"], tok_read["refresh_token"])

        # Reusing old refresh token revokes the entire family!
        st, _, _ = self._raw_req(
            "POST",
            "/oauth/token",
            rot_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            with_auth=False,
        )
        self.assertEqual(st, 400)
        # Even the rotated access token from that family is now rejected!
        st, _ = self._rpc(
            {"jsonrpc": "2.0", "id": 5, "method": "ping"},
            headers={"Authorization": f"Bearer {tok_rotated['access_token']}"},
            with_auth=False,
        )
        self.assertEqual(st, 401)

        # Full flow with WRITE scope succeeds on write tools, then revoke_all_oauth_grants kills it while bearer still works
        tok_write = self._complete_oauth_flow([SCOPE_READ, SCOPE_WRITE])
        st, resp = self._rpc(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "update_assignment", "arguments": {"mode": "round_robin"}},
            },
            headers={"Authorization": f"Bearer {tok_write['access_token']}"},
            with_auth=False,
        )
        self.assertEqual(st, 200)
        assert isinstance(resp, dict)
        self.assertFalse(resp["result"]["isError"])

        self.oauth.revoke_all_oauth_grants()
        st, _ = self._rpc(
            {"jsonrpc": "2.0", "id": 7, "method": "ping"},
            headers={"Authorization": f"Bearer {tok_write['access_token']}"},
            with_auth=False,
        )
        self.assertEqual(st, 401)
        # Static bearer token still works!
        st, _ = self._rpc({"jsonrpc": "2.0", "id": 8, "method": "ping"})
        self.assertEqual(st, 200)

    def test_protocol_handshake_and_http_methods(self) -> None:
        # GET /mcp -> 405 Method Not Allowed
        status, headers, _ = self._raw_req("GET", "/mcp")
        self.assertEqual(status, 405)
        self.assertIn("POST", headers.get("Allow", ""))

        # DELETE /mcp -> 200 OK
        status, _, _ = self._raw_req("DELETE", "/mcp")
        self.assertEqual(status, 200)

        # Untrusted Origin rejected with 403
        status, _ = self._rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(status, 403)

        # initialize negotiates supported version
        status, resp = self._rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
            headers={"Origin": "http://127.0.0.1:8895"},
        )
        self.assertEqual(status, 200)
        assert isinstance(resp, dict)
        self.assertEqual(resp["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(resp["result"]["serverInfo"]["name"], "makerchecker")
        self.assertIn("tools", resp["result"]["capabilities"])
        self.assertIn("resources", resp["result"]["capabilities"])

        # notifications/initialized -> 202 Accepted with empty body
        status, resp = self._rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(status, 202)
        self.assertIsNone(resp)

        # Invalid JSON -> 400 with JSON-RPC -32700
        status, _, raw = self._raw_req("POST", "/mcp", b"{not-json")
        self.assertEqual(status, 400)
        err = json.loads(raw.decode("utf-8"))
        self.assertEqual(err["error"]["code"], -32700)

        # Unknown method -> -32601
        status, resp = self._rpc({"jsonrpc": "2.0", "id": 2, "method": "no/such/method"})
        self.assertEqual(status, 200)
        assert isinstance(resp, dict)
        self.assertEqual(resp["error"]["code"], -32601)

    def _search(self, **arguments: object) -> dict:
        _, r = self._rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "search_items", "arguments": arguments}})
        assert isinstance(r, dict)
        return r["result"]

    def test_search_items_covers_every_list_best_first(self) -> None:
        st = state.load_state(self.home)
        st["completed"] = [{"repo": "me/app", "number": 7, "title": "Fix login", "merged_at": "2026-12-30T10:00:00Z", "url": "https://github.com/me/app/pull/7", "maker": "claude", "checker": "grok", "checks": "passed"}]
        st["parked"] = {"me/app#8": {"repo": "me/app", "issue_number": 8, "pr_number": None, "reason": "Quota too low for login work", "parked_at": "2026-12-31T10:00:00Z"}}
        st["needs_nick"] = [{"repo": "me/app", "number": 9, "title": "Pick a color", "reason": "needs a choice", "parked_at": "2026-12-31T11:00:00Z"}]
        st["slots"] = {"1": {"repo": "me/app", "pr_number": 10, "title": "Speed up charts", "role": "maker"}}
        state.save_state(st, self.home)
        self.app.gui_detector = lambda: self.fail("search must not start the slow GUI check")

        def found(**arguments: object) -> list[tuple]:
            return [(r["id"], r["status"]) for r in json.loads(self._search(**arguments)["content"][0]["text"])["results"]]

        self.assertEqual(found(query="fix LOGIN"), [("me/app#7", "completed"), ("me/app#8", "parked")])
        self.assertEqual(found(query="color"), [("me/app#9", "needs Nick")])
        self.assertEqual(found(query="charts"), [("me/app#10", "running")])
        self.assertEqual(found(query="nothing-like-this"), [])
        self.assertEqual(len(found(query="me/app", limit=2)), 2)
        logs = json.loads(self._search(query="merged lift_log")["content"][0]["text"])["results"]
        self.assertEqual((logs[0]["type"], logs[0]["title"]), ("log", "pr_merged"))
        row = json.loads(self._search(query="parked")["content"][0]["text"])["results"][0]
        self.assertEqual(row["url"], "https://github.com/me/app/issues/8")
        self.assertTrue(self._search(query="  ")["isError"])

        # Resolved on the dashboard, but the runner has not polled yet
        self.app._resolved_needs_nick["me/app#9"] = "2026-12-31T11:00:00Z"
        self.assertEqual(found(query="color"), [])

    def test_tools_list_and_end_to_end_tool_calls(self) -> None:
        status, resp = self._rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 200)
        assert isinstance(resp, dict)
        tool_names = {t["name"] for t in resp["result"]["tools"]}
        expected = {
            "get_status",
            "get_queue",
            "get_logs",
            "search_items",
            "refresh_quotas",
            "update_assignment",
            "list_github_repos",
            "add_watched_repo",
            "remove_watched_repo",
            "reassign_parked_item",
            "confirm_preexisting_item",
            "authorize_extra_rounds",
            "resolve_needs_nick",
            "create_task_issue",
        }
        self.assertEqual(tool_names, expected)

        def call_tool(name: str, arguments: dict | None = None) -> tuple[bool, dict | str]:
            st_code, r = self._rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments or {}},
                }
            )
            self.assertEqual(st_code, 200)
            assert isinstance(r, dict)
            res = r["result"]
            txt = res["content"][0]["text"]
            if res.get("isError"):
                return True, txt
            return False, json.loads(txt)

        # get_status & get_logs
        is_err, st_data = call_tool("get_status", {"log_lines": 1})
        self.assertFalse(is_err)
        assert isinstance(st_data, dict)
        self.assertEqual(len(st_data["log_tail"]), 1)

        is_err, log_data = call_tool("get_logs", {"event": "pr_merged"})
        self.assertFalse(is_err)
        assert isinstance(log_data, dict)
        self.assertEqual(log_data["count"], 1)
        self.assertEqual(log_data["entries"][0]["event"], "pr_merged")

        # refresh_quotas (active-only)
        is_err, q_data = call_tool("refresh_quotas")
        self.assertFalse(is_err)
        assert isinstance(q_data, dict)
        self.assertIsNotNone(q_data["quotas"]["claude"])
        self.assertIsNotNone(q_data["quotas"]["agy:controlman756@gmail.com"])
        self.assertIsNone(q_data["quotas"]["agy:nick.weseman@gmail.com"])

        # update_assignment: identical rejected as tool error
        is_err, err_msg = call_tool("update_assignment", {"maker": "claude", "checker": "claude"})
        self.assertTrue(is_err)
        self.assertIn("identical", str(err_msg))

        # update_assignment: valid round_robin update
        is_err, cfg_data = call_tool(
            "update_assignment",
            {"maker": "agy:controlman756@gmail.com", "checker": "claude", "mode": "round_robin"},
        )
        self.assertFalse(is_err)
        assert isinstance(cfg_data, dict)
        self.assertEqual(cfg_data["config"]["mode"], "round_robin")

        # create_task_issue fails if repo not watched yet
        is_err, err_msg = call_tool(
            "create_task_issue",
            {
                "repo": "nickweseman/lift_log",
                "title": "Revert test heading",
                "goal": "Restore heading text",
                "acceptance_criteria": ["Heading says Choose a body part"],
            },
        )
        self.assertTrue(is_err)
        self.assertIn("not watched", str(err_msg))

        # add_watched_repo -> then create_task_issue with fast_lane=True
        is_err, add_data = call_tool(
            "add_watched_repo",
            {"repo": "nickweseman/lift_log", "test_command": "npm test"},
        )
        self.assertFalse(is_err)
        assert isinstance(add_data, dict)
        self.assertEqual(add_data["repo"], "nickweseman/lift_log")

        is_err, issue_data = call_tool(
            "create_task_issue",
            {
                "repo": "nickweseman/lift_log",
                "title": "Revert test heading",
                "goal": "Restore heading text on Today screen",
                "acceptance_criteria": ["Heading says 'Choose a body part'", "npm test passes"],
                "fast_lane": True,
            },
        )
        self.assertFalse(is_err)
        assert isinstance(issue_data, dict)
        self.assertEqual(issue_data["title"], "[MC] Revert test heading")
        self.assertEqual(issue_data["labels"], ["needs-maker", "fast-lane"])
        self.assertIn("**A1:**", self.gh.created_issues[0]["body"])
        self.assertIn("**A2:**", self.gh.created_issues[0]["body"])

        # confirm_preexisting_item & reassign_parked_item
        is_err, conf_data = call_tool("confirm_preexisting_item", {"repo": "nickweseman/lift_log", "number": 5})
        self.assertFalse(is_err)
        is_err, reas_data = call_tool("reassign_parked_item", {"key": "nickweseman/lift_log#5"})
        self.assertFalse(is_err)
        saved = config.load_config(self.home)
        self.assertIn(5, saved.watched_repos[0].confirmed_preexisting)
        self.assertIn("nickweseman/lift_log#5", saved.reassign_requests)

        # remove_watched_repo
        is_err, rem_data = call_tool("remove_watched_repo", {"repo": "nickweseman/lift_log"})
        self.assertFalse(is_err)
        assert isinstance(rem_data, dict)
        self.assertEqual(rem_data["watched_repos"], [])

    def test_resources_and_batch_requests(self) -> None:
        status, resp = self._rpc(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "resources/list"},
                {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "makerchecker://config"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            ]
        )
        self.assertEqual(status, 200)
        assert isinstance(resp, list)
        self.assertEqual(len(resp), 2)
        uris = {r["uri"] for r in resp[0]["result"]["resources"]}
        self.assertEqual(uris, {"makerchecker://state", "makerchecker://config", "makerchecker://logs"})
        cfg_json = json.loads(resp[1]["result"]["contents"][0]["text"])
        self.assertIn("maker", cfg_json)


if __name__ == "__main__":
    unittest.main()
