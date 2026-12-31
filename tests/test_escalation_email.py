"""NEEDS-NICK escalation emails. Cloudflare is always mocked: no test sends anything."""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest import mock

from runner import config, notify, state
from runner.github_ops import GitHubClient
from tests.test_slots import A, EngineCase, StatefulGitHub

TOKEN, RECIPIENT = "secret-token", "alerts-to@example.test"
KEY = f"{A}#1"


class LabelTimeGitHub(StatefulGitHub):
    """Also records when `needs-nick` was put on, far enough ahead to be after `enabled_since`."""

    def __init__(self) -> None:
        super().__init__()
        self.nick_at: dict[tuple[str, int], str] = {}

    def add_label(self, repo: str, kind: str, number: int, label: str) -> None:
        with self.lock:
            if label == "needs-nick" and label not in self.labels(repo, number):
                self.clock += 1
                self.nick_at[(repo, number)] = f"2099-01-01T00:00:{self.clock:02d}Z"
            super().add_label(repo, kind, number, label)

    def list_needs_nick(self, repo: str) -> list[dict]:
        return [{"number": n, "kind": it["kind"], "title": it["title"], "url": f"https://example.test/{r}/{n}"}
                for (r, n), it in self.items.items()
                if r == repo and it["state"] == "OPEN" and "needs-nick" in it["labels"]]

    def last_labeled_at(self, repo: str, number: int, label: str) -> str:
        return self.nick_at.get((repo, number), "")

    def get_comments(self, repo: str, kind: str, number: int) -> list[dict]:
        return self._view(repo, number)["comments"]


def ok_response() -> io.BytesIO:
    return io.BytesIO(json.dumps({"success": True, "errors": [], "result": {
        "message_id": "<m1>", "delivered": [RECIPIENT], "queued": [], "permanent_bounces": [],
        "suppressed_recipients": []}}).encode())


def http_error(code: int, api_code: int, message: str) -> urllib.error.HTTPError:
    body = json.dumps({"success": False, "errors": [{"code": api_code, "message": message}]}).encode()
    return urllib.error.HTTPError("https://example.test", code, "x", {}, io.BytesIO(body))


class EmailCase(EngineCase):
    alerts = notify.AlertConfig(token=TOKEN, account_id="acct", to_email=RECIPIENT)

    def setUp(self) -> None:
        super().setUp()
        self.gh = LabelTimeGitHub()
        self.eng = self.make_engine()
        patcher = mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: ok_response())
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)
        self.reply["maker"] = "MAKER_STATUS: NEEDS-NICK"

    def make_engine(self):
        eng = super().make_engine()
        eng.alerts, eng._announce_alerts = self.alerts, True
        return eng

    def restart(self) -> None:
        self.eng.wait_for_slots()
        self.eng = self.make_engine()

    def escalate(self) -> None:
        """Maker session ends in NEEDS-NICK; its email goes out on the following poll."""
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})

    def payload(self, call: int = -1) -> dict:
        return json.loads(self.urlopen.call_args_list[call].args[0].data)

    def record(self) -> dict:
        return state.load_state(self.home)["escalation_emails"]["items"][KEY]


class TestEscalationEmail(EmailCase):
    def test_escalation_sends_once_and_later_polls_send_nothing(self) -> None:
        self.escalate()
        self.tick()
        self.assertEqual(self.urlopen.call_count, 1)
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.cloudflare.com/client/v4/accounts/acct/email/sending/send")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
        sent = self.payload()
        self.assertEqual(set(sent), {"to", "from", "subject", "text"})
        self.assertEqual((sent["to"], sent["from"]), (RECIPIENT, "makerchecker@alerts.nickweseman.com"))
        self.assertEqual(sent["subject"], f"[MC] NEEDS-NICK: {KEY} T1")
        self.assertIn(f"https://example.test/{A}/1", sent["text"])
        self.assertIn("Maker escalated with MAKER_STATUS: NEEDS-NICK", sent["text"])
        self.tick()
        self.tick()
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(self.record()["status"], "sent")

    def test_three_defect_rounds_send_one_email(self) -> None:
        self.reply.update(maker="MAKER_STATUS: READY", checker="VERDICT: DEFECTS")
        self.gh.add(A, 1, "pr", "needs-checker", branch="mc/issue-1", body="Closes #1")
        for _ in range(8):
            self.tick()
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertIn("3-round defect cap", self.payload()["text"])

    def test_label_added_outside_the_runner_sends(self) -> None:
        self.tick()
        self.gh.add(A, 1, "issue")
        self.gh.comment(A, "issue", 1, "Pay for more minutes?\n\nThis is outside the charter because it spends money.")
        self.gh.add_label(A, "issue", 1, "needs-nick")
        self.tick()
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertIn("Pay for more minutes?", self.payload()["text"])
        self.assertIn("Why the orchestrator could not handle it:\nThis is outside the charter", self.payload()["text"])

    def test_restart_with_persisted_marker_sends_nothing(self) -> None:
        self.escalate()
        self.tick()
        self.restart()
        self.tick()
        self.assertEqual(self.urlopen.call_count, 1)

    def test_restart_mid_send_does_not_send_again(self) -> None:
        self.escalate()

        def die(*_a, **_k):
            self.assertEqual(self.record()["status"], "sending")  # on disk before the request
            raise KeyboardInterrupt

        self.urlopen.side_effect = die
        with self.assertRaises(KeyboardInterrupt):
            self.eng.tick()
        self.restart()
        self.tick()
        self.tick()
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(len(self.events("escalation_email_unconfirmed")), 1)

    def test_escalating_again_sends_again(self) -> None:
        self.escalate()
        self.tick()
        self.gh.flip_label(A, "issue", 1, "needs-nick", "needs-maker")
        self.tick()  # the maker escalates again
        self.tick()
        self.assertEqual(self.urlopen.call_count, 2)

    def test_api_failure_keeps_escalation_and_retries_once(self) -> None:
        for error, text in (
            (lambda: http_error(403, 10208, "email.sending.error.email.recipient_plan_restricted"), "HTTP 403: 10208"),
            (lambda: http_error(429, 10004, "email.sending.error.throttled"), "HTTP 429: 10004"),
            (lambda: urllib.error.URLError(f"no route {TOKEN} {RECIPIENT}"), "network error"),
            (lambda: ValueError(f"bad header {TOKEN}"), "ValueError"),
        ):
            with self.subTest(text):
                self.urlopen.reset_mock()
                self.urlopen.side_effect = lambda *a, **k: (_ for _ in ()).throw(error())
                if (A, 1) in self.gh.items:
                    self.gh.flip_label(A, "issue", 1, "needs-nick", "needs-maker")
                    self.tick()
                else:
                    self.escalate()
                for expected in (1, 2, 2, 2):
                    self.tick()
                    self.assertEqual(self.urlopen.call_count, expected)
                self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})
                self.assertIn(text, self.events("escalation_email_failed")[-1]["message"])
        everything = config.get_log_path(self.home).read_text("utf-8") + config.get_state_path(self.home).read_text("utf-8")
        self.assertNotIn(TOKEN, everything)
        self.assertNotIn(RECIPIENT, everything)

    def test_failed_then_retry_succeeds(self) -> None:
        self.escalate()
        self.urlopen.side_effect = [http_error(429, 10004, "throttled"), ok_response()]
        for _ in range(3):
            self.tick()
        self.assertEqual(self.urlopen.call_count, 2)
        self.assertEqual(self.record()["status"], "sent")

    def test_github_failure_does_not_stop_the_poll(self) -> None:
        self.gh.list_needs_nick = mock.Mock(side_effect=RuntimeError("gh down"))
        self.escalate()
        self.tick()
        self.assertEqual(self.eng.state["runner"]["status"], "idle")
        self.urlopen.assert_not_called()

    def test_escalations_from_before_email_was_on_are_skipped(self) -> None:
        self.gh.add(A, 1, "issue", "needs-nick")
        self.gh.nick_at[(A, 1)] = "2020-01-01T00:00:00Z"
        self.eng.state["alerts"]["reminder"] = {"at": "2099-01-01T00:00:00Z"}  # only the reminder may mention it
        self.tick()
        self.tick()
        self.urlopen.assert_not_called()
        self.assertEqual(len(self.events("escalation_email_skipped")), 1)


class TestDisabled(EmailCase):
    alerts = notify.AlertConfig(account_id="acct", to_email=RECIPIENT)

    def test_disabled_sends_nothing_and_says_so_once(self) -> None:
        self.gh.list_needs_nick = mock.Mock(return_value=[])
        self.escalate()
        self.tick()
        self.urlopen.assert_not_called()
        self.assertEqual([e["message"] for e in self.events("escalation_email_config")],
                         ["Escalation email is off (not set: CLOUDFLARE_EMAIL_API_TOKEN)"])


class TestNotify(unittest.TestCase):
    def test_config_from_env(self) -> None:
        env = {"CLOUDFLARE_EMAIL_API_TOKEN": f" {TOKEN}\n", "CLOUDFLARE_ACCOUNT_ID": "acct", "MC_ALERT_TO_EMAIL": RECIPIENT}
        cfg = notify.take_config_from_env(env)
        self.assertEqual((cfg.token, cfg.from_email, cfg.disabled_reason), (TOKEN, notify.DEFAULT_FROM, ""))
        self.assertNotIn("CLOUDFLARE_EMAIL_API_TOKEN", env)  # agent sessions must not inherit it
        self.assertNotIn(TOKEN, repr(cfg))
        for name in ("CLOUDFLARE_ACCOUNT_ID", "MC_ALERT_TO_EMAIL"):
            partial = {"CLOUDFLARE_EMAIL_API_TOKEN": TOKEN, **env}
            del partial[name]
            self.assertIn(name, notify.take_config_from_env(partial).disabled_reason)
        off = {**env, "CLOUDFLARE_EMAIL_API_TOKEN": TOKEN, "MC_ALERT_EMAIL_ENABLED": "Off"}
        self.assertIn("off", notify.take_config_from_env(off).disabled_reason)
        self.assertTrue(notify.take_config_from_env({}).disabled_reason)

    def test_subject_is_one_short_line(self) -> None:
        subject = notify.build_subject(A, 1, "Hi\r\nBcc: x@example.test\u2028" + "y" * 500)
        self.assertTrue(subject.startswith(f"[MC] NEEDS-NICK: {A}#1 Hi Bcc: x@example.test y"))
        self.assertTrue(subject.isprintable())
        self.assertLess(len(subject), 130)

    def test_body_puts_the_question_after_the_runner_notice(self) -> None:
        body = notify.build_body(A, 1, "URL", [{"body": "Old"}, {"body": "Runner paused"}, {"body": "Which one?"},
                                               {"body": "Runner escalation: x"}])
        self.assertLess(body.index("Runner escalation: x"), body.index("Which one?"))
        self.assertNotIn("Old", body)
        self.assertNotIn("Runner paused", body)
        self.assertIn("No comment explains", notify.build_body(A, 1, "URL", []))
        within = notify.build_body(A, 1, "URL", [{"body": "Decided within Nick's charter"}])
        self.assertNotIn("could not handle", within)

    def test_bounce_counts_as_failure(self) -> None:
        raw = json.dumps({"success": True, "result": {"message_id": "<m>", "permanent_bounces": [RECIPIENT]}}).encode()
        with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(raw)):
            with self.assertRaises(notify.EmailError):
                notify.send_email(TestEscalationEmail.alerts, "s", "t")

    def test_last_labeled_at_reads_every_page(self) -> None:
        def event(at: str) -> dict:
            return {"event": "labeled", "label": {"name": "needs-nick"}, "created_at": at}

        pages = [[event("2026-01-01T00:00:00Z")] * 100, [event("2026-02-01T00:00:00Z")]]
        gh = GitHubClient()
        with mock.patch.object(gh, "_run", side_effect=[json.dumps(p) for p in pages]):
            self.assertEqual(gh.last_labeled_at(A, 1, "needs-nick"), "2026-02-01T00:00:00Z")


del EmailCase, EngineCase  # base classes: keep unittest from collecting them here

if __name__ == "__main__":
    unittest.main()
