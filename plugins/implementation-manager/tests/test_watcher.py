"""Tests for the run watcher: push requests, queue turns and PR events."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest

from fakes import HEAD_A, HEAD_B, NO_PR, PR7, PR8, FakeClock, FakeGh, check_run, make_pr
import helpers  # noqa: F401  (puts the scripts dir on sys.path)
from prstate import GhError
from runstate import (
    LOCK_FILE,
    add_unit,
    dequeue_due,
    enqueue,
    go,
    hold,
    init_run,
    load,
    locked,
    record_closed,
    record_dequeued,
    record_enqueued,
    record_merged,
    record_synced,
    redo,
    release,
    set_option,
    stop_gate,
    yield_slot,
)
from watcher import _next_poll_at, next_event, poll_heads, poll_units, take_request, wait

NOW = 1000.0
SHA1 = "1" * 40
SHA2 = "2" * 40
SHA3 = "3" * 40


class Timeout(Exception):
    """Raised by StopClock once a wait has slept its fill without an event."""


class StopClock(FakeClock):
    """A FakeClock whose sleep raises Timeout after `limit` sleeps and can run a hook after each one."""

    def __init__(self, limit=3, hook=None):
        super().__init__()
        self.limit = limit
        self.hook = hook

    def sleep(self, seconds):
        if len(self.sleeps) >= self.limit:
            raise Timeout
        super().sleep(seconds)
        if self.hook:
            self.hook(len(self.sleeps))

    def allow(self, sleeps):
        """Let the next wait sleep `sleeps` more times before Timeout; time keeps running across waits."""
        self.limit = len(self.sleeps) + sleeps


def append(run_dir: Path, text: str) -> None:
    with open(run_dir / "requests.log", "a", encoding="utf-8", newline="") as f:
        f.write(text)


def append_bytes(run_dir: Path, data: bytes) -> None:
    with open(run_dir / "requests.log", "ab") as f:
        f.write(data)


def assert_unlocked(run_dir: Path) -> None:
    """Fail at once, rather than deadlock, if the run lock is held while the watcher sleeps."""
    with open(run_dir / LOCK_FILE, "a") as f:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise AssertionError("wait held the run lock across a sleep") from None
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            return
        import fcntl

        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AssertionError("wait held the run lock across a sleep") from None
        fcntl.flock(f, fcntl.LOCK_UN)


def run_wait(run_dir: Path, clock: StopClock | None = None) -> str:
    clock = clock or StopClock()
    return wait(run_dir, gh=FakeGh([], []), sleep=clock.sleep, now=clock.now)


class WatcherTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "run"
        init_run(self.dir, repo="o/r", base="main", method="merge", wip=None, queue_mode="serial", now=NOW)
        with locked(self.dir) as state:
            for name in ("a", "b", "c"):
                add_unit(state, name, prereqs=[], branch=None, worktree=None, specs=False)


class RequestTests(WatcherTestCase):
    def test_request_reported_and_pending(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA1} feat/a")
        pending = load(self.dir)["pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["sha"], SHA1)
        self.assertEqual(pending[0]["unit"], "a")
        self.assertEqual(pending[0]["branch"], "feat/a")

    def test_two_waiters_report_a_request_once(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA1} feat/a")
        with self.assertRaises(Timeout):
            run_wait(self.dir, StopClock(limit=3))

    def test_one_request_per_wait(self):
        append(self.dir, f"a push {SHA1} feat/a\nb push {SHA2} feat/b\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA1} feat/a")
        self.assertEqual(run_wait(self.dir), f"REQUEST b {SHA2} feat/b")

    def test_newer_request_replaces_pending_entry(self):
        append(self.dir, f"a push {SHA1} feat/a\na push {SHA2} feat/a\n")
        run_wait(self.dir)
        run_wait(self.dir)
        pending = load(self.dir)["pending"]
        self.assertEqual([(p["unit"], p["sha"]) for p in pending], [("a", SHA2)])

    def test_partial_request_line_waits_for_newline(self):
        append(self.dir, f"a push {SHA1} feat/a")
        with locked(self.dir) as state:
            self.assertIsNone(take_request(self.dir, state, NOW))
            self.assertEqual(state["requests_offset"], 0)
            self.assertEqual(state["bad_requests"], [])
        append(self.dir, "\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA1} feat/a")

    def test_bad_request_lines_are_skipped_and_listed(self):
        bad = ["a push abc feat/a", f"zz push {SHA1} feat/z", f"a push {SHA1} b extra"]
        append(self.dir, "".join(line + "\n" for line in bad) + f"a push {SHA2} feat/a\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA2} feat/a")
        self.assertEqual(load(self.dir)["bad_requests"], bad)

    def test_undecodable_branch_is_a_bad_request(self):
        append_bytes(self.dir, f"a push {SHA1} feat/".encode() + b"\xffx\n" + f"b push {SHA2} feat/b\n".encode())
        self.assertEqual(run_wait(self.dir), f"REQUEST b {SHA2} feat/b")
        self.assertEqual(load(self.dir)["bad_requests"], [f"a push {SHA1} feat/�x"])
        self.assertEqual([p["unit"] for p in load(self.dir)["pending"]], ["b"])

    def test_undecodable_unit_is_a_bad_request(self):
        append_bytes(self.dir, b"\xfe push " + SHA1.encode() + b" feat/a\n" + f"b push {SHA2} feat/b\n".encode())
        self.assertEqual(run_wait(self.dir), f"REQUEST b {SHA2} feat/b")
        self.assertEqual(load(self.dir)["bad_requests"], [f"� push {SHA1} feat/a"])

    def test_control_character_in_branch_is_a_bad_request(self):
        append(self.dir, f"a push {SHA1} feat/\x00x\na push {SHA2} feat/\x7fy\nb push {SHA2} feat/b\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST b {SHA2} feat/b")
        self.assertEqual(load(self.dir)["bad_requests"], [f"a push {SHA1} feat/\x00x", f"a push {SHA2} feat/\x7fy"])

    def test_crlf_request_line_is_one_request(self):
        append_bytes(self.dir, f"a push {SHA1} feat/a\r\n".encode())
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA1} feat/a")
        state = load(self.dir)
        self.assertEqual(state["bad_requests"], [])
        self.assertEqual(state["requests_offset"], (self.dir / "requests.log").stat().st_size)

    def test_carriage_return_inside_a_line_does_not_stall(self):
        append(self.dir, f"a push {SHA1}\rfeat/a\nb push {SHA2} feat/b\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST b {SHA2} feat/b")
        self.assertEqual(load(self.dir)["bad_requests"], [f"a push {SHA1}\rfeat/a"])

    def test_bad_requests_keep_the_last_twenty(self):
        append(self.dir, "".join(f"junk {i}\n" for i in range(25)))
        with self.assertRaises(Timeout):
            run_wait(self.dir)
        state = load(self.dir)
        self.assertEqual(state["bad_requests"], [f"junk {i}" for i in range(5, 25)])
        self.assertEqual(state["requests_offset"], (self.dir / "requests.log").stat().st_size)

    def test_request_from_done_unit_is_reported(self):
        with locked(self.dir) as state:
            record_merged(state, "a", 7, more=False)
        append(self.dir, f"a push {SHA1} feat/a\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA1} feat/a")

    def test_truncated_requests_log_restarts_from_the_top(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        run_wait(self.dir)
        (self.dir / "requests.log").write_text(f"b push {SHA2} x\n", encoding="utf-8")
        self.assertEqual(run_wait(self.dir), f"REQUEST b {SHA2} x")
        self.assertEqual(load(self.dir)["bad_requests"], ["requests.log was truncated"])

    def test_a_request_clears_that_units_go_head(self):
        # The child has moved on from its last go; its new request is answered afresh.
        with locked(self.dir) as state:
            go(self.dir, state, "a", SHA1, NOW)
            yield_slot(state, "a", "owner question", NOW + 1)
            go(self.dir, state, "b", SHA2, NOW + 2)
        append(self.dir, f"a push {SHA3} feat/a\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA3} feat/a")
        marks = load(self.dir)["marks"]
        self.assertNotIn("go_head", marks["a"])
        self.assertIn("go_head", marks["b"])

    def test_a_request_clears_that_units_go_sha(self):
        with locked(self.dir) as state:
            go(self.dir, state, "a", SHA1, NOW)
            state["marks"]["a"]["go_sha"] = SHA1
            state["marks"]["b"] = {"go_sha": SHA2}
        append(self.dir, f"a push {SHA3} feat/a\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA3} feat/a")
        marks = load(self.dir)["marks"]
        self.assertNotIn("go_sha", marks["a"])
        self.assertIn("go_sha", marks["b"])

    def test_no_event_sleeps_request_seconds_without_gh(self):
        clock = StopClock(limit=3)
        with self.assertRaises(Timeout):
            run_wait(self.dir, clock)
        self.assertEqual(clock.sleeps, [5.0, 5.0, 5.0])


class AnsweredBeforeReadTests(WatcherTestCase):
    """The manager answers a request it found before any wait read it, e.g. while handling another unit's."""

    def test_redo_before_wait_reads_the_request(self):
        append(self.dir, f"a push {SHA1} feat/a\nb push {SHA2} feat/b\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA1} feat/a")
        with locked(self.dir) as state:
            redo(self.dir, state, "a", SHA1, "not covered")
            redo(self.dir, state, "b", SHA2, "not covered")
        with self.assertRaises(Timeout):
            run_wait(self.dir)
        state = load(self.dir)
        self.assertEqual(state["pending"], [])
        self.assertEqual(state["requests_offset"], (self.dir / "requests.log").stat().st_size)

    def test_go_before_wait_reads_the_request_keeps_the_go(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        with locked(self.dir) as state:
            go(self.dir, state, "a", SHA1, NOW)
        with self.assertRaises(Timeout):
            run_wait(self.dir)
        state = load(self.dir)
        self.assertEqual(state["pending"], [])
        self.assertIn("go_head", state["marks"]["a"])  # the request came before the go, so it does not end it

    def test_queue_before_wait_reads_the_request(self):
        with locked(self.dir) as state:
            go(self.dir, state, "a", SHA1, NOW)
        append(self.dir, f"b push {SHA2} feat/b\n")
        with locked(self.dir) as state:
            enqueue(self.dir, state, "b", SHA2, NOW + 1)
        with self.assertRaises(Timeout):
            run_wait(self.dir)
        state = load(self.dir)
        self.assertEqual(state["pending"], [])
        self.assertEqual([entry["unit"] for entry in state["queue"]], ["b"])

    def test_the_same_sha_asked_again_after_the_answer_is_reported(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        with locked(self.dir) as state:
            redo(self.dir, state, "a", SHA1, "not covered")
        append(self.dir, f"a push {SHA1} feat/a\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA1} feat/a")
        self.assertEqual([entry["sha"] for entry in load(self.dir)["pending"]], [SHA1])

    def test_an_answer_for_another_sha_does_not_cover_the_request(self):
        append(self.dir, f"a push {SHA2} feat/a\n")
        with locked(self.dir) as state:
            redo(self.dir, state, "a", SHA1, "not covered")
        self.assertEqual(run_wait(self.dir), f"REQUEST a {SHA2} feat/a")

    def test_answers_are_forgotten_once_read_past(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        with locked(self.dir) as state:
            redo(self.dir, state, "a", SHA1, "not covered")
        with self.assertRaises(Timeout):
            run_wait(self.dir)
        append(self.dir, f"b push {SHA2} feat/b\n")
        run_wait(self.dir)
        self.assertNotIn("answered", load(self.dir)["marks"].get("a", {}))

    def test_truncation_forgets_answers_and_keeps_the_next_mark(self):
        append(self.dir, f"a push {SHA1} feat/a\nb push {SHA2} feat/b\n")
        run_wait(self.dir)
        with locked(self.dir) as state:
            go(self.dir, state, "a", SHA1, NOW)
            enqueue(self.dir, state, "b", SHA2, NOW + 1)
            yield_slot(state, "a", "behind", NOW + 2)
            self.assertEqual(next_event(state), f"NEXT b {SHA2}")
        self.assertIn("answered", load(self.dir)["marks"]["b"])
        (self.dir / "requests.log").write_text(f"b push {SHA2} x\n", encoding="utf-8")
        self.assertEqual(run_wait(self.dir), f"REQUEST b {SHA2} x")
        marks = load(self.dir)["marks"]
        self.assertNotIn("answered", marks["b"])
        self.assertEqual(marks["_next"], ["b", SHA2])

    def test_an_answer_after_every_request_was_read_is_not_kept(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        run_wait(self.dir)
        with locked(self.dir) as state:
            redo(self.dir, state, "a", SHA1, "not covered")
        self.assertNotIn("answered", load(self.dir)["marks"].get("a", {}))


class PendingTests(WatcherTestCase):
    def setUp(self):
        super().setUp()
        self.clock = StopClock(limit=0)

    def wait_for(self, sleeps):
        self.clock.allow(sleeps)
        return run_wait(self.dir, self.clock)

    def assert_quiet(self, sleeps):
        with self.assertRaises(Timeout):
            self.wait_for(sleeps)

    def test_pending_after_fifteen_minutes_once(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        self.assertEqual(self.wait_for(1), f"REQUEST a {SHA1} feat/a")
        reported_at = self.clock.t
        self.assertEqual(self.wait_for(400), f"PENDING a {SHA1} feat/a")
        self.assertGreaterEqual(self.clock.t - reported_at, 900)
        self.assertLess(self.clock.t - reported_at, 900 + 10)
        self.assert_quiet(400)
        self.assertEqual([entry["unit"] for entry in load(self.dir)["pending"]], ["a"])

    def test_no_pending_when_answered_within_fifteen_minutes(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        self.assertEqual(self.wait_for(1), f"REQUEST a {SHA1} feat/a")
        self.assert_quiet(170)  # 14 minutes
        with locked(self.dir) as state:
            go(self.dir, state, "a", SHA1, self.clock.now())
        self.assert_quiet(400)

    def test_a_new_request_gets_its_own_pending(self):
        append(self.dir, f"a push {SHA1} feat/a\n")
        self.assertEqual(self.wait_for(1), f"REQUEST a {SHA1} feat/a")
        self.assertEqual(self.wait_for(400), f"PENDING a {SHA1} feat/a")
        append(self.dir, f"a push {SHA1} feat/a\n")
        self.assertEqual(self.wait_for(1), f"REQUEST a {SHA1} feat/a")
        self.assertEqual(self.wait_for(400), f"PENDING a {SHA1} feat/a")


class NextTests(WatcherTestCase):
    def hold_a_queue_b(self):
        with locked(self.dir) as state:
            go(self.dir, state, "a", SHA1, NOW)
            enqueue(self.dir, state, "b", SHA2, NOW + 1)

    def test_no_next_while_slot_held(self):
        self.hold_a_queue_b()
        with self.assertRaises(Timeout):
            run_wait(self.dir)

    def test_next_after_slot_frees(self):
        self.hold_a_queue_b()
        with locked(self.dir) as state:
            yield_slot(state, "a", "behind", NOW + 2)
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA2}")
        with self.assertRaises(Timeout):
            run_wait(self.dir)
        self.assertEqual(load(self.dir)["marks"]["_next"], ["b", SHA2])

    def test_next_reported_again_after_the_slot_was_held_in_between(self):
        self.hold_a_queue_b()
        with locked(self.dir) as state:
            yield_slot(state, "a", "behind", NOW + 2)
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA2}")
        with locked(self.dir) as state:
            go(self.dir, state, "b", SHA2, NOW + 3)
            yield_slot(state, "b", "behind", NOW + 4)
            go(self.dir, state, "c", SHA3, NOW + 5)
            enqueue(self.dir, state, "b", SHA2, NOW + 6)
        with self.assertRaises(Timeout):
            run_wait(self.dir)
        with locked(self.dir) as state:
            yield_slot(state, "c", "done", NOW + 7)
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA2}")

    def test_next_reported_again_when_the_slot_was_held_only_between_waits(self):
        self.hold_a_queue_b()
        with locked(self.dir) as state:
            yield_slot(state, "a", "behind", NOW + 2)
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA2}")
        with locked(self.dir) as state:
            go(self.dir, state, "b", SHA2, NOW + 3)
            yield_slot(state, "b", "behind", NOW + 4)
            go(self.dir, state, "c", SHA3, NOW + 5)
            enqueue(self.dir, state, "b", SHA2, NOW + 6)
            yield_slot(state, "c", "done", NOW + 7)
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA2}")

    def test_next_reported_again_for_a_new_head(self):
        self.hold_a_queue_b()
        with locked(self.dir) as state:
            yield_slot(state, "a", "behind", NOW + 2)
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA2}")
        with locked(self.dir) as state:
            enqueue(self.dir, state, "b", SHA3, NOW + 3)
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA3}")

    def test_next_skips_and_drops_done_units(self):
        with locked(self.dir) as state:
            enqueue(self.dir, state, "c", SHA3, NOW)
            enqueue(self.dir, state, "b", SHA2, NOW + 1)
            record_merged(state, "c", 7, more=False)
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA2}")
        self.assertEqual([e["unit"] for e in load(self.dir)["queue"]], ["b"])

    def test_next_skips_entries_not_mergeable(self):
        with locked(self.dir) as state:
            add_unit(state, "b", prereqs=None, branch=None, worktree=None, specs=None, after=["a"])
            enqueue(self.dir, state, "b", SHA2, NOW)
            enqueue(self.dir, state, "c", SHA3, NOW + 1)
            self.assertEqual(next_event(state), f"NEXT c {SHA3}")

    def test_no_next_when_no_entry_is_mergeable(self):
        with locked(self.dir) as state:
            add_unit(state, "b", prereqs=None, branch=None, worktree=None, specs=None, after=["a"])
            enqueue(self.dir, state, "b", SHA2, NOW)
            self.assertIsNone(next_event(state))
            self.assertEqual(len(state["queue"]), 1)

    def test_no_next_in_parallel_mode(self):
        with locked(self.dir) as state:
            enqueue(self.dir, state, "b", SHA2, NOW)
            state["queue_mode"] = "parallel"
            self.assertIsNone(next_event(state))

    def test_request_comes_before_next(self):
        self.hold_a_queue_b()
        with locked(self.dir) as state:
            yield_slot(state, "a", "behind", NOW + 2)
        append(self.dir, f"c push {SHA3} feat/c\n")
        self.assertEqual(run_wait(self.dir), f"REQUEST c {SHA3} feat/c")
        self.assertEqual(run_wait(self.dir), f"NEXT b {SHA2}")


class ConcurrencyTests(WatcherTestCase):
    def test_go_during_poll_is_not_lost(self):
        def hook(count):
            assert_unlocked(self.dir)
            if count == 1:
                with locked(self.dir) as state:
                    go(self.dir, state, "a", SHA1, NOW)
            if count == 2:
                append(self.dir, f"b push {SHA2} feat/b\n")

        self.assertEqual(run_wait(self.dir, StopClock(limit=5, hook=hook)), f"REQUEST b {SHA2} feat/b")
        state = load(self.dir)
        self.assertEqual(state["slot"]["unit"], "a")
        self.assertEqual(state["slot"]["sha"], SHA1)


RUNNING = [check_run(status="IN_PROGRESS", conclusion=None)]
FAILING = [check_run(conclusion="FAILURE")]
SHA_A7 = HEAD_A[:7]
PR9 = '[{"number": 9}]'


class PrTestCase(WatcherTestCase):
    """Unit `a` has branch feat/a and holds the slot, taken before any poll, so its no-push baseline is None."""

    def setUp(self):
        super().setUp()
        self.clock = StopClock(limit=0)
        with locked(self.dir) as state:
            add_unit(state, "a", prereqs=None, branch="feat/a", worktree=None, specs=None)
            go(self.dir, state, "a", HEAD_A, self.clock.now())

    def wait(self, gh, sleeps=40, **timings):
        self.clock.allow(sleeps)
        return wait(self.dir, gh=gh, sleep=self.clock.sleep, now=self.clock.now, **timings)

    def assert_quiet(self, gh, sleeps=40, **timings):
        with self.assertRaises(Timeout):
            self.wait(gh, sleeps, **timings)

    def gh_a(self, *polls):
        return FakeGh({"feat/a": [PR7]}, {7: list(polls)})

    def add_b(self, *, holds=False):
        with locked(self.dir) as state:
            add_unit(state, "b", prereqs=None, branch="feat/b", worktree=None, specs=None)
            if holds:
                yield_slot(state, "a", "test", self.clock.now())
                go(self.dir, state, "b", HEAD_B, self.clock.now())


class ReadyTests(PrTestCase):
    def test_ready_after_confirm_poll(self):
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        self.assertEqual(self.clock.sleeps, [5.0] * 6)
        self.assertEqual(gh.count(["api", "graphql"]), 2)
        state = load(self.dir)
        self.assertEqual(state["units"]["a"]["prs"], {"7": "OPEN"})
        self.assertEqual(state["marks"]["a"]["ready_head"], f"7 {HEAD_A}")
        self.assertEqual(state["marks"]["a"]["head"], HEAD_A)

    def test_ready_needs_two_equal_clean_polls(self):
        two_checks = make_pr(checks=[check_run(), check_run(name="lint")])
        gh = self.gh_a(make_pr(), two_checks, two_checks)
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        self.assertEqual(gh.count(["api", "graphql"]), 3)

    def test_ready_not_repeated_for_same_head(self):
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        self.assert_quiet(gh)
        gh.polls[7] = [make_pr(head=HEAD_B)]
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_B}")

    def test_ready_suppressed_while_request_pending(self):
        append(self.dir, f"a push {HEAD_B} feat/a\n")
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"REQUEST a {HEAD_B} feat/a")
        self.assert_quiet(gh)
        with locked(self.dir) as state:
            go(self.dir, state, "a", HEAD_B, self.clock.now())
        # The go answers a new commit: the old head is not READY until the push lands and is confirmed.
        self.assert_quiet(gh)
        gh.polls[7] = [make_pr(head=HEAD_B)]
        pushed_at = self.clock.t
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_B}")
        self.assertGreaterEqual(self.clock.t - pushed_at, 30)

    def go_over_clean_head_a(self, mode="serial"):
        """a's PR is clean on HEAD_A while a asks to push a new commit HEAD_B; then a gets go."""
        if mode == "parallel":
            with locked(self.dir) as state:
                yield_slot(state, "a", "test", self.clock.now())
                set_option(state, "queue", "parallel", "none")
        append(self.dir, f"a push {HEAD_B} feat/a\n")
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"REQUEST a {HEAD_B} feat/a")
        self.assert_quiet(gh)
        with locked(self.dir) as state:
            go(self.dir, state, "a", HEAD_B, self.clock.now())
        return gh

    def test_no_ready_after_go_while_head_unchanged(self):
        for mode in ("serial", "parallel"):
            with self.subTest(mode=mode):
                self.setUp()
                gh = self.go_over_clean_head_a(mode)
                self.assert_quiet(gh, sleeps=300)  # 25 minutes, short of the no-push STUCK

    def test_ready_after_go_once_new_head_is_confirmed(self):
        for mode in ("serial", "parallel"):
            with self.subTest(mode=mode):
                self.setUp()
                gh = self.go_over_clean_head_a(mode)
                self.assert_quiet(gh)
                gh.polls[7] = [make_pr(head=HEAD_B)]
                pushed_at = self.clock.t
                self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_B}")
                self.assertGreaterEqual(self.clock.t - pushed_at, 30)
                self.assertNotIn("go_head", load(self.dir)["marks"]["a"])

    def test_ready_stays_held_after_a_yield_with_an_outstanding_go(self):
        gh = self.go_over_clean_head_a()
        with locked(self.dir) as state:
            yield_slot(state, "a", "stuck", self.clock.now())
        self.assert_quiet(gh, sleeps=300)  # the child may still push HEAD_B: HEAD_A is not READY
        self.assertEqual(load(self.dir)["marks"]["a"]["go_head"], HEAD_A)
        gh.polls[7] = [make_pr(head=HEAD_B)]
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_B}")
        self.assertNotIn("go_head", load(self.dir)["marks"]["a"])

    def test_ready_after_a_request_needs_a_fresh_confirm(self):
        append(self.dir, f"a push {HEAD_B} feat/a\n")
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"REQUEST a {HEAD_B} feat/a")
        self.assert_quiet(gh)
        with locked(self.dir) as state:
            redo(self.dir, state, "a", HEAD_B, "not-covered")  # also frees a's slot
        answered_at = self.clock.t
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        self.assertGreaterEqual(self.clock.t - answered_at, 30)

    def test_go_for_the_pushed_head_does_not_hold_ready(self):
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
        gh = self.gh_a(make_pr())
        self.assert_quiet(gh, sleeps=1)
        with locked(self.dir) as state:
            go(self.dir, state, "a", HEAD_A, self.clock.now())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")

    def test_request_during_poll_comes_before_ready(self):
        inner = self.gh_a(make_pr())

        def gh(args):
            if args[:2] == ["api", "graphql"] and inner.count(["api", "graphql"]) == 1:
                append(self.dir, f"a push {HEAD_B} feat/a\n")
            return inner(args)

        self.assertEqual(self.wait(gh), f"REQUEST a {HEAD_B} feat/a")
        self.assertEqual(inner.count(["api", "graphql"]), 2)
        self.assert_quiet(gh)

    def test_ready_for_a_new_pr_on_the_same_head(self):
        gh = FakeGh({"feat/a": [PR7, PR8]}, {7: [make_pr()], 8: [make_pr()]})
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        with locked(self.dir) as state:
            record_closed(state, "a", 7)
        self.assertEqual(self.wait(gh), f"READY a 8 {HEAD_A}")

    def test_ready_held_for_non_holder_until_slot_frees(self):
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
            go(self.dir, state, "b", HEAD_B, self.clock.now())
        gh = self.gh_a(make_pr())
        self.assert_quiet(gh)
        with locked(self.dir) as state:
            yield_slot(state, "b", "test", self.clock.now())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")

    def test_ready_comes_before_next(self):
        # c holds the slot while a's PR is confirmed clean; then the slot frees with b queued.
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
            go(self.dir, state, "c", HEAD_B, self.clock.now())
        gh = self.gh_a(make_pr())
        self.assert_quiet(gh)
        with locked(self.dir) as state:
            enqueue(self.dir, state, "b", HEAD_B, self.clock.now())
            yield_slot(state, "c", "test", self.clock.now())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        self.assertEqual(self.wait(gh), f"NEXT b {HEAD_B}")

    def test_remind_after_thirty_minutes(self):
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        ready_at = self.clock.t
        self.assertEqual(self.wait(gh, sleeps=400), f"REMIND a 7 {HEAD_A}")
        self.assertGreaterEqual(self.clock.t - ready_at, 1800)
        self.assertLess(self.clock.t - ready_at, 1800 + 60)
        self.assert_quiet(gh, sleeps=400)

    def test_no_ready_for_a_stopped_unit(self):
        with locked(self.dir) as state:
            stop_gate(self.dir, state, "a", "cancelled")
        self.assert_quiet(self.gh_a(make_pr()))

    def test_no_remind_once_the_unit_is_stopped(self):
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        with locked(self.dir) as state:
            stop_gate(self.dir, state, "a", "cancelled")
        self.assert_quiet(gh, sleeps=400)


class EndedTests(PrTestCase):
    def test_merged_reported_once_and_skipped_if_recorded(self):
        gh = FakeGh({"feat/a": [PR7, NO_PR]}, {7: [make_pr(checks=RUNNING), make_pr(state="MERGED")]})
        self.assertEqual(self.wait(gh), "MERGED a 7")
        self.assert_quiet(gh)
        self.assertEqual(load(self.dir)["units"]["a"]["prs"], {"7": "OPEN"})

        # Unit b's PR merges and the manager records it while the watcher's poll is out.
        self.add_b()
        gh = FakeGh(
            {"feat/a": [NO_PR], "feat/b": [PR8, NO_PR]}, {8: [make_pr(checks=RUNNING), make_pr(state="MERGED")]}
        )
        self.assert_quiet(gh, sleeps=1)

        def manager_records_merge(args):
            if args[:2] == ["api", "graphql"]:
                with locked(self.dir) as state:
                    record_merged(state, "b", 8, more=True)
            return gh(args)

        self.assert_quiet(manager_records_merge)
        self.assertEqual(load(self.dir)["units"]["b"]["prs"], {"8": "MERGED"})

    def test_recorded_merged_pr_is_not_reopened_or_reported(self):
        with locked(self.dir) as state:
            record_merged(state, "a", 7, more=True)
        gh = FakeGh({"feat/a": [PR7]}, {7: [make_pr(state="MERGED")]})
        self.assert_quiet(gh)
        self.assertEqual(load(self.dir)["units"]["a"]["prs"], {"7": "MERGED"})

    def test_closed_reported(self):
        gh = FakeGh({"feat/a": [PR7, NO_PR]}, {7: [make_pr(state="CLOSED")]})
        self.assertEqual(self.wait(gh), "CLOSED a 7")


class BehindStuckStalledTests(PrTestCase):
    def test_behind_only_for_holder(self):
        self.add_b()
        gh = FakeGh(
            {"feat/a": [PR7], "feat/b": [PR8]},
            {7: [make_pr(checks=RUNNING)], 8: [make_pr(merge="BEHIND", head=HEAD_B)]},
        )
        self.assert_quiet(gh)
        gh.polls[7] = [make_pr(merge="BEHIND")]
        self.assertEqual(self.wait(gh), f"BEHIND a 7 {HEAD_A}")
        self.assert_quiet(gh)

    def test_parallel_mode_reports_behind_for_all(self):
        self.add_b()
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
            set_option(state, "queue", "parallel", "none")
        gh = FakeGh(
            {"feat/a": [PR7], "feat/b": [PR8]},
            {7: [make_pr(merge="BEHIND")], 8: [make_pr(merge="BEHIND", head=HEAD_B)]},
        )
        self.assertEqual(self.wait(gh), f"BEHIND a 7 {HEAD_A}")
        self.assertEqual(self.wait(gh), f"BEHIND b 8 {HEAD_B}")
        self.assert_quiet(gh)

    def test_parallel_mode_reports_behind_for_a_held_unit(self):
        # R4-F3: holds suppress READY, REMIND and STALLED only.
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
            set_option(state, "queue", "parallel", "none")
            hold(self.dir, state, "a", "owner question", self.clock.now())
        self.assertEqual(self.wait(self.gh_a(make_pr(merge="BEHIND"))), f"BEHIND a 7 {HEAD_A}")

    def test_parallel_mode_reports_stuck_for_an_after_blocked_unit(self):
        # R4-F3: an --after-blocked unit still gets STUCK.
        self.add_b()
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
            set_option(state, "queue", "parallel", "none")
            add_unit(state, "a", prereqs=None, branch=None, worktree=None, specs=None, after=["b"])
        gh = FakeGh({"feat/a": [PR7], "feat/b": [NO_PR]}, {7: [make_pr(checks=FAILING)]})
        self.assertEqual(self.wait(gh, sleeps=400), "STUCK a 7 checks-failed=1")

    def test_stuck_after_twenty_minutes_failing(self):
        start = self.clock.t
        gh = self.gh_a(make_pr(checks=FAILING))
        self.assertEqual(self.wait(gh, sleeps=400), "STUCK a 7 checks-failed=1")
        self.assertGreaterEqual(self.clock.t - start, 1200)
        self.assertLess(self.clock.t - start, 1200 + 60)
        self.assert_quiet(gh, sleeps=400)

    def test_no_failure_stuck_while_the_holders_go_is_outstanding(self):
        # The holder's PR fails and it got go for a fix: only the no-push STUCK covers a go that never lands.
        fix = "f" * 40
        gh = self.gh_a(make_pr(checks=FAILING))
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
        self.assert_quiet(gh, sleeps=1)
        start = self.clock.t
        with locked(self.dir) as state:
            go(self.dir, state, "a", fix, start)
        self.assertEqual(self.wait(gh, sleeps=400), "STUCK a 7 no-push")
        self.assertGreaterEqual(self.clock.t - start, 1800)
        self.assert_quiet(gh, sleeps=400)
        gh.polls[7] = [make_pr(head=fix, checks=FAILING)]  # the fix lands and fails too
        pushed_at = self.clock.t
        self.assertEqual(self.wait(gh, sleeps=400), "STUCK a 7 checks-failed=1")
        self.assertGreaterEqual(self.clock.t - pushed_at, 1200)

    def test_stuck_failing_waits_for_pending_request(self):
        append(self.dir, f"a push {HEAD_B} feat/a\n")
        gh = self.gh_a(make_pr(checks=FAILING))
        self.assertEqual(self.wait(gh), f"REQUEST a {HEAD_B} feat/a")
        # The unanswered request is re-reported once, and never turns into a STUCK.
        self.assertEqual(self.wait(gh, sleeps=400), f"PENDING a {HEAD_B} feat/a")
        self.assert_quiet(gh, sleeps=400)

    def test_stuck_not_for_non_holder(self):
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
        self.assert_quiet(self.gh_a(make_pr(checks=FAILING)), sleeps=400)

    def test_stuck_no_push(self):
        gh = self.gh_a(make_pr(checks=RUNNING))
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
        self.assert_quiet(gh, sleeps=1)
        start = self.clock.t
        with locked(self.dir) as state:
            go(self.dir, state, "a", HEAD_A, start)
            self.assertEqual(state["slot"]["head"], HEAD_A)
        self.assertEqual(self.wait(gh, sleeps=400), "STUCK a 7 no-push")
        self.assertGreaterEqual(self.clock.t - start, 1800)
        self.assertLess(self.clock.t - start, 1800 + 60)
        self.assert_quiet(gh, sleeps=400)

    def test_no_stuck_after_a_push(self):
        gh = self.gh_a(make_pr(checks=RUNNING))
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
        self.assert_quiet(gh, sleeps=1)
        with locked(self.dir) as state:
            go(self.dir, state, "a", HEAD_A, self.clock.now())
        gh.polls[7] = [make_pr(head=HEAD_B, checks=RUNNING)]
        self.assert_quiet(gh, sleeps=400)

    def test_stuck_no_push_without_pr(self):
        gh = FakeGh({"feat/a": [NO_PR]})
        self.assertEqual(self.wait(gh, sleeps=400), "STUCK a - no-push")

    def test_stalled_after_three_hours(self):
        with locked(self.dir) as state:
            yield_slot(state, "a", "test", self.clock.now())
        start = self.clock.t
        gh = self.gh_a(make_pr(checks=RUNNING))
        # A restart in between keeps the time the signature was first seen.
        self.assert_quiet(gh, sleeps=1000)
        self.assertEqual(self.wait(gh, sleeps=2000), f"STALLED a 7 head={SHA_A7} checks-running=1")
        self.assertGreaterEqual(self.clock.t - start, 10800)
        self.assertLess(self.clock.t - start, 10800 + 60)
        self.assert_quiet(gh, sleeps=1000)


class HoldTests(PrTestCase):
    def test_no_ready_remind_or_stalled_while_held(self):
        with locked(self.dir) as state:
            hold(self.dir, state, "a", "waiting on owner", self.clock.now())
        gh = self.gh_a(make_pr())
        # Well past the confirm, remind and stall times of a ready PR.
        self.assert_quiet(gh, sleeps=4000, stall_seconds=10800)
        marks = load(self.dir)["marks"]["a"]
        self.assertNotIn("ready_head", marks)
        self.assertNotIn("stalled_key", marks)
        with locked(self.dir) as state:
            release(state, "a")
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")

    def test_no_stalled_right_after_a_long_hold_ends(self):
        with locked(self.dir) as state:
            hold(self.dir, state, "a", "waiting on owner", self.clock.now())
        gh = self.gh_a(make_pr())
        self.assert_quiet(gh, sleeps=2500, stall_seconds=3600)  # several stall windows pass while held
        with locked(self.dir) as state:
            release(state, "a")
        start = self.clock.t
        self.assertEqual(self.wait(gh, stall_seconds=3600, remind_seconds=1e9), f"READY a 7 {HEAD_A}")
        # The stall window starts afresh at the release; the PR stays unchanged and ready for less than that.
        self.assert_quiet(gh, sleeps=500, stall_seconds=3600, remind_seconds=1e9)
        self.assertLess(self.clock.t - start, 3600)

    def test_stalled_while_held_answer_sent(self):
        # An `answer sent:` hold waits on the child to ask again, so a child that never does is reported.
        with locked(self.dir) as state:
            hold(self.dir, state, "a", "answer sent: naming", self.clock.now())
        gh = self.gh_a(make_pr())
        line = self.wait(gh, sleeps=2000, stall_seconds=3600, remind_seconds=1e9)
        self.assertEqual(line, f"STALLED a 7 head={SHA_A7}")
        self.assertNotIn("ready_head", load(self.dir)["marks"]["a"])

    def test_stalled_while_held_dequeued(self):
        # A `dequeued:` hold waits on the child to ask again, like `answer sent:`.
        with locked(self.dir) as state:
            hold(self.dir, state, "a", "dequeued: ci-failed", self.clock.now())
        gh = self.gh_a(make_pr())
        line = self.wait(gh, sleeps=2000, stall_seconds=3600, remind_seconds=1e9)
        self.assertEqual(line, f"STALLED a 7 head={SHA_A7}")

    def test_no_stalled_while_held_for_another_reason(self):
        with locked(self.dir) as state:
            hold(self.dir, state, "a", "own session: naming", self.clock.now())
        gh = self.gh_a(make_pr())
        self.assert_quiet(gh, sleeps=2000, stall_seconds=3600, remind_seconds=1e9)

    def test_ready_reported_afresh_after_hold_and_release_on_the_same_head(self):
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        with locked(self.dir) as state:
            hold(self.dir, state, "a", "waiting on owner", self.clock.now())
        self.assert_quiet(gh)
        with locked(self.dir) as state:
            release(state, "a")
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")


class OrphanTests(PrTestCase):
    def test_orphan_reported_once_for_an_open_pr_on_a_done_units_branch(self):
        self.add_b()
        with locked(self.dir) as state:
            record_merged(state, "b", 8, more=False)
        gh = FakeGh({"feat/a": [PR7], "feat/b": [NO_PR, PR9]}, {7: [make_pr(checks=RUNNING)]})
        self.assert_quiet(gh, sleeps=1)
        self.assertEqual(self.wait(gh), "ORPHAN b 9")
        self.assert_quiet(gh)
        self.assertEqual(load(self.dir)["units"]["b"]["prs"], {"8": "MERGED"})

    def test_no_orphan_for_a_done_unit_without_an_open_pr(self):
        self.add_b()
        with locked(self.dir) as state:
            record_merged(state, "b", 8, more=False)
        gh = FakeGh({"feat/a": [PR7], "feat/b": [NO_PR]}, {7: [make_pr(checks=RUNNING)]})
        self.assert_quiet(gh)
        self.assertGreater(gh.count(["pr", "list"]), 1)


class NoIntegrationTests(PrTestCase):
    def test_a_default_run_makes_no_branch_head_call(self):
        gh = self.gh_a(make_pr())
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        self.assertEqual(gh.branch_calls(), [])

    def test_a_default_run_ignores_the_pr_base_and_keeps_no_base_mark(self):
        gh = self.gh_a(make_pr(base="elsewhere"))
        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")
        self.assertNotIn("base", load(self.dir)["marks"]["a"])


class IntegrationWatcherTests(unittest.TestCase):
    """Unit `int` is the integration unit on integration/x; the final PR is the one open on that branch."""

    def setUp(self):
        self.clock = StopClock(limit=0)
        self.make_run()

    def make_run(self, final_merge="manager", queue_mode="serial", units=()):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "run"
        integration = {"branch": "integration/x", "final_merge": final_merge, "feature_review": True}
        init_run(
            self.dir,
            repo="o/r",
            base="main",
            method="merge",
            wip=None,
            queue_mode=queue_mode,
            now=NOW,
            integration=integration,
        )
        with locked(self.dir) as state:
            add_unit(state, "int", prereqs=None, branch=None, worktree=None, specs=None, integration=True)
            for name in units:
                add_unit(state, name, prereqs=None, branch=f"feat/{name}", worktree=None, specs=None)

    def go_int(self, sha=SHA1):
        with locked(self.dir) as state:
            go(self.dir, state, "int", sha, self.clock.now())

    def wait(self, gh, sleeps=40):
        self.clock.allow(sleeps)
        return wait(self.dir, gh=gh, sleep=self.clock.sleep, now=self.clock.now)

    def assert_quiet(self, gh, sleeps=40):
        with self.assertRaises(Timeout):
            self.wait(gh, sleeps)

    def test_synced_once_when_the_branch_reaches_the_go_without_a_pr(self):
        self.go_int()
        gh = FakeGh({"integration/x": [NO_PR]}, branches={"integration/x": [SHA1]})
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA1}")
        self.assertEqual(load(self.dir)["marks"]["int"]["synced_sha"], SHA1)
        self.assert_quiet(gh)

    def test_synced_does_not_need_the_slot(self):
        self.make_run(queue_mode="parallel")
        self.go_int()
        self.assertIsNone(load(self.dir)["slot"])
        gh = FakeGh({"integration/x": [NO_PR]}, branches={"integration/x": [SHA1]})
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA1}")

    def test_a_yield_spends_the_go_so_nothing_waits_for_its_push(self):
        self.go_int()
        with locked(self.dir) as state:
            yield_slot(state, "int", "stuck", self.clock.now())
        gh = FakeGh({"integration/x": [NO_PR]}, branches={"integration/x": [SHA1]})
        self.assert_quiet(gh)
        self.assertEqual(gh.branch_calls(), [])

    def test_no_branch_head_call_for_a_done_integration_unit(self):
        state = load(self.dir)
        state["units"]["int"]["done"] = True
        state["marks"]["int"] = {"go_sha": SHA1}
        gh = FakeGh([])
        self.assertEqual(poll_heads(state, gh=gh), {})
        self.assertEqual(gh.calls, [])

    def test_synced_again_for_the_next_go(self):
        self.go_int()
        gh = FakeGh({"integration/x": [NO_PR]}, branches={"integration/x": [SHA1]})
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA1}")
        with locked(self.dir) as state:
            record_synced(state, "int", SHA1)
            go(self.dir, state, "int", SHA2, self.clock.now())
        self.assert_quiet(gh)  # the branch is still at the first sha
        gh.branches["integration/x"] = [SHA2]
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA2}")

    def test_synced_again_when_a_redo_is_followed_by_a_new_go_of_the_same_sha(self):
        self.go_int()
        gh = FakeGh({"integration/x": [NO_PR]}, branches={"integration/x": [SHA1]})
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA1}")
        with locked(self.dir) as state:
            redo(self.dir, state, "int", SHA1, "rebase again")
            go(self.dir, state, "int", SHA1, self.clock.now())
        self.assertNotIn("synced_sha", load(self.dir)["marks"]["int"])
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA1}")

    def test_no_synced_while_the_branch_is_behind_the_go_and_then_stuck(self):
        self.go_int()
        gh = FakeGh({"integration/x": [NO_PR]}, branches={"integration/x": [SHA2]})
        self.assertEqual(self.wait(gh, sleeps=400), "STUCK int - no-push")

    def test_one_branch_head_call_per_poll(self):
        self.go_int()
        gh = FakeGh({"integration/x": [NO_PR]}, branches={"integration/x": [SHA2]})
        self.assert_quiet(gh, sleeps=130)  # about 11 polls
        self.assertGreaterEqual(gh.count(["pr", "list"]), 10)
        self.assertEqual(len(gh.branch_calls()), gh.count(["pr", "list"]))
        self.assertEqual(gh.branch_calls()[0], ["api", "repos/o/r/branches/integration/x", "--jq", ".commit.sha"])

    def test_no_branch_head_call_without_a_go(self):
        gh = FakeGh({"integration/x": [PR7]}, {7: [make_pr(head=SHA1, checks=[check_run(status="IN_PROGRESS")])]})
        self.assert_quiet(gh)
        self.assertEqual(gh.branch_calls(), [])

    def test_no_branch_head_call_once_the_go_is_synced(self):
        self.go_int()
        gh = FakeGh({"integration/x": [NO_PR]}, branches={"integration/x": [SHA1]})
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA1}")
        with locked(self.dir) as state:
            record_synced(state, "int", SHA1)
        calls = len(gh.branch_calls())
        self.assert_quiet(gh)
        self.assertEqual(len(gh.branch_calls()), calls)

    def test_synced_comes_before_ready_for_the_final_pr(self):
        self.go_int()
        gh = FakeGh({"integration/x": [PR7]}, {7: [make_pr(head=SHA1)]}, branches={"integration/x": [SHA1]})
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA1}")
        with locked(self.dir) as state:
            record_synced(state, "int", SHA1)
        self.assertEqual(self.wait(gh), f"READY int 7 {SHA1}")

    def test_final_ready_for_an_owner_merged_final_pr_and_no_remind(self):
        self.make_run(final_merge="owner")
        gh = FakeGh({"integration/x": [PR7]}, {7: [make_pr(head=SHA1)]})
        self.assertEqual(self.wait(gh), f"FINAL-READY int 7 {SHA1}")
        self.assertEqual(load(self.dir)["marks"]["int"]["ready_head"], f"7 {SHA1}")
        self.assert_quiet(gh, sleeps=500)  # past remind_seconds
        self.assertNotIn("remind_head", load(self.dir)["marks"]["int"])

    def test_ready_for_a_manager_merged_final_pr_still_reminds(self):
        gh = FakeGh({"integration/x": [PR7]}, {7: [make_pr(head=SHA1)]})
        self.assertEqual(self.wait(gh), f"READY int 7 {SHA1}")
        self.assertEqual(self.wait(gh, sleeps=500), f"REMIND int 7 {SHA1}")

    def test_no_final_ready_for_a_new_head_until_confirmed(self):
        self.make_run(final_merge="owner")
        gh = FakeGh({"integration/x": [PR7]}, {7: [make_pr(head=SHA1)]})
        self.assertEqual(self.wait(gh), f"FINAL-READY int 7 {SHA1}")
        gh.polls[7] = [make_pr(head=SHA2)]
        self.assertEqual(self.wait(gh), f"FINAL-READY int 7 {SHA2}")

    def test_no_final_ready_or_ready_while_a_unit_is_late(self):
        running = make_pr(head=HEAD_B, checks=[check_run(status="IN_PROGRESS")])
        for final_merge in ("manager", "owner"):
            with self.subTest(final_merge=final_merge):
                self.make_run(final_merge=final_merge, units=("a",))
                gh = FakeGh({"integration/x": [PR7], "feat/a": [PR8]}, {7: [make_pr(head=SHA1)], 8: [running]})
                self.assert_quiet(gh, sleeps=100)
                with locked(self.dir) as state:
                    record_merged(state, "a", 8, more=False)
                gh.polls[8] = [make_pr(state="MERGED", head=HEAD_B)]
                gh.pr_list["feat/a"] = [NO_PR]  # a merged PR is no longer open on its branch
                line = self.wait(gh)
                self.assertEqual(line.split()[:3], ["FINAL-READY" if final_merge == "owner" else "READY", "int", "7"])

    def test_no_ready_for_a_unit_while_the_integration_sync_is_in_flight(self):
        self.make_run(queue_mode="parallel", units=("a",))
        self.go_int()
        gh = FakeGh(
            {"integration/x": [NO_PR], "feat/a": [PR8]},
            {8: [make_pr(head=HEAD_B, base="integration/x")]},
            branches={"integration/x": [SHA2]},
        )
        self.assert_quiet(gh, sleeps=100)
        with locked(self.dir) as state:
            record_synced(state, "int", SHA1)
        self.assertEqual(self.wait(gh), f"READY a 8 {HEAD_B}")

    def test_a_unit_ready_before_a_sync_is_ready_again_once_it_lands(self):
        self.make_run(queue_mode="parallel", units=("a",))
        gh = FakeGh(
            {"integration/x": [NO_PR], "feat/a": [PR8]},
            {8: [make_pr(head=HEAD_B, base="integration/x")]},
            branches={"integration/x": [SHA1]},
        )
        self.assertEqual(self.wait(gh), f"READY a 8 {HEAD_B}")
        self.go_int()
        self.assertEqual(self.wait(gh), f"SYNCED int {SHA1}")
        with locked(self.dir) as state:
            record_synced(state, "int", SHA1)
        self.assertEqual(self.wait(gh), f"READY a 8 {HEAD_B}")  # not a REMIND half an hour on

    def append_request(self, text):
        with open(self.dir / "requests.log", "a", encoding="utf-8") as f:
            f.write(text)

    def test_a_syncing_line_holds_unit_merges_until_the_push_request(self):
        self.make_run(queue_mode="parallel", units=("a",))
        self.append_request(f"int syncing {SHA1} integration/x\n")
        gh = FakeGh({"integration/x": [NO_PR], "feat/a": [PR8]}, {8: [make_pr(head=HEAD_B, base="integration/x")]})
        self.assert_quiet(gh, sleeps=100)
        self.assertEqual(load(self.dir)["marks"]["int"]["syncing"]["sha"], SHA1)
        self.append_request(f"int push {SHA2} integration/x\n")
        self.assertEqual(self.wait(gh), f"REQUEST int {SHA2} integration/x")
        self.assertNotIn("syncing", load(self.dir)["marks"]["int"])
        with locked(self.dir) as state:
            redo(self.dir, state, "int", SHA2, "nothing to push")
        self.assertEqual(self.wait(gh), f"READY a 8 {HEAD_B}")

    def test_a_syncing_line_from_another_unit_is_a_bad_line(self):
        self.make_run(units=("a",))
        self.append_request(f"a syncing {SHA1} feat/a\n")
        gh = FakeGh({"integration/x": [NO_PR], "feat/a": [NO_PR]})
        self.assert_quiet(gh)
        state = load(self.dir)
        self.assertEqual(state["bad_requests"], [f"a syncing {SHA1} feat/a"])
        self.assertNotIn("syncing", state["marks"].get("a", {}))

    def test_a_sync_with_no_push_request_is_stuck_once(self):
        gh = FakeGh({"integration/x": [NO_PR]})
        self.assert_quiet(gh, sleeps=1)
        self.append_request(f"int syncing {SHA1} integration/x\n")
        read_at = self.clock.now()  # the next wait step reads the line at this time
        self.assertEqual(self.wait(gh, sleeps=900), "STUCK int - syncing")
        self.assertGreaterEqual(self.clock.now() - read_at, 3600)
        self.assertLess(self.clock.now() - read_at, 3600 + 10)
        self.assert_quiet(gh, sleeps=100)
        self.assertIn("syncing", load(self.dir)["marks"]["int"])  # it still holds unit merges

    def test_no_ready_for_a_unit_pr_on_the_wrong_base(self):
        self.make_run(queue_mode="parallel", units=("a",))
        gh = FakeGh({"integration/x": [NO_PR], "feat/a": [PR8]}, {8: [make_pr(head=HEAD_B)]})
        self.assert_quiet(gh, sleeps=100)
        self.assertEqual(load(self.dir)["marks"]["a"]["base"], "main")
        gh.polls[8] = [make_pr(head=HEAD_B, base="integration/x")]
        self.assertEqual(self.wait(gh), f"READY a 8 {HEAD_B}")

    def test_no_final_ready_for_a_final_pr_on_the_wrong_base(self):
        self.make_run(final_merge="owner")
        gh = FakeGh({"integration/x": [PR7]}, {7: [make_pr(head=SHA1, base="integration/x")]})
        self.assert_quiet(gh, sleeps=100)
        gh.polls[7] = [make_pr(head=SHA1)]
        self.assertEqual(self.wait(gh), f"FINAL-READY int 7 {SHA1}")

    def test_an_orphan_holds_the_final_pr_until_it_merges(self):
        self.make_run(units=("a",))
        with locked(self.dir) as state:
            record_merged(state, "a", 8, more=False)
        # The orphan shows up on the poll that confirms the final PR: it is reported first, and then holds it.
        gh = FakeGh({"integration/x": [PR7], "feat/a": [NO_PR, PR9]}, {7: [make_pr(head=SHA1)]})
        self.assertEqual(self.wait(gh), "ORPHAN a 9")
        self.assert_quiet(gh, sleeps=100)
        with locked(self.dir) as state:
            record_merged(state, "a", 9, more=False)
        gh.pr_list["feat/a"] = [NO_PR]
        self.assertEqual(self.wait(gh), f"READY int 7 {SHA1}")


class GhFailureTests(PrTestCase):
    def test_requests_reported_while_gh_fails(self):
        gh = FakeGh({"feat/a": [GhError("boom")]})

        def hook(count):
            if self.clock.t - start >= 540:  # the tenth poll is due
                append(self.dir, f"a push {HEAD_B} feat/a\n")

        start = self.clock.t
        self.clock.hook = hook
        self.assertEqual(self.wait(gh, sleeps=200), f"REQUEST a {HEAD_B} feat/a")
        self.assertEqual(gh.count(["pr", "list"]), 9)

    def test_error_after_ten_failures(self):
        gh = FakeGh({"feat/a": [GhError("boom\nsecond line")]})
        line = self.wait(gh, sleeps=200)
        self.assertTrue(line.startswith("ERROR"), line)
        self.assertIn("boom second line", line)
        self.assertEqual(gh.count(["pr", "list"]), 10)

    def test_successful_poll_resets_failure_count(self):
        boom = GhError("boom")
        gh = FakeGh({"feat/a": [PR7]}, {7: [boom] * 9 + [make_pr(checks=RUNNING)] + [boom]})
        # 9 failures, a success, then the tenth failure in a row on the 20th poll.
        self.assertEqual(self.wait(gh, sleeps=400).split()[0], "ERROR")
        self.assertEqual(gh.count(["api", "graphql"]), 20)


class PollTests(PrTestCase):
    def test_poll_units_records_found_pr_and_head(self):
        self.add_b()
        with locked(self.dir) as state:
            record_merged(state, "b", 8, more=False)
            polled = poll_units(state, gh=self.gh_a(make_pr(checks=RUNNING)))
            self.assertEqual(list(polled), ["a"])
            self.assertEqual(polled["a"].head, HEAD_A)
            self.assertEqual(state["units"]["a"]["prs"], {"7": "OPEN"})
            self.assertEqual(state["marks"]["a"]["pr"], 7)
            self.assertEqual(state["marks"]["a"]["head"], HEAD_A)

    def test_recorded_open_pr_is_polled_without_a_search(self):
        gh = self.gh_a(make_pr(checks=RUNNING))
        self.assert_quiet(gh, sleeps=30)
        self.assertEqual(gh.count(["pr", "list"]), 1)
        self.assertEqual(gh.count(["api", "graphql"]), 3)

    def test_lock_is_free_during_gh_calls(self):
        inner = self.gh_a(make_pr())

        def gh(args):
            assert_unlocked(self.dir)
            return inner(args)

        self.assertEqual(self.wait(gh), f"READY a 7 {HEAD_A}")


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class MergeQueueWatchTest(unittest.TestCase):
    """A merge-queue run with unit u1 open as PR 7."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "run"
        init_run(
            self.dir,
            repo="o/r",
            base="main",
            method=None,
            wip=None,
            queue_mode="merge-queue",
            merge_queue="squash",
            now=NOW,
        )
        self.clock = StopClock(limit=0)
        self.t0 = self.clock.now()
        with locked(self.dir) as state:
            add_unit(state, "u1", prereqs=None, branch="feat/u1", worktree=None, specs=None)

    def wait(self, *polls, sleeps=40, **timings):
        gh = FakeGh({"feat/u1": [PR7]}, {7: list(polls)})
        self.clock.allow(sleeps)
        return wait(self.dir, gh=gh, sleep=self.clock.sleep, now=self.clock.now, **timings)

    def assert_quiet(self, *polls, sleeps=40, **timings):
        with self.assertRaises(Timeout):
            self.wait(*polls, sleeps=sleeps, **timings)

    def enqueue(self, head=HEAD_A):
        with locked(self.dir) as state:
            record_enqueued(state, "u1", 7, head, self.clock.now())

    def test_behind_never_reported(self):
        self.assert_quiet(
            make_pr(merge="BEHIND", checks=[check_run(status="IN_PROGRESS", conclusion=None)]), sleeps=400
        )

    def test_ready_when_behind(self):
        self.assertEqual(self.wait(make_pr(merge="BEHIND")), f"READY u1 7 {HEAD_A}")

    def test_no_ready_while_enqueued(self):
        self.enqueue()
        self.assert_quiet(make_pr(in_queue=True), sleeps=400)

    def test_dequeued_after_confirm(self):
        self.enqueue()
        removed = ("failed_checks", iso(self.clock.now() + 5))
        self.assertEqual(self.wait(make_pr(removed=removed)), "DEQUEUED u1 7 aaaaaaa ci-failed")
        self.assertGreaterEqual(self.clock.t - self.t0, 30)

    def test_older_removal_reason_not_used(self):
        self.clock.t += 1000
        self.t0 = self.clock.t
        self.enqueue()
        removed = ("failed_checks", iso(self.clock.now() - 500))
        self.assertEqual(self.wait(make_pr(removed=removed)), "DEQUEUED u1 7 aaaaaaa unknown")

    def test_removal_just_before_the_enqueue_keeps_its_reason(self):
        self.enqueue()
        removed = ("failed_checks", iso(self.clock.now() - 30))
        self.assertEqual(self.wait(make_pr(removed=removed)), "DEQUEUED u1 7 aaaaaaa ci-failed")

    def test_dequeued_without_removal_event_is_unknown(self):
        self.enqueue()
        self.assertEqual(self.wait(make_pr()), "DEQUEUED u1 7 aaaaaaa unknown")
        self.assertIsNone(load(self.dir)["units"]["u1"]["merge_queue"])
        self.assertNotIn("dequeue_seen", load(self.dir)["marks"]["u1"])

    def test_one_poll_out_of_queue_is_not_dequeued(self):
        self.enqueue()
        self.assert_quiet(make_pr(), make_pr(in_queue=True), sleeps=60, poll_seconds=30)
        self.assertEqual(load(self.dir)["units"]["u1"]["merge_queue"]["pr"], 7)

    def test_poll_taken_before_the_enqueue_does_not_start_the_confirm(self):
        self.clock.t += 100
        self.enqueue()  # the entry is stamped after the poll below
        with locked(self.dir) as state:
            state["units"]["u1"]["merge_queue"]["at"] += 50
        self.assert_quiet(make_pr(), sleeps=4)
        self.assertNotIn("dequeue_seen", load(self.dir)["marks"]["u1"])

    def test_go_then_the_pushed_head_leaves_the_entry_due_until_mq_remove(self):
        self.enqueue()
        self.assert_quiet(make_pr(in_queue=True), sleeps=5)
        with locked(self.dir) as state:
            go(self.dir, state, "u1", HEAD_B, self.clock.now())
        # The child pushes before the manager's mq-remove: the watcher sees the new head and drops go_head.
        self.assert_quiet(make_pr(head=HEAD_B), make_pr(head=HEAD_B), sleeps=400)
        state = load(self.dir)
        self.assertEqual(dequeue_due(state, "u1"), "head moved")
        self.assertEqual(state["units"]["u1"]["merge_queue"]["head"], HEAD_A)
        with locked(self.dir) as state:
            record_dequeued(state, "u1")
        self.assertEqual(dequeue_due(load(self.dir), "u1"), None)
        self.assertEqual(self.wait(make_pr(head=HEAD_B), sleeps=400), f"READY u1 7 {HEAD_B}")

    def test_reenqueue_restarts_the_confirm(self):
        self.enqueue()
        self.assert_quiet(make_pr(), sleeps=4)  # first out-of-queue poll seen, not yet confirmed
        with locked(self.dir) as state:
            record_dequeued(state, "u1")
        self.clock.t += 20
        self.enqueue()
        self.assert_quiet(make_pr(), sleeps=4)  # 20 s since the re-enqueue's first poll: still unconfirmed
        self.assertEqual(self.wait(make_pr()), "DEQUEUED u1 7 aaaaaaa unknown")

    def test_replacement_pr_is_not_reported_under_the_old_number(self):
        self.enqueue()
        gh = FakeGh({"feat/u1": [PR8]}, {8: [make_pr()]})
        with locked(self.dir) as state:
            state["units"]["u1"]["prs"] = {"8": "OPEN"}
        self.clock.allow(40)
        with self.assertRaises(Timeout):
            wait(self.dir, gh=gh, sleep=self.clock.sleep, now=self.clock.now)

    def test_behind_reported_for_a_pr_not_into_base(self):
        poll = make_pr(base="int/x", merge="BEHIND", checks=[check_run(status="IN_PROGRESS", conclusion=None)])
        self.assertEqual(self.wait(poll), f"BEHIND u1 7 {HEAD_A}")

    def test_record_dequeued_lets_the_same_head_be_ready_again(self):
        self.assertEqual(self.wait(make_pr()), f"READY u1 7 {HEAD_A}")
        self.enqueue()
        with locked(self.dir) as state:
            record_dequeued(state, "u1")
        self.assertEqual(self.wait(make_pr()), f"READY u1 7 {HEAD_A}")

    def test_dequeued_resets_ready_so_no_remind_for_the_old_head(self):
        self.assertEqual(self.wait(make_pr()), f"READY u1 7 {HEAD_A}")
        self.enqueue()
        self.assertEqual(self.wait(make_pr()), "DEQUEUED u1 7 aaaaaaa unknown")
        marks = load(self.dir)["marks"]["u1"]
        self.assertNotIn("ready_head", marks)
        self.assertEqual(self.wait(make_pr(), sleeps=400), f"READY u1 7 {HEAD_A}")

    def test_new_head_is_not_a_removal(self):
        self.enqueue()
        self.assert_quiet(make_pr(head=HEAD_B))

    def test_own_removal_not_reported(self):
        self.enqueue()
        with locked(self.dir) as state:
            hold(self.dir, state, "u1", "owner question", self.clock.now())
        self.assert_quiet(make_pr())

    def test_merged_after_enqueue(self):
        self.enqueue()
        self.assertEqual(self.wait(make_pr(state="MERGED")), "MERGED u1 7")
        self.assert_quiet(make_pr(state="MERGED"))

    def test_stalled_names_merge_queue(self):
        self.enqueue()
        self.assertEqual(self.wait(make_pr(in_queue=True), sleeps=3000), "STALLED u1 7 head=aaaaaaa in-merge-queue")

    def test_serial_run_unchanged(self):
        with locked(self.dir) as state:
            state["queue_mode"] = "serial"
            go(self.dir, state, "u1", HEAD_A, self.clock.now())
            state["marks"]["u1"].pop("go_head", None)
        self.assertEqual(self.wait(make_pr(merge="BEHIND", checks=RUNNING)), f"BEHIND u1 7 {HEAD_A}")


class NextPollAtTest(unittest.TestCase):
    def due(self, marks, polled_at=100.0):
        return _next_poll_at({"marks": marks}, polled_at, 60.0, 30.0)

    def test_no_confirm_waits_the_poll_period(self):
        self.assertEqual(self.due({"u1": {}}), 160.0)

    def test_wakes_for_a_ready_confirm(self):
        self.assertEqual(self.due({"u1": {"candidate": {"key": "k", "at": 100.0}}}), 130.0)

    def test_wakes_for_a_dequeued_confirm(self):
        self.assertEqual(self.due({"u1": {"dequeue_seen": {"key": "k", "at": 100.0}}}), 130.0)

    def test_the_earliest_confirm_wins(self):
        marks = {
            "u1": {"dequeue_seen": {"key": "k", "at": 100.0}},
            "u2": {"candidate": {"key": "k", "at": 110.0}},
        }
        self.assertEqual(self.due(marks), 130.0)

    def test_a_confirm_time_already_past_is_ignored(self):
        self.assertEqual(self.due({"u1": {"dequeue_seen": {"key": "k", "at": 50.0}}}), 160.0)


if __name__ == "__main__":
    unittest.main()
