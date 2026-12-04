"""Tests for PR reading: summarize() over GraphQL objects, poll_pr() over a scripted gh and check_once()."""

from __future__ import annotations

import json
import unittest

from fakes import HEAD_A, HEAD_B, NO_PR, PR7, FakeClock, FakeGh, check_run, make_pr, status_context
import helpers  # noqa: F401  (puts the scripts dir on sys.path)
from prstate import (
    QUERY,
    GhError,
    branch_head,
    check_once,
    dequeue_pr,
    dequeue_pr_reason,
    enqueue_pr,
    merge_queue_method,
    poll_pr,
    summarize,
)


class ReasonTests(unittest.TestCase):
    def test_reasons(self):
        cases = [
            ("clean", make_pr(), ""),
            ("has hooks", make_pr(merge="HAS_HOOKS"), ""),
            ("draft", make_pr(draft=True), " draft"),
            ("blocked", make_pr(merge="BLOCKED"), " merge=BLOCKED"),
            ("behind", make_pr(merge="BEHIND"), " merge=BEHIND"),
            ("no checks", make_pr(checks=[]), " no-checks"),
            ("check run in progress", make_pr(checks=[check_run("IN_PROGRESS", None)]), " checks-running=1"),
            ("check run queued", make_pr(checks=[check_run("QUEUED", None), check_run()]), " checks-running=1"),
            ("status context pending", make_pr(checks=[status_context("PENDING")]), " checks-running=1"),
            ("status context expected", make_pr(checks=[status_context("EXPECTED")]), " checks-running=1"),
            ("check run failure", make_pr(checks=[check_run(conclusion="FAILURE")]), " checks-failed=1"),
            ("status context failure", make_pr(checks=[status_context("FAILURE")]), " checks-failed=1"),
            ("status context error", make_pr(checks=[status_context("ERROR")]), " checks-failed=1"),
            ("check run neutral passes", make_pr(checks=[check_run(conclusion="NEUTRAL")]), ""),
            ("check run skipped passes", make_pr(checks=[check_run(conclusion="SKIPPED")]), ""),
            ("status context success passes", make_pr(checks=[status_context("SUCCESS")]), ""),
            (
                "mixed counts",
                make_pr(checks=[check_run("IN_PROGRESS", None), check_run(conclusion="FAILURE"), check_run()]),
                " checks-running=1 checks-failed=1",
            ),
            ("unresolved threads", make_pr(threads=[False, True, False]), " unresolved-threads=2"),
            ("resolved threads", make_pr(threads=[True, True]), ""),
            ("over 100 threads", make_pr(total_threads=150), " over-100-threads"),
            (
                "everything at once",
                make_pr(
                    draft=True,
                    merge="DIRTY",
                    checks=[check_run("IN_PROGRESS", None)],
                    threads=[False],
                    total_threads=101,
                ),
                " draft merge=DIRTY checks-running=1 unresolved-threads=1 over-100-threads",
            ),
        ]
        for label, pr, expected in cases:
            with self.subTest(label):
                self.assertEqual(summarize(pr).reasons(), expected)

    def test_missing_rollup_means_no_checks(self):
        pr = make_pr()
        pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
        self.assertEqual(summarize(pr).reasons(), " no-checks")
        pr["commits"]["nodes"] = []
        self.assertEqual(summarize(pr).reasons(), " no-checks")

    def test_summary_carries_head_and_state(self):
        summary = summarize(make_pr(state="MERGED", head=HEAD_B))
        self.assertEqual((summary.state, summary.head), ("MERGED", HEAD_B))

    def test_summary_carries_the_base_and_it_is_no_reason(self):
        self.assertIn("baseRefName", QUERY)
        summary = summarize(make_pr(base="integration/x"))
        self.assertEqual(summary.base, "integration/x")
        self.assertEqual(summary.reasons(), "")
        self.assertNotEqual(summary, summarize(make_pr()))

    def test_equal_summaries_compare_equal(self):
        self.assertEqual(summarize(make_pr()), summarize(make_pr()))
        self.assertNotEqual(summarize(make_pr()), summarize(make_pr(head=HEAD_B)))

    def test_conflict_property(self):
        self.assertTrue(summarize(make_pr(merge="DIRTY")).conflict)
        self.assertTrue(summarize(make_pr(merge="CONFLICTING")).conflict)
        self.assertFalse(summarize(make_pr(merge="BEHIND")).conflict)


class PollPrTests(unittest.TestCase):
    def poll(self, answer):
        return poll_pr("owner/repo", 7, FakeGh([PR7], [answer]))

    def test_empty_output_is_a_failure(self):
        with self.assertRaises(GhError):
            self.poll("")

    def test_unparseable_output_is_a_failure(self):
        with self.assertRaises(GhError):
            self.poll("not json")

    def test_null_pull_request_is_a_failure(self):
        with self.assertRaises(GhError):
            self.poll(json.dumps({"data": {"repository": {"pullRequest": None}}}))

    def test_malformed_rollup_is_a_failure(self):
        pr = make_pr()
        pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = "bad"
        with self.assertRaises(GhError):
            self.poll(pr)

    def test_null_head_ref_oid_is_a_failure(self):
        with self.assertRaises(GhError):
            self.poll(make_pr(head=None))


class BranchHeadTests(unittest.TestCase):
    def test_returns_the_sha_and_asks_the_branches_api(self):
        gh = FakeGh([PR7], branches={"integration/x": [HEAD_A + "\n"]})
        self.assertEqual(branch_head("owner/repo", "integration/x", gh), HEAD_A)
        self.assertEqual(gh.calls, [["api", "repos/owner/repo/branches/integration/x", "--jq", ".commit.sha"]])

    def test_the_branch_is_url_quoted_but_keeps_its_slashes(self):
        calls = []

        def gh(args):
            calls.append(args)
            return HEAD_A

        branch_head("owner/repo", "feat/a b#1?", gh)
        self.assertEqual(calls[0][1], "repos/owner/repo/branches/feat/a%20b%231%3F")

    def test_an_unexpected_answer_names_the_branch(self):
        gh = FakeGh([PR7], branches={"integration/x": ["Not Found"]})
        with self.assertRaisesRegex(GhError, r"integration/x.*Not Found"):
            branch_head("owner/repo", "integration/x", gh)

    def test_a_failing_call_is_a_failure(self):
        gh = FakeGh([PR7], branches={"integration/x": [GhError("Not Found")]})
        with self.assertRaises(GhError):
            branch_head("owner/repo", "integration/x", gh)

    def test_an_answer_that_is_not_a_sha_is_a_failure(self):
        for answer in ("Not Found", "", "abc123", HEAD_A + "0", HEAD_A.upper()):
            with self.subTest(answer=answer):
                gh = FakeGh([PR7], branches={"integration/x": [answer]})
                with self.assertRaises(GhError):
                    branch_head("owner/repo", "integration/x", gh)


class CheckOnceTests(unittest.TestCase):
    def test_check_once_blocks_a_ready_pr_on_another_base(self):
        gh = FakeGh([PR7], [make_pr(), make_pr()])
        line = check_once("owner/repo", "feat/a", gh=gh, sleep=FakeClock().sleep, base="integration/x")
        self.assertEqual(line, f"NOT-READY 7 head={HEAD_A[:7]} blocked: targets main, not integration/x")

    def test_check_once_is_ready_on_the_expected_base(self):
        gh = FakeGh([PR7], [make_pr(base="integration/x"), make_pr(base="integration/x")])
        line = check_once("owner/repo", "feat/a", gh=gh, sleep=FakeClock().sleep, base="integration/x")
        self.assertEqual(line, f"READY 7 {HEAD_A}")

    def test_check_once_ignores_the_base_unless_asked(self):
        gh = FakeGh([PR7], [make_pr(base="elsewhere"), make_pr(base="elsewhere")])
        self.assertEqual(check_once("owner/repo", "feat/a", gh=gh, sleep=FakeClock().sleep), f"READY 7 {HEAD_A}")

    def test_check_once_ready_after_two_clean_polls(self):
        gh = FakeGh([PR7], [make_pr(), make_pr()])
        clock = FakeClock()
        self.assertEqual(check_once("owner/repo", "feat/x", gh=gh, sleep=clock.sleep), f"READY 7 {HEAD_A}")
        self.assertEqual(clock.sleeps, [30])

    def test_check_once_no_pr(self):
        gh = FakeGh([NO_PR])
        self.assertEqual(
            check_once("owner/repo", "feat/x", gh=gh, sleep=FakeClock().sleep), "NOT-READY - no open PR from feat/x"
        )

    def test_check_once_not_ready_reports_reasons_after_two_polls(self):
        running = make_pr(checks=[check_run("IN_PROGRESS", None)], threads=[False])
        clock = FakeClock()
        line = check_once("owner/repo", "feat/x", gh=FakeGh([PR7], [running, running]), sleep=clock.sleep)
        self.assertEqual(line, "NOT-READY 7 head=aaaaaaa checks-running=1 unresolved-threads=1")
        self.assertEqual(clock.sleeps, [30])

    def test_check_once_merged_and_closed(self):
        for state in ("MERGED", "CLOSED"):
            with self.subTest(state=state):
                gh = FakeGh([PR7], [make_pr(state=state)])
                self.assertEqual(check_once("owner/repo", "feat/x", gh=gh, sleep=FakeClock().sleep), f"{state} 7")

    def test_check_once_behind_base_is_not_ready(self):
        gh = FakeGh([PR7], [make_pr(merge="BEHIND")] * 2)
        line = check_once("owner/repo", "feat/x", gh=gh, sleep=FakeClock().sleep)
        self.assertEqual(line, "NOT-READY 7 head=aaaaaaa merge=BEHIND")

    def test_check_once_confirm_seconds_sets_the_gap(self):
        clock = FakeClock()
        check_once("owner/repo", "feat/x", gh=FakeGh([PR7], [make_pr()] * 2), sleep=clock.sleep, confirm_seconds=5)
        self.assertEqual(clock.sleeps, [5])

    def test_check_once_error_on_first_failure_does_not_sleep(self):
        clock = FakeClock()
        line = check_once("owner/repo", "feat/x", gh=FakeGh([PR7], [GhError("boom")]), sleep=clock.sleep)
        self.assertEqual(line, "ERROR gh api graphql on PR 7: boom")
        self.assertEqual(clock.sleeps, [])

    def test_check_once_errors_name_the_failing_call(self):
        line = check_once("owner/repo", "feat/x", gh=FakeGh([GhError("boom")]), sleep=FakeClock().sleep)
        self.assertEqual(line, "ERROR gh pr list: boom")
        line = check_once("owner/repo", "feat/x", gh=FakeGh([PR7], [GhError("boom")]), sleep=FakeClock().sleep)
        self.assertEqual(line, "ERROR gh api graphql on PR 7: boom")
        line = check_once("owner/repo", "feat/x", gh=FakeGh([PR7], [make_pr(head=None)]), sleep=FakeClock().sleep)
        self.assertTrue(line.startswith("ERROR gh api graphql on PR 7:"), line)


class MergeQueueTests(unittest.TestCase):
    def method(self, **kwargs):
        return merge_queue_method("o/r", "main", FakeGh([], **kwargs))

    def test_detects_queue_method(self):
        self.assertEqual(self.method(queues=[{"id": "Q", "configuration": {"mergeMethod": "SQUASH"}}]), "squash")

    def test_method_from_rules_when_config_hidden(self):
        rules = [[{"type": "other"}, {"type": "merge_queue", "parameters": {"merge_method": "REBASE"}}]]
        self.assertEqual(self.method(queues=[{"id": "Q", "configuration": None}], rules=rules), "rebase")

    def test_method_unknown_without_either(self):
        self.assertEqual(self.method(queues=[{"id": "Q", "configuration": None}], rules=[[]]), "unknown")

    def test_no_queue_is_none(self):
        gh = FakeGh([], queues=[None])
        self.assertEqual(merge_queue_method("o/r", "main", gh), "none")
        self.assertFalse(any("/rules/" in call[1] for call in gh.calls if call[0] == "api"))

    def test_rule_without_method_is_unknown(self):
        rules = [[{"type": "merge_queue", "parameters": {}}]]
        self.assertEqual(self.method(queues=[{"id": "Q", "configuration": None}], rules=rules), "unknown")

    def test_detection_gh_error_raises(self):
        with self.assertRaises(GhError):
            self.method(queues=[GhError("boom")])

    def test_summary_reads_queue_fields(self):
        self.assertTrue(summarize(make_pr(in_queue=True)).in_queue)
        self.assertFalse(summarize(make_pr()).in_queue)

    def test_in_queue_is_a_reason(self):
        s = summarize(make_pr(in_queue=True))
        self.assertIn(" in-merge-queue", s.reasons())
        self.assertIn(" in-merge-queue", s.reasons(merge_queue=True))

    def test_behind_ready_in_merge_queue_mode(self):
        s = summarize(make_pr(merge="BEHIND"))
        self.assertIn("merge=BEHIND", s.reasons())
        self.assertEqual(s.reasons(merge_queue=True), "")

    def test_blocked_never_ready(self):
        s = summarize(make_pr(merge="BLOCKED"))
        self.assertIn("merge=BLOCKED", s.reasons())
        self.assertIn("merge=BLOCKED", s.reasons(merge_queue=True))

    def test_removal_reason_token(self):
        s = summarize(make_pr(removed=("failed_checks", "2026-12-03T10:00:00Z")))
        self.assertEqual((s.removed, s.removed_at), ("ci-failed", 1796292000.0))
        self.assertEqual(summarize(make_pr(removed=("roll_back", "2026-12-03T10:00:00Z"))).removed, "unknown")
        merged = summarize(make_pr(removed=("merged", "2026-12-03T10:00:00Z")))
        self.assertEqual((merged.removed, merged.removed_at), (None, None))
        self.assertEqual((summarize(make_pr()).removed, summarize(make_pr()).removed_at), (None, None))

    def test_check_once_passes_merge_queue_to_reasons(self):
        gh = FakeGh([PR7], [make_pr(merge="BEHIND")] * 2)
        out = check_once("o/r", "b", gh=gh, sleep=FakeClock().sleep, merge_queue=True)
        self.assertEqual(out, f"READY 7 {HEAD_A}")

    def test_enqueue_pr_sends_expected_head(self):
        gh = FakeGh([], mutations={"node_id": ["PR_abc"], "enqueue": ["ok"]})
        enqueue_pr("o/r", 7, HEAD_A, gh)
        (call,) = gh.mutation_calls("enqueuePullRequest")
        self.assertIn("id=PR_abc", call)
        self.assertIn(f"head={HEAD_A}", call)

    def test_enqueue_pr_checks_the_base_before_any_mutation(self):
        into_release = {"id": "PR_abc", "baseRefName": "release"}
        gh = FakeGh([], mutations={"node_id": [into_release], "enqueue": ["ok"]})
        with self.assertRaisesRegex(GhError, "PR #7 targets release, not main"):
            enqueue_pr("o/r", 7, HEAD_A, gh, base="main")
        self.assertEqual(gh.mutation_calls("enqueuePullRequest"), [])
        no_base = {"id": "PR_abc"}
        gh = FakeGh([], mutations={"node_id": [no_base], "enqueue": ["ok"]})
        with self.assertRaisesRegex(GhError, "targets an unknown branch, not main"):
            enqueue_pr("o/r", 7, HEAD_A, gh, base="main")
        self.assertEqual(gh.mutation_calls("enqueuePullRequest"), [])

    def test_enqueue_pr_enqueues_a_pr_into_the_base(self):
        gh = FakeGh([], mutations={"node_id": [{"id": "PR_abc", "baseRefName": "main"}], "enqueue": ["ok"]})
        enqueue_pr("o/r", 7, HEAD_A, gh, base="main")
        self.assertEqual(len(gh.mutation_calls("enqueuePullRequest")), 1)

    def test_enqueue_pr_error_raises(self):
        gh = FakeGh([], mutations={"enqueue": [GhError("not mergeable")]})
        with self.assertRaisesRegex(GhError, "not mergeable"):
            enqueue_pr("o/r", 7, HEAD_A, gh)

    def test_summarize_tolerates_fractional_seconds_and_offsets(self):
        base = summarize(make_pr(removed=("failed_checks", "2026-12-03T10:00:00Z"))).removed_at
        for text, want in (
            ("2026-12-03T10:00:00.123Z", base),
            ("2026-12-03T10:00:00+00:00", base),
            ("2026-12-03T12:00:00+02:00", base),
            ("2026-12-03T05:30:00-04:30", base),
        ):
            with self.subTest(text=text):
                self.assertEqual(summarize(make_pr(removed=("failed_checks", text))).removed_at, want)

    def test_summarize_unparseable_removal_time_is_none(self):
        for text in ("yesterday", "2026-13-45T10:00:00Z", None):
            with self.subTest(text=text):
                s = summarize(make_pr(removed=("failed_checks", text)))
                self.assertEqual((s.removed, s.removed_at), ("ci-failed", None))

    def test_dequeue_pr_reason_when_already_out(self):
        removed = ("failed_checks", "2026-12-03T10:00:00Z")
        gh = FakeGh([], [make_pr(removed=removed)], mutations={"dequeue": [GhError("x")]})
        outcome, reason, at = dequeue_pr_reason("o/r", 7, gh)
        self.assertEqual((outcome, reason), ("removed", "ci-failed"))
        self.assertEqual(at, summarize(make_pr(removed=removed)).removed_at)

    def test_dequeue_pr_reason_none_when_the_mutation_removed_it(self):
        gh = FakeGh([], mutations={"node_id": ["PR_abc"], "dequeue": ["ok"]})
        self.assertEqual(dequeue_pr_reason("o/r", 7, gh), ("removed", None, None))

    def test_dequeue_pr_reason_merged(self):
        gh = FakeGh([], [make_pr(state="MERGED")], mutations={"dequeue": [GhError("x")]})
        self.assertEqual(dequeue_pr_reason("o/r", 7, gh), ("merged", None, None))

    def test_dequeue_pr_removed(self):
        gh = FakeGh([], mutations={"node_id": ["PR_abc"], "dequeue": ["ok"]})
        self.assertEqual(dequeue_pr("o/r", 7, gh), "removed")
        (call,) = gh.mutation_calls("dequeuePullRequest")
        self.assertIn("id=PR_abc", call)

    def test_dequeue_pr_error_then_merged(self):
        gh = FakeGh([], [make_pr(state="MERGED")], mutations={"dequeue": [GhError("x")]})
        self.assertEqual(dequeue_pr("o/r", 7, gh), "merged")

    def test_dequeue_pr_error_not_in_queue(self):
        gh = FakeGh([], [make_pr()], mutations={"dequeue": [GhError("x")]})
        self.assertEqual(dequeue_pr("o/r", 7, gh), "removed")

    def test_dequeue_pr_poll_error_reraises_original(self):
        gh = FakeGh([], [GhError("poll failed")], mutations={"dequeue": [GhError("original")]})
        with self.assertRaisesRegex(GhError, "original"):
            dequeue_pr("o/r", 7, gh)

    def test_dequeue_pr_error_still_queued(self):
        gh = FakeGh([], [make_pr(in_queue=True)], mutations={"dequeue": [GhError("original")]})
        with self.assertRaisesRegex(GhError, "original"):
            dequeue_pr("o/r", 7, gh)


if __name__ == "__main__":
    unittest.main()
