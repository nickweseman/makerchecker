"""Items must not get stuck, get lost, or reach Nick for something an agent can settle."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock

from runner import adapters, config, github_ops, loop, notify, quota, upkeep
from runner.github_ops import GitHubClient

from .test_slots import A, AGY1, AGY2, B, SHA, EngineCase, job_json, run_json

OLD = "2026-12-01T00:00:00Z"
KEY = f"{A}#1"
OFFLINE = RuntimeError("gh pr edit failed (1): error connecting to api.github.com")
ANSWER = "ANSWER: SPEC.md says metric units.\nTOUCHES: none\nTRIAGE: MAKER"
FOR_NICK = (
    "ANSWER: The plan costs money.\nTOUCHES: spending\nQUESTION: Pay for the bigger plan?\n"
    "OPTION: Stay on the free plan\nOPTION: Pay for it\nTRIAGE: NICK"
)


def check(name: str, conclusion: str | None = "success", run_id: int = 0) -> dict:
    return {"id": 500 + run_id, "name": name, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
            "html_url": f"https://github.com/o/alpha/actions/runs/{run_id}/job/5", "app": {"slug": "github-actions", "name": "x"}}


class UpkeepCase(EngineCase):
    def item(self, label: str = "needs-checker") -> None:
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 2, "pr", label, branch="mc/issue-1", body="Closes #1")

    def fail_once(self, method: str, exc: Exception = OFFLINE) -> None:
        real = getattr(self.gh, method)
        calls = [0]

        def flaky(*a, **k):
            calls[0] += 1
            if calls[0] == 1:
                raise exc
            return real(*a, **k)

        setattr(self.gh, method, flaky)

    def audit_now(self) -> None:
        self.eng.state.setdefault("audit", {})["at"] = OLD
        self.tick()

    def attention(self) -> list[tuple[int, str]]:
        return [(a["number"], a["problem"]) for a in self.eng.state["attention"]]


class TestRetries(UpkeepCase):
    def session_fails(self, error: str = "usage limit reached", timed_out: bool = False) -> None:
        real = self.agent

        def run(agent, role, prompt, cwd, timeout, on_pid):
            real(agent, role, prompt, cwd, timeout, on_pid)
            return adapters.AgentRunResult(False, agent, role, "", 1, timed_out=timed_out, error=error)

        self.eng.agent_runner = run

    def test_failed_session_moves_to_another_account_and_continues_the_work(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.session_fails()
        self.tick()
        self.assertEqual(self.gh.labels(A, 1), {"needs-maker"})
        self.eng.agent_runner = self.agent
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.tick()
        first, second = self.sessions[0][0], self.sessions[1][0]
        self.assertEqual(first, "claude")
        self.assertNotIn(second, ("claude", AGY1))
        self.assertTrue(self.prepare_maker_worktree.call_args.kwargs["keep_work"])
        self.assertIn("### Previous Session", self.prompts[1])
        self.assertIn("usage limit reached", self.prompts[1])
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertFalse(self.eng.state["item_history"][KEY]["resume_work"])

    def test_timeout_keeps_the_account(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.session_fails("maker session timed out after 3600s", timed_out=True)
        self.tick()
        self.tick()
        self.assertEqual([s[0] for s in self.sessions], ["claude", "claude"])

    def test_third_failure_escalates_after_a_wait(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.session_fails()
        self.tick()
        self.tick()
        st = self.tick()  # still waiting before the last try
        self.assertEqual(len(self.sessions), 2)
        self.assertIn("next try at", st["queue"][0]["waiting_reason"])
        self.no_retry_wait()
        self.tick()
        self.assertEqual(len(self.sessions), 3)
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})

    def test_checker_without_a_verdict_is_retried_on_another_account(self) -> None:
        self.item()
        self.reply["checker"] = "looks good"
        self.tick()
        self.reply["checker"] = "VERDICT: APPROVED"
        self.tick()
        self.assertEqual(self.sessions[0][0], AGY1)
        self.assertNotEqual(self.sessions[1][0], AGY1)
        self.assertEqual(self.gh.labels(A, 2), {"approved"})

    def test_ready_without_a_pr_is_retried(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        self.assertEqual(self.gh.labels(A, 1), {"needs-maker"})
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.tick()
        self.assertIn("no open PR", self.prompts[1])
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})

    def test_failed_fast_lane_tests_go_back_to_the_maker(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker", "fast-lane")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        with (
            mock.patch.object(loop.git_ops, "detect_test_command", return_value="npm test"),
            mock.patch.object(loop.git_ops, "run_test_command", side_effect=[(False, "1 failing: units"), (True, "")]),
        ):
            self.tick()
            self.assertEqual(self.gh.labels(A, 1), {"needs-maker", "fast-lane"})
            self.tick()
        self.assertIn("1 failing: units", self.prompts[1])
        self.assertEqual(self.gh.labels(A, 2), {"approved"})


class TestSavedResults(UpkeepCase):
    def test_maker_result_survives_a_lost_connection(self) -> None:
        for broken in ("add_label", "remove_label", "find_open_pr_for_branch"):
            with self.subTest(broken):
                self.setUp()
                self.gh.add(A, 1, "issue", "needs-maker")
                self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
                if broken == "find_open_pr_for_branch":
                    self.eng.agent_runner = lambda *a: (self.fail_once(broken), self.agent(*a))[1]
                else:
                    self.fail_once(broken)
                self.tick()
                self.assertEqual(len(self.sessions), 1)
                self.tick()
                makers = [s for s in self.sessions if s[1] == "maker"]
                self.assertEqual(len(makers), 1)  # the finished work was not repeated
                self.assertNotIn("needs-maker", self.gh.labels(A, 1))
                self.assertTrue({"needs-checker", "approved"} & self.gh.labels(A, 2))
                self.assertFalse(self.eng.state["item_history"][KEY].get("saved_result"))
                self.assertFalse(self.eng.state["item_history"][KEY].get("interruptions"))

    def test_checker_verdict_survives_and_counts_once(self) -> None:
        self.item()
        self.reply["checker"] = "Bug in A1\nVERDICT: DEFECTS"
        self.fail_once("flip_label")
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.hold_roles[(A, "maker")] = mock.Mock(wait=lambda s: None, is_set=lambda: True, set=lambda: None)
        self.eng.agent_runner = mock.Mock(side_effect=AssertionError("must not start a session"))
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"needs-maker"})
        self.assertEqual(self.eng.state["item_history"][KEY]["verdicts_count"], 1)

    def test_batch_verdict_survives(self) -> None:
        self.item()
        self.gh.add(A, 3, "issue")
        self.gh.add(A, 4, "pr", "needs-checker", branch="mc/issue-3", body="Closes #3")
        self.reply["checker"] = "PR #2 VERDICT: APPROVED\nPR #4 VERDICT: APPROVED"
        self.fail_once("flip_label")
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertEqual(self.gh.labels(A, 4), {"approved"})
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.assertEqual(len(self.sessions), 1)

    def test_result_that_can_never_be_applied_does_not_loop_forever(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.gh.add_label = mock.Mock(side_effect=RuntimeError("HTTP 422"))
        for _ in range(upkeep.MAX_APPLY_TRIES):
            self.tick()
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.eng.state["item_history"][KEY]["interruptions"], 1)


class TestSecondOpinion(UpkeepCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(second_opinion=True)
        self.reply["maker"] = "Which units?\nMAKER_STATUS: NEEDS-NICK"
        self.reply["triage"] = ANSWER

    def test_answered_from_the_repo_without_nick(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()  # maker escalates
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})
        st = self.tick()  # second opinion
        self.assertEqual(self.sessions[1][1], "triage")
        self.assertNotEqual(self.sessions[1][0], self.sessions[0][0])
        self.assertIn("Which units?", self.prompts[1])
        self.assertEqual(self.gh.labels(A, 1), {"needs-maker"})
        self.assertEqual(st["item_history"][KEY]["guidance"], "SPEC.md says metric units.")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.reply["maker"] = "MAKER_STATUS: READY"
        self.tick()
        self.assertIn("SPEC.md says metric units.", self.prompts[2])
        self.assertTrue(all("@" not in c[2] for c in self.gh.comments))

    def test_real_decision_reaches_nick_as_one_question(self) -> None:
        self.reply["triage"] = FOR_NICK
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        st = self.tick()
        self.assertTrue(st["needs_nick"][0]["second_opinion"])
        st = self.tick()
        entry = st["needs_nick"][0]
        self.assertEqual((entry["question"], entry["reason"]), ("Pay for the bigger plan?",) * 2)
        self.assertEqual(entry["options"], ["Stay on the free plan", "Pay for it"])
        self.assertFalse(entry["second_opinion"])
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})
        self.assertIn("1. Stay on the free plan (recommended)", self.gh.comments[-1][2])
        self.assertEqual(len(self.sessions), 2)

    def test_label_put_on_by_a_person_is_left_alone(self) -> None:
        self.gh.add(A, 1, "issue", "needs-nick")
        self.tick()
        self.tick()
        self.assertEqual(self.sessions, [])

    def test_only_two_opinions_per_item(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        for _ in range(8):
            self.tick()
        self.assertEqual([s[1] for s in self.sessions], ["maker", "triage"] * 2 + ["maker"])
        self.assertEqual(self.gh.labels(A, 1), {"needs-nick"})
        self.assertFalse(self.eng.state["needs_nick"][0]["second_opinion"])

    def test_round_cap_answered_by_checker_gets_another_review(self) -> None:
        self.item()
        self.eng.state["item_history"][KEY] = {"verdicts_count": 2}
        self.reply["checker"] = "A2 is wrong\nVERDICT: DEFECTS"
        self.reply["triage"] = ANSWER.replace("MAKER", "CHECKER")
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"needs-nick"})
        self.tick()
        self.assertIn("A2 is wrong", self.prompts[1])
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertEqual(self.eng.state["item_history"][KEY]["verdicts_count"], 2)

    def test_dealt_with_meanwhile(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        self.gh.flip_label(A, "issue", 1, "needs-nick", "needs-checker")
        self.tick()
        self.assertNotIn("triage", [s[1] for s in self.sessions])

    def test_answer_in_a_code_block_is_used(self) -> None:
        # lift_log_native PR 27, 2026-12-31: TRIAGE.md shows the final lines in a code block, so Grok wrote them in one
        self.reply["triage"] = f"Both defects are real.\n\n```text\n{ANSWER}\n```\n"
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        st = self.tick()
        self.assertEqual(self.gh.labels(A, 1), {"needs-maker"})
        self.assertEqual(st["item_history"][KEY]["guidance"], "SPEC.md says metric units.")

    def test_final_line_parsers_skip_only_a_closing_fence(self) -> None:
        for fence in ("```", "~~~"):
            self.assertEqual(adapters.parse_verdict(f"{fence}\nVERDICT: DEFECTS\n{fence}\n"), "DEFECTS")
            self.assertEqual(adapters.parse_maker_status(f"{fence}text\nMAKER_STATUS: READY\n{fence}"), "READY")
        self.assertIsNone(adapters.parse_verdict("VERDICT: APPROVED\nbut A2 fails"))
        self.assertIsNone(adapters.parse_verdict("```\nVERDICT: APPROVED\n```\nbut A2 fails"))
        self.assertIsNone(adapters.parse_verdict("```"))

    def test_second_try_uses_another_account_and_the_unusable_answer_is_logged(self) -> None:
        self.reply["triage"] = "no idea"
        self.gh.add(A, 1, "issue", "needs-maker")
        for _ in range(3):
            self.tick()
        maker, first, second = (s[0] for s in self.sessions)
        self.assertEqual(len({maker, first, second}), 3)
        failed = self.events("second_opinion_failed")
        self.assertEqual([(e["data"]["agent"], e["data"]["response_tail"]) for e in failed],
                         [(first, "no idea"), (second, "no idea")])

    def test_second_try_repeats_the_account_when_no_other_is_free(self) -> None:
        self.write_config(second_opinion=True, maker="claude", checker=AGY1, agent_pool=["claude", AGY1])
        self.reply["triage"] = "no idea"
        self.gh.add(A, 1, "issue", "needs-maker")
        for _ in range(3):
            self.tick()
        self.assertEqual([s[0] for s in self.sessions], ["claude", AGY1, AGY1])

    def test_unusable_opinion_is_tried_twice_then_goes_to_nick(self) -> None:
        self.reply["triage"] = "no idea"
        self.gh.add(A, 1, "issue", "needs-maker")
        for _ in range(5):
            self.tick()
        self.assertEqual([s[1] for s in self.sessions], ["maker", "triage", "triage"])
        self.assertFalse(self.eng.state["needs_nick"][0]["second_opinion"])

    def test_no_free_account_does_not_hide_it_for_long(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        for a in config.VALID_AGENTS:
            self.low[a] = quota.QuotaCheckResult(a, False, reset_time="2099-01-01T00:00:00Z")
        self.eng.state["last_seen_quotas"] = {}
        self.assertTrue(self.tick()["needs_nick"][0]["second_opinion"])
        self.eng.state["item_history"][KEY]["triage"]["at"] = OLD
        self.assertFalse(self.tick()["needs_nick"][0]["second_opinion"])

    def test_parser_sends_anything_sensitive_or_unclear_to_nick(self) -> None:
        self.assertIsNone(adapters.parse_triage("I think MAKER"))
        self.assertEqual(adapters.parse_triage(ANSWER)["decision"], "MAKER")
        for text in (ANSWER.replace("none", "spending"), ANSWER.replace("TOUCHES: none\n", ""),
                     ANSWER.replace("SPEC.md says metric units.", "")):
            self.assertEqual(adapters.parse_triage(text)["decision"], "NICK")


class TestAudit(UpkeepCase):
    def test_pr_without_a_label_is_put_back_on_the_second_look(self) -> None:
        self.item("needs-checker")
        self.gh.items[(A, 2)]["labels"] = set()
        self.tick()
        self.assertEqual(self.gh.labels(A, 2), set())  # a label may be moving right now
        self.audit_now()
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.gh.items[(A, 2)]["labels"] = set()  # someone removed it again: list it, do not fight
        self.audit_now()
        self.audit_now()
        self.assertEqual(self.attention(), [(2, "no_label")])

    def test_lost_issue_is_put_back_only_if_it_was_started(self) -> None:
        self.gh.add(A, 1, "issue")
        self.gh.add(A, 5, "issue")
        self.gh.add(A, 6, "issue")
        self.gh.items[(A, 5)]["title"] = "[MC] never labeled"
        self.eng.state["item_history"][KEY] = {"locked_assignment": {"maker": "claude", "checker": AGY1}}
        self.audit_now()
        self.held(A)
        self.audit_now()
        self.assertEqual(self.gh.labels(A, 1), {"needs-maker"})
        self.assertEqual(self.gh.labels(A, 5), set())
        self.assertEqual(self.attention(), [(5, "no_label")])  # 6 is not a maker-checker issue

    def test_pr_whose_issue_was_closed_is_listed(self) -> None:
        self.item()
        self.gh.items[(A, 2)]["labels"] = set()
        self.gh.items[(A, 1)]["state"] = "CLOSED"
        self.audit_now()
        self.audit_now()
        self.assertEqual(self.attention(), [(2, "issue_closed")])
        self.assertEqual(self.gh.labels(A, 2), set())
        self.gh.items[(A, 2)]["state"] = "CLOSED"
        self.audit_now()
        self.assertEqual(self.attention(), [])

    def test_two_labels_keep_the_safer_one(self) -> None:
        self.item("needs-checker")
        self.gh.items[(A, 2)]["labels"] = {"approved", "needs-nick"}
        self.audit_now()
        self.audit_now()
        self.assertEqual(self.gh.labels(A, 2), {"needs-nick"})
        self.assertEqual(self.gh.merged, [])

    def test_normal_items_and_other_peoples_prs_are_not_touched(self) -> None:
        self.gh.add(A, 1, "issue", "needs-nick")
        self.gh.add(A, 2, "pr", branch="mc/issue-1", body="Closes #1")
        self.gh.add(B, 7, "pr", branch="dependabot/x", body="bump")
        self.audit_now()
        self.audit_now()
        self.assertEqual((self.attention(), self.gh.labels(A, 2), self.gh.labels(B, 7)), ([], set(), set()))

    def test_stalled_item_is_listed_with_the_reason(self) -> None:
        self.item("approved")
        self.eng.state["item_history"][KEY] = {"approved_sha": SHA}
        self.gh.checks = [check("build", None)]
        self.gh.last_labeled_at = lambda *a: OLD
        self.tick()
        self.audit_now()
        (entry,) = self.eng.state["attention"]
        self.assertEqual((entry["problem"], entry["since"]), ("stalled", OLD))
        self.assertIn("Waiting for CI", entry["text"])

    def test_parked_is_listed_and_never_worked_on(self) -> None:
        self.item("parked")
        self.audit_now()
        self.audit_now()
        self.assertEqual((self.attention(), self.sessions), ([(2, "set_aside")], []))

    def test_ci_blocked_is_found_without_state_and_retried(self) -> None:
        self.item("ci-blocked")
        self.eng.state["item_history"][KEY] = {"verdicts_count": 3}
        self.gh.runs[12] = run_json(12, conclusion="cancelled")
        self.gh.jobs[12] = [job_json(5, "build", "cancelled")]
        self.gh.annotations[5] = ["The job was not acquired by Runner of type hosted even after multiple attempts"]
        self.gh.checks = [check("build", "cancelled", 12)]
        self.audit_now()
        self.assertEqual(self.eng.state["queue"], [])
        self.tick()
        self.assertEqual(self.eng.state["queue"][0]["action_label"], "ci-blocked")
        self.assertEqual(self.gh.reruns, [])
        self.eng.state["item_history"][KEY]["ci_blocked_tried_at"] = OLD
        self.audit_now()
        self.assertEqual((self.gh.reruns, self.gh.labels(A, 2)), ([12], {"ci-blocked"}))
        self.gh.checks = [check("build")]
        self.eng.state["item_history"][KEY]["ci_blocked_tried_at"] = OLD
        self.audit_now()
        self.assertEqual(self.gh.labels(A, 2), {"needs-checker"})
        self.assertEqual(self.eng.state["item_history"][KEY]["verdicts_count"], 2)

    def test_refused_merge_is_escalated_but_no_internet_is_not(self) -> None:
        self.item("approved")
        self.eng.state["item_history"][KEY] = {"approved_sha": SHA}
        self.gh.squash_merge = mock.Mock(side_effect=OFFLINE)
        for _ in range(7):
            self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"approved"})
        self.gh.squash_merge.side_effect = RuntimeError("blocked by branch protection")
        for _ in range(upkeep.MAX_MERGE_FAILURES):
            self.tick()
        self.assertEqual(self.gh.labels(A, 2), {"needs-nick"})


class TestAfterMerge(UpkeepCase):
    def completed(self) -> list[tuple]:
        return [(c["number"], c["title"], c["checks"], c["maker"], c["checker"]) for c in self.eng.state["completed"]]

    def test_merged_item_is_listed_as_completed_with_its_checks(self) -> None:
        self.merge(locked_assignment={"maker": "grok", "checker": "claude"})
        self.assertEqual(self.completed(), [(2, "T2", "watching", "grok", "claude")])
        self.by_sha["m" * 40] = [check("build")]
        self.tick()
        self.assertEqual(self.completed(), [(2, "T2", "verified", "grok", "claude")])

    def test_fast_lane_item_names_no_checker(self) -> None:
        self.merge(is_fast_lane=True, locked_assignment={"maker": "grok", "checker": "claude"})
        self.assertEqual(self.completed(), [(2, "T2", "watching", "grok", None)])

    def test_completed_list_starts_from_the_log_once_and_stays_short(self) -> None:
        for n in range(100, 126):
            self.gh.add(A, n, "pr")
            self.gh.items[(A, n)]["state"] = "MERGED"
            self.eng._log(self.eng.state, "auto_merge", f"Squash-merging approved PR {A}#{n}")
        self.gh.items[(A, 125)]["state"] = "OPEN"  # logged, but GitHub refused the merge
        path = config.get_log_path(self.home)
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for i, line in enumerate(lines):
            line["ts"] = f"2026-12-30T00:00:{i:02d}Z"
        path.write_text("not json\n" + "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
        self.eng._log(self.eng.state, "merge_verified", f"{A}#124: checks passed (x: y)")

        real, self.gh.get_pr = self.gh.get_pr, mock.Mock(side_effect=RuntimeError("error connecting to api.github.com"))
        self.eng._fill_completed(self.eng.state)
        self.assertIsNone(self.eng.state["completed"])  # offline: tried again
        self.gh.get_pr = real
        self.eng._fill_completed(self.eng.state)
        self.assertEqual([c[0] for c in self.completed()], list(range(124, 104, -1)))
        self.assertEqual([c[2] for c in self.completed()][:2], ["verified", ""])

        self.merge()
        self.assertEqual([c[0] for c in self.completed()], [2, *range(124, 105, -1)])

    def merge(self, **hist) -> None:
        self.item("approved")
        self.eng.state["item_history"][KEY] = {"approved_sha": SHA, **hist}
        self.gh.merge_commit = lambda repo, n: "m" * 40
        self.gh.get_branch_sha = lambda repo, branch: self.head
        self.by_sha = {SHA: [check("build")]}
        self.gh.list_check_runs = lambda repo, sha: self.by_sha.get(sha, [])
        self.head = "p" * 40
        self.tick()
        self.assertEqual(self.gh.merged, [(A, 2)])
        self.head = "m" * 40

    def test_green_default_branch_ends_the_watch(self) -> None:
        self.merge()
        self.by_sha["m" * 40] = [check("build", None)]
        self.assertEqual(len(self.tick()["merged"]), 1)
        self.by_sha["m" * 40] = [check("build")]
        self.assertEqual(self.tick()["merged"], {})
        self.assertEqual(len(self.events("merge_verified")), 1)

    def test_failure_is_listed_until_the_branch_recovers(self) -> None:
        self.merge()
        self.gh.runs[12] = run_json(12, conclusion="failure")
        self.gh.jobs[12] = [job_json(5, "build", "failure", [("Compile", "failure")])]
        self.by_sha["m" * 40] = [check("build", "failure", 12)]
        self.tick()
        self.assertEqual(self.attention(), [(2, "after_merge")])
        self.head = "n" * 40
        self.by_sha[self.head] = [check("build")]
        self.eng.state["merged"][f"{A}#2"]["checked_at"] = OLD
        self.tick()
        self.assertEqual(self.attention(), [])

    def test_failure_from_before_the_merge_is_not_blamed_on_it(self) -> None:
        self.merge()
        self.gh.runs[12] = run_json(12, conclusion="failure")
        self.gh.jobs[12] = [job_json(5, "build", "failure", [("Compile", "failure")])]
        self.by_sha["m" * 40] = self.by_sha["p" * 40] = [check("build", "failure", 12)]
        self.assertEqual(self.tick()["merged"], {})
        self.assertEqual(self.attention(), [])

    def test_cancelled_run_is_rerun_or_followed_to_the_newer_commit(self) -> None:
        self.merge()
        self.gh.runs[12] = run_json(12, conclusion="cancelled")
        self.gh.jobs[12] = [job_json(5, "build", "cancelled", [("Compile", "cancelled")])]
        self.by_sha["m" * 40] = [check("build", "cancelled", 12)]
        self.tick()
        self.assertEqual(self.gh.reruns, [12])
        self.head = "n" * 40
        self.by_sha[self.head] = [check("build")]
        self.tick()
        self.assertEqual(self.tick()["merged"], {})


class TestAlerts(UpkeepCase):
    def setUp(self) -> None:
        super().setUp()
        self.eng.alerts = notify.AlertConfig(token="t", account_id="a", to_email="x@example.test")
        self.sent: list[tuple[str, str]] = []
        patches = (
            mock.patch.object(upkeep.notify, "send_email", side_effect=lambda c, s, t: self.sent.append((s, t)) or "id"),
            mock.patch.object(upkeep, "REMINDER_FROM_HOUR", 0),
        )
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_one_reminder_a_day_for_old_items_only(self) -> None:
        self.gh.add(A, 1, "issue", "needs-nick")
        self.eng.state["escalation_emails"] = {"enabled_since": "2099-01-01T00:00:00Z"}
        self.tick()
        self.assertEqual(self.sent, [])
        self.gh.last_labeled_at = lambda *a: OLD
        self.tick()
        self.tick()
        self.assertEqual([s for s, _ in self.sent], ["[MC] 1 waiting for more than a day"])
        self.eng.state["alerts"]["reminder"]["at"] = OLD
        self.tick()
        self.assertEqual(len(self.sent), 2)

    def test_failed_merge_is_emailed_once(self) -> None:
        self.eng.state["merged"][f"{A}#2"] = {
            "repo": A, "number": 2, "title": "T", "url": "u", "status": "failed", "detail": "build (failure)", "sha": SHA,
            "failed_at": config.utc_now_iso(), "checked_at": config.utc_now_iso(), "merged_at": config.utc_now_iso(),
            "artifact_only": False,
        }
        self.tick()
        self.tick()
        self.assertEqual([s for s, _ in self.sent], [f"[MC] Check after merge: {A}#2"])

    def test_escalation_email_waits_for_the_second_opinion(self) -> None:
        self.write_config(second_opinion=True)
        self.reply.update(maker="MAKER_STATUS: NEEDS-NICK", triage=FOR_NICK)
        self.gh.last_labeled_at = lambda *a: "2099-01-01T00:00:00Z"
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        self.tick()
        self.assertEqual(self.sent, [])
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Pay for the bigger plan?", self.sent[0][1])


class TestFinishFirst(UpkeepCase):
    def test_new_issue_waits_for_the_open_pr_in_its_repo(self) -> None:
        self.gh.add(A, 1, "issue", "needs-maker")
        self.gh.add(A, 5, "issue")
        self.gh.add(A, 6, "pr", "needs-maker", branch="mc/issue-5", body="Closes #5")
        self.gh.add(B, 7, "issue", "needs-maker")
        self.held_role(A, "maker")
        st = self.tick()
        self.assertEqual({(e["repo"], e["issue_number"]) for e in st["slots"].values() if e["role"] == "maker"}, {(A, 5)})
        self.assertIn(("claude", "maker", B), self.sessions)  # other repos go on
        self.hold_roles[(A, "maker")].set()
        self.reply["maker"] = "MAKER_STATUS: READY"
        self.settle()
        self.held_role(A, "checker")
        st = self.tick()
        reason = next(q["waiting_reason"] for q in st["queue"] if q["number"] == 1)
        self.assertEqual(reason, "Finishing open work in this repo first: #5")

    def test_items_held_for_nick_or_ci_do_not_block_new_work(self) -> None:
        for n, label in ((6, "needs-nick"), (8, "ci-blocked"), (9, "parked")):
            self.gh.add(A, n, "pr", label, branch=f"mc/issue-{n + 20}", body=f"Closes #{n + 20}")
            self.gh.add(A, n + 20, "issue")
        self.gh.add(A, 1, "issue", "needs-maker")
        self.tick()
        self.assertEqual(self.sessions, [("claude", "maker", A)])

    def test_fast_lane_does_not_wait(self) -> None:
        self.item("needs-checker")
        self.gh.add(A, 5, "issue", "needs-maker", "fast-lane")
        self.held(A)
        st = self.tick()
        self.assertIn(5, [e["issue_number"] for e in st["slots"].values()])


class TestConnectionRetries(unittest.TestCase):
    def run_with(self, args: list[str], *outcomes) -> tuple[int, Exception | None]:
        def answer(out):
            if isinstance(out, Exception):
                return out
            return subprocess.CompletedProcess([], 1 if out else 0, "", out)

        gh = GitHubClient()
        with (
            mock.patch.object(github_ops.subprocess, "run", side_effect=[answer(o) for o in outcomes]) as run,
            mock.patch.object(github_ops.time, "sleep"),
        ):
            try:
                gh._run(args)
            except Exception as exc:
                return run.call_count, exc
            return run.call_count, None

    def test_what_is_repeated(self) -> None:
        offline = "error connecting to api.github.com"
        self.assertEqual(self.run_with(["issue", "comment", "1"], offline, offline, ""), (3, None))
        self.assertEqual(self.run_with(["pr", "edit", "1"], "HTTP 502", ""), (2, None))
        self.assertEqual(self.run_with(["pr", "view", "1"], subprocess.TimeoutExpired("gh", 30), ""), (2, None))
        # The comment may have arrived, so it is not sent twice
        self.assertEqual(self.run_with(["issue", "comment", "1"], "HTTP 502")[0], 1)
        self.assertEqual(self.run_with(["pr", "edit", "1"], "HTTP 404")[0], 1)
        self.assertEqual(self.run_with(["pr", "merge", "1"], *[offline] * 4)[0], 4)


if __name__ == "__main__":
    unittest.main()
