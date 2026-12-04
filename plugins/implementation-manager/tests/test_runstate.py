"""Tests for run state: init, locking, units, gates and the WIP limit."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import helpers  # puts the scripts dir on sys.path
import runstate
from runstate import (
    RunError,
    add_unit,
    all_stopped,
    dequeue_due,
    empty_items,
    enqueue,
    final_due,
    go,
    has_open_pr,
    hold,
    init_run,
    integration_block,
    integration_unit,
    late_units,
    load,
    locked,
    mergeable,
    open_final,
    open_gate,
    openable,
    pr_base,
    pushes_parallel,
    queue_head,
    queue_order,
    record_closed,
    record_dequeued,
    record_enqueued,
    record_merged,
    record_synced,
    redo,
    release,
    reportable,
    set_option,
    stop_gate,
    sync_in_flight,
    unit_base,
    wrong_base,
    yield_slot,
)

NOW = 1000.0
SHA1 = "1" * 40
SHA2 = "2" * 40
EMPTY_ITEMS = {"list": [], "current": None, "sticky": None, "resume": None, "seq": 0, "counters": {}}


def add(state, name, prereqs=(), specs=False, after=(), title=None):
    add_unit(
        state, name, prereqs=list(prereqs), branch=None, worktree=None, specs=specs, after=list(after), title=title
    )


class RunStateTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "run"

    def init(self, wip=None, queue_mode="serial"):
        return init_run(self.dir, repo="o/r", base="main", method="merge", wip=wip, queue_mode=queue_mode, now=NOW)

    def open_unit(self, state, name):
        open_gate(self.dir, state, name, NOW)


class InitTests(RunStateTestCase):
    def test_init_creates_files(self):
        state = self.init()
        for name in ("run.json", "requests.log", "pushes.log", "gates.log"):
            self.assertTrue((self.dir / name).exists())
        self.assertEqual(state["slot"], None)

    def test_init_writes_the_documented_shape(self):
        self.init()
        self.assertEqual(
            json.loads((self.dir / "run.json").read_text()),
            {
                "version": 1,
                "repo": "o/r",
                "base": "main",
                "method": "merge",
                "queue_mode": "serial",
                "wip": None,
                "units": {},
                "slot": None,
                "queue": [],
                "pending": [],
                "bad_requests": [],
                "requests_offset": 0,
                "marks": {},
                "items": EMPTY_ITEMS,
                "compact_asked": None,
                "check": None,
                "manager": None,
                "merge_queue": None,
            },
        )

    def test_init_has_empty_items(self):
        state = self.init()
        self.assertEqual(state["items"], EMPTY_ITEMS)
        self.assertEqual(empty_items(), EMPTY_ITEMS)

    def test_empty_items_is_a_fresh_dict_each_call(self):
        first = empty_items()
        first["list"].append(1)
        self.assertEqual(empty_items()["list"], [])

    def test_load_backfills_items_and_generation(self):
        # a 0.7 run.json: no items key, a unit without generation
        self.init()
        raw = json.loads((self.dir / "run.json").read_text())
        del raw["items"]
        raw["units"]["a"] = {"order": 0, "prereqs": [], "worktree": None, "specs": False}
        (self.dir / "run.json").write_text(json.dumps(raw))
        state = load(self.dir)
        self.assertEqual(state["items"], EMPTY_ITEMS)
        self.assertEqual(state["units"]["a"]["generation"], 1)

    def test_load_backfills_manager_and_spec(self):
        self.init()
        raw = json.loads((self.dir / "run.json").read_text())
        del raw["manager"]
        raw["units"]["a"] = {"order": 0, "prereqs": [], "worktree": None, "specs": False}
        (self.dir / "run.json").write_text(json.dumps(raw))
        state = load(self.dir)
        self.assertIsNone(state["manager"])
        self.assertIsNone(state["units"]["a"]["spec"])

    def test_load_keeps_stored_items_and_generation(self):
        self.init()
        raw = json.loads((self.dir / "run.json").read_text())
        raw["items"]["seq"] = 3
        raw["units"]["a"] = {"order": 0, "generation": 4}
        (self.dir / "run.json").write_text(json.dumps(raw))
        state = load(self.dir)
        self.assertEqual(state["items"]["seq"], 3)
        self.assertEqual(state["units"]["a"]["generation"], 4)

    def test_init_refuses_existing_run(self):
        self.init()
        with self.assertRaises(RunError):
            self.init()

    def test_init_rejects_bad_options(self):
        with self.assertRaises(RunError):
            init_run(self.dir, repo="o/r", base="main", method="ff", wip=None, queue_mode="serial", now=NOW)
        with self.assertRaises(RunError):
            init_run(self.dir, repo="o/r", base="main", method="merge", wip=None, queue_mode="both", now=NOW)
        with self.assertRaises(RunError):
            init_run(self.dir, repo="o/r", base="main", method="merge", wip=0, queue_mode="serial", now=NOW)


CHILD_HOLDS_LOCK = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from runstate import add_unit, locked
with locked(Path(sys.argv[2])) as state:
    add_unit(state, "child", prereqs=[], branch=None, worktree=None, specs=False)
    print("held", flush=True)
    time.sleep(float(sys.argv[3]))
"""


CHILD_HOLDS_FILE = """
import sys, time
f = open(sys.argv[1], encoding="utf-8")
print("open", flush=True)
time.sleep(float(sys.argv[2]))
"""


class WindowsSharingTests(RunStateTestCase):
    """Windows refuses to replace or open a file another process is reading or replacing; retry for a while."""

    def test_write_waits_out_a_reader_holding_run_json(self):
        self.init()
        reader = subprocess.Popen(
            [sys.executable, "-c", CHILD_HOLDS_FILE, str(self.dir / "run.json"), "0.5"],
            stdout=subprocess.PIPE,
            encoding="utf-8",
        )
        self.addCleanup(reader.wait)
        self.assertEqual(reader.stdout.readline().strip(), "open")
        with locked(self.dir) as state:
            add(state, "a")
        reader.stdout.close()
        self.assertIn("a", load(self.dir)["units"])

    def flaky(self, real, failures):
        calls = []

        def call(*args, **kwargs):
            calls.append(args)
            if len(calls) <= failures:
                raise PermissionError(13, "Access is denied")
            return real(*args, **kwargs)

        return call, calls

    def test_replace_and_open_retry_a_permission_error(self):
        self.init()
        replace, replaced = self.flaky(os.replace, 2)
        with mock.patch.object(runstate, "_RETRY_SHARING", True), mock.patch.object(runstate.time, "sleep"):
            with mock.patch.object(runstate.os, "replace", replace), locked(self.dir) as state:
                add(state, "a")
            self.assertEqual(len(replaced), 3)
            opener, opened = self.flaky(open, 2)
            with mock.patch("runstate.open", opener, create=True):
                self.assertIn("a", load(self.dir)["units"])
            self.assertEqual(len(opened), 3)

    def test_retry_gives_up_after_its_window(self):
        self.init()
        replace, replaced = self.flaky(os.replace, 10_000)
        with mock.patch.object(runstate, "_RETRY_SHARING", True), mock.patch.object(runstate.time, "sleep"):
            with mock.patch.object(runstate.os, "replace", replace), self.assertRaises(PermissionError):
                with locked(self.dir) as state:
                    add(state, "a")
        self.assertEqual(len(replaced), runstate.SHARING_TRIES)

    def test_no_retry_off_windows(self):
        self.init()
        replace, replaced = self.flaky(os.replace, 1)
        with mock.patch.object(runstate, "_RETRY_SHARING", False):
            with mock.patch.object(runstate.os, "replace", replace), self.assertRaises(PermissionError):
                with locked(self.dir) as state:
                    add(state, "a")
        self.assertEqual(len(replaced), 1)


class LockedTests(RunStateTestCase):
    def test_second_process_waits_for_the_lock(self):
        # 12 s is past the ~10 s that msvcrt.LK_LOCK retries before it raises on Windows.
        self.init()
        child = subprocess.Popen(
            [sys.executable, "-c", CHILD_HOLDS_LOCK, str(helpers.SCRIPTS_DIR), str(self.dir), "12"],
            stdout=subprocess.PIPE,
            encoding="utf-8",
        )
        self.addCleanup(child.wait)
        self.assertEqual(child.stdout.readline().strip(), "held")
        started = time.monotonic()
        with locked(self.dir) as state:
            waited = time.monotonic() - started
            self.assertIn("child", state["units"])  # the child's write landed before this entry
        child.stdout.close()
        self.assertEqual(child.wait(), 0)
        self.assertGreater(waited, 10)

    def test_locked_releases_the_lock_before_the_file_closes(self):
        self.init()
        open_at_release = []
        real_unlock = runstate._unlock

        def unlock(f):
            open_at_release.append(not f.closed)
            real_unlock(f)

        with mock.patch.object(runstate, "_unlock", unlock):
            with locked(self.dir) as state:
                add(state, "a")
            with self.assertRaises(ValueError):
                with locked(self.dir):
                    raise ValueError("boom")
        self.assertEqual(open_at_release, [True, True])

    @unittest.skipUnless(os.name == "nt", "msvcrt locking exists only on Windows")
    def test_lock_retries_only_while_another_process_holds_it(self):
        held = OSError(errno.EDEADLOCK, "Resource deadlock avoided")
        with tempfile.TemporaryFile() as f:
            with mock.patch.object(runstate.msvcrt, "locking", side_effect=[held, held, None]) as locking:
                runstate._lock(f)
            self.assertEqual(locking.call_count, 3)
            refused = OSError(errno.EACCES, "Permission denied")
            with mock.patch.object(runstate.msvcrt, "locking", side_effect=[refused]):
                with self.assertRaises(OSError):
                    runstate._lock(f)

    def test_answers_are_logged_with_lf_line_endings(self):
        self.init()
        with locked(self.dir) as state:
            add(state, "a")
            go(self.dir, state, "a", SHA1, NOW)
            redo(self.dir, state, "a", SHA1, "fix the test")
        data = (self.dir / "pushes.log").read_bytes()
        self.assertEqual(data, f"a go {SHA1}\na redo {SHA1} fix the test\n".encode())

    def test_locked_writes_on_normal_exit(self):
        self.init()
        with locked(self.dir) as state:
            add(state, "a")
        self.assertIn("a", load(self.dir)["units"])
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

    def test_locked_writes_atomically_and_not_on_error(self):
        self.init()
        before = (self.dir / "run.json").read_text()
        with self.assertRaises(ValueError):
            with locked(self.dir) as state:
                add(state, "a")
                raise ValueError("boom")
        self.assertEqual((self.dir / "run.json").read_text(), before)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.name.endswith(".tmp")), [])

    def test_locked_without_a_run_is_an_error(self):
        with self.assertRaises(RunError):
            with locked(self.dir):
                pass

    def test_load_refuses_a_run_json_of_the_wrong_shape(self):
        self.init()
        good = json.loads((self.dir / "run.json").read_text())
        for bad in ({}, [], "x", {**good, "version": 2}, {k: v for k, v in good.items() if k != "units"}):
            with self.subTest(bad=bad):
                (self.dir / "run.json").write_text(json.dumps(bad))
                with self.assertRaises(RunError) as caught:
                    load(self.dir)
                self.assertIn("run.json", str(caught.exception))

    def test_run_json_is_pretty_printed(self):
        self.init()
        self.assertIn("\n  ", (self.dir / "run.json").read_text())


class UnitTests(RunStateTestCase):
    def test_add_unit_defaults_and_order(self):
        state = self.init()
        add(state, "a")
        add_unit(state, "b", prereqs=["a"], branch="feat/b", worktree="/w/b", specs=True)
        self.assertEqual(
            state["units"]["a"],
            {
                "order": 0,
                "prereqs": [],
                "after": [],
                "hold": None,
                "title": None,
                "branch": None,
                "worktree": None,
                "specs": False,
                "gate": "closed",
                "gate_at": None,
                "done": False,
                "prs": {},
                "generation": 1,
                "spec": None,
                "merge_queue": None,
            },
        )
        self.assertEqual(state["units"]["b"]["order"], 1)
        self.assertEqual(state["units"]["b"]["prereqs"], ["a"])
        self.assertEqual(state["units"]["b"]["branch"], "feat/b")
        self.assertTrue(state["units"]["b"]["specs"])

    def test_add_unit_update_keeps_none_fields_and_order(self):
        state = self.init()
        add_unit(state, "a", prereqs=[], branch="x", worktree="/w", specs=False)
        add(state, "b")
        add_unit(state, "a", prereqs=["b"], branch=None, worktree=None, specs=False)
        unit = state["units"]["a"]
        self.assertEqual((unit["branch"], unit["worktree"], unit["prereqs"], unit["order"]), ("x", "/w", ["b"], 0))

    def test_worktree_change_bumps_generation(self):
        state = self.init()
        add_unit(state, "a", prereqs=None, branch=None, worktree=None, specs=None)
        self.assertEqual(state["units"]["a"]["generation"], 1)
        add_unit(state, "a", prereqs=None, branch=None, worktree="/w1", specs=None)
        self.assertEqual(state["units"]["a"]["generation"], 1)  # first recording
        add_unit(state, "a", prereqs=None, branch=None, worktree="/w1", specs=None)
        self.assertEqual(state["units"]["a"]["generation"], 1)  # same path
        add_unit(state, "a", prereqs=None, branch=None, worktree=None, specs=None)
        self.assertEqual(state["units"]["a"]["generation"], 1)  # worktree not given
        add_unit(state, "a", prereqs=None, branch=None, worktree="/w2", specs=None)
        self.assertEqual(state["units"]["a"]["generation"], 2)

    def test_worktree_paths_are_compared_normalized(self):
        state = self.init()
        add_unit(state, "a", prereqs=None, branch=None, worktree="/w/a", specs=None)
        for same in ("/w/a/", "/w//a", "/w/./a"):
            add_unit(state, "a", prereqs=None, branch=None, worktree=same, specs=None)
            self.assertEqual(state["units"]["a"]["generation"], 1, same)
        add_unit(state, "a", prereqs=None, branch=None, worktree="/w/a2/", specs=None)
        self.assertEqual(state["units"]["a"]["generation"], 2)

    def test_new_unit_with_a_worktree_starts_at_generation_one(self):
        state = self.init()
        add_unit(state, "a", prereqs=None, branch=None, worktree="/w1", specs=None)
        self.assertEqual(state["units"]["a"]["generation"], 1)

    def test_unknown_prereq_rejected(self):
        state = self.init()
        with self.assertRaises(RunError):
            add(state, "a", prereqs=["nope"])
        self.assertNotIn("a", state["units"])

    def test_bad_unit_name_rejected(self):
        state = self.init()
        for name in ("a b", "-x", "", "a/b", "1.2", "a.b"):
            with self.assertRaises(RunError, msg=name):
                add(state, name)

    def test_unit_name_charset_accepted(self):
        state = self.init()
        add(state, "1-2a_B")
        self.assertIn("1-2a_B", state["units"])


class OptionTests(RunStateTestCase):
    def test_set_wip_and_queue(self):
        state = self.init()
        set_option(state, "wip", "3")
        self.assertEqual(state["wip"], 3)
        set_option(state, "wip", "none")
        self.assertIsNone(state["wip"])
        set_option(state, "queue", "parallel", "none")
        self.assertEqual(state["queue_mode"], "parallel")

    def test_bad_options_rejected(self):
        state = self.init()
        for key, value in (("wip", "0"), ("wip", "x"), ("wip", "-1"), ("queue", "fast"), ("color", "red")):
            with self.assertRaises(RunError, msg=f"{key}={value}"):
                set_option(state, key, value)


class OpenableTests(RunStateTestCase):
    def test_openable_respects_prereqs_and_order(self):
        state = self.init()
        add(state, "a")
        add(state, "b", ["a"])
        add(state, "c")
        self.assertEqual(openable(state), ["a", "c"])

    def test_openable_after_prereq_done(self):
        state = self.init()
        add(state, "a")
        add(state, "b", ["a"])
        self.open_unit(state, "a")
        state["units"]["a"]["done"] = True
        self.assertEqual(openable(state), ["b"])

    def test_openable_respects_wip(self):
        state = self.init(wip=2)
        for name in "abc":
            add(state, name)
        self.open_unit(state, "a")
        self.assertEqual(openable(state), ["b"])

    def test_done_units_free_wip(self):
        state = self.init(wip=1)
        add(state, "a")
        add(state, "b")
        self.open_unit(state, "a")
        state["units"]["a"]["done"] = True
        self.assertEqual(openable(state), ["b"])

    def test_specs_unit_not_counted_toward_wip(self):
        state = self.init(wip=1)
        add(state, "s", specs=True)
        add(state, "a")
        self.open_unit(state, "s")
        self.assertEqual(openable(state), ["a"])

    def test_specs_unit_is_never_cut(self):
        state = self.init(wip=1)
        add(state, "a")
        add(state, "s", specs=True)
        add(state, "b")
        self.open_unit(state, "a")
        self.assertEqual(openable(state), ["s"])

    def test_specs_unit_does_not_use_up_free_wip(self):
        state = self.init(wip=1)
        add(state, "s", specs=True)
        add(state, "a")
        add(state, "b")
        self.assertEqual(openable(state), ["s", "a"])

    def test_no_limit_is_unbounded(self):
        state = self.init()
        for name in "abcde":
            add(state, name)
        self.assertEqual(openable(state), list("abcde"))

    def test_lowering_wip_closes_nothing(self):
        state = self.init(wip=3)
        for name in "abc":
            add(state, name)
            self.open_unit(state, name)
        set_option(state, "wip", "1")
        self.assertEqual([state["units"][n]["gate"] for n in "abc"], ["open"] * 3)
        self.assertEqual(openable(state), [])

    def test_open_units_are_not_openable(self):
        state = self.init()
        add(state, "a")
        self.open_unit(state, "a")
        self.assertEqual(openable(state), [])


class GateTests(RunStateTestCase):
    def test_open_gate_appends_line(self):
        state = self.init()
        add(state, "a")
        open_gate(self.dir, state, "a", 1234.5)
        self.assertEqual((self.dir / "gates.log").read_text(), "a open\n")
        self.assertEqual(state["units"]["a"]["gate"], "open")
        self.assertEqual(state["units"]["a"]["gate_at"], 1234.5)
        with self.assertRaises(RunError):
            open_gate(self.dir, state, "a", 1300.0)
        self.assertEqual((self.dir / "gates.log").read_text(), "a open\n")

    def test_open_unknown_unit_rejected(self):
        state = self.init()
        with self.assertRaises(RunError):
            open_gate(self.dir, state, "zz", NOW)

    def test_stop_gate_appends_line(self):
        state = self.init()
        add(state, "b")
        stop_gate(self.dir, state, "b", "dropped by owner")
        self.assertEqual((self.dir / "gates.log").read_text(), "b stop dropped by owner\n")

    def test_gate_log_lines_accumulate(self):
        state = self.init()
        add(state, "a")
        add(state, "b")
        self.open_unit(state, "a")
        stop_gate(self.dir, state, "a", "x")
        self.assertEqual((self.dir / "gates.log").read_text(), "a open\na stop x\n")

    def test_stopped_unit_is_never_openable_and_frees_wip(self):
        state = self.init(wip=1)
        add(state, "a")
        add(state, "b")
        add(state, "c", prereqs=["b"])
        self.open_unit(state, "a")
        stop_gate(self.dir, state, "a", "dropped")
        stop_gate(self.dir, state, "b", "dropped")
        self.assertEqual(state["units"]["a"]["gate"], "stopped")
        self.assertEqual(state["units"]["b"]["gate"], "stopped")
        self.assertEqual(openable(state), [])  # b is never reopened; c waits on b; a no longer fills the WIP
        add(state, "d")
        self.assertEqual(openable(state), ["d"])

    def test_stop_frees_the_slot_and_drops_queue_and_pending(self):
        state = self.init()
        for name in "abc":
            add(state, name)
        go(self.dir, state, "a", SHA1, 5.0)
        enqueue(self.dir, state, "b", SHA2, 6.0)
        state["pending"].append({"unit": "a", "sha": SHA2, "branch": "feat/a", "at": 7.0})
        state["pending"].append({"unit": "c", "sha": SHA2, "branch": "feat/c", "at": 7.0})
        stop_gate(self.dir, state, "a", "dropped")
        stop_gate(self.dir, state, "b", "dropped")
        self.assertIsNone(state["slot"])
        self.assertEqual(state["queue"], [])
        self.assertEqual([entry["unit"] for entry in state["pending"]], ["c"])

    def test_stopped_unit_refuses_go_queue_and_open(self):
        state = self.init()
        add(state, "a")
        stop_gate(self.dir, state, "a", "dropped")
        for call in (
            lambda: go(self.dir, state, "a", SHA1, 5.0),
            lambda: enqueue(self.dir, state, "a", SHA1, 5.0),
            lambda: open_gate(self.dir, state, "a", 5.0),
        ):
            with self.assertRaises(RunError) as caught:
                call()
            self.assertIn("stop", str(caught.exception))
        self.assertEqual((self.dir / "gates.log").read_text(), "a stop dropped\n")
        self.assertEqual((self.dir / "pushes.log").read_text(), "")

    def test_stop_gate_rejects_unknown_unit_and_multiline_reason(self):
        state = self.init()
        add(state, "a")
        with self.assertRaises(RunError):
            stop_gate(self.dir, state, "zz", "r")
        with self.assertRaises(RunError):
            stop_gate(self.dir, state, "a", "two\nlines")


class SlotTests(RunStateTestCase):
    def setup_units(self, *names, queue_mode="serial"):
        state = self.init(queue_mode=queue_mode)
        for name in names:
            add(state, name)
        return state

    def pushes(self):
        return (self.dir / "pushes.log").read_text()

    def test_go_takes_free_slot(self):
        state = self.setup_units("a")
        state["marks"]["a"] = {"head": "abc"}
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertEqual(state["slot"], {"unit": "a", "sha": SHA1, "at": 5.0, "head": "abc"})
        self.assertEqual(self.pushes(), f"a go {SHA1}\n")

    def test_go_taking_the_slot_drops_the_next_mark(self):
        state = self.setup_units("a")
        state["marks"]["_next"] = ["a", SHA1]
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertNotIn("_next", state["marks"])

    def test_go_in_parallel_mode_keeps_the_next_mark(self):
        state = self.setup_units("a", queue_mode="parallel")
        state["marks"]["_next"] = ["a", SHA1]
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertEqual(state["marks"]["_next"], ["a", SHA1])

    def test_go_without_head_mark_stores_none(self):
        state = self.setup_units("a")
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertIsNone(state["slot"]["head"])

    def test_go_records_the_head_it_was_given_over(self):
        state = self.setup_units("a")
        state["marks"]["a"] = {"head": SHA2}
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertEqual(state["marks"]["a"]["go_head"], SHA2)

    def test_go_in_parallel_mode_records_the_head_it_was_given_over(self):
        state = self.setup_units("a", queue_mode="parallel")
        state["marks"]["a"] = {"head": SHA2}
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertEqual(state["marks"]["a"]["go_head"], SHA2)

    def test_go_records_none_without_a_head_mark(self):
        state = self.setup_units("a")
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertIsNone(state["marks"]["a"]["go_head"])

    def test_go_for_the_head_already_pushed_holds_nothing(self):
        state = self.setup_units("a")
        state["marks"]["a"] = {"head": SHA1, "go_head": SHA2}
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertNotIn("go_head", state["marks"]["a"])

    def test_go_refused_while_other_holds(self):
        state = self.setup_units("a", "b")
        go(self.dir, state, "a", SHA1, 5.0)
        with self.assertRaises(RunError) as ctx:
            go(self.dir, state, "b", SHA2, 6.0)
        self.assertIn("held by 'a'", str(ctx.exception))
        self.assertIn("queue", str(ctx.exception))
        self.assertEqual(state["slot"]["unit"], "a")
        self.assertEqual(self.pushes(), f"a go {SHA1}\n")

    def test_go_refused_while_another_unit_is_first_in_the_queue(self):
        state = self.setup_units("a", "b", "c")
        go(self.dir, state, "a", SHA1, 5.0)
        enqueue(self.dir, state, "b", SHA2, 6.0)
        yield_slot(state, "a", "owner question", 7.0)
        with self.assertRaises(RunError) as ctx:
            go(self.dir, state, "c", SHA1, 8.0)
        self.assertIn("'b' is first in the queue", str(ctx.exception))
        self.assertIn("use queue", str(ctx.exception))
        self.assertIsNone(state["slot"])
        self.assertEqual(self.pushes(), f"a go {SHA1}\n")
        go(self.dir, state, "b", SHA2, 9.0)  # the queue's first unit may take the slot
        self.assertEqual(state["slot"]["unit"], "b")
        self.assertEqual(state["queue"], [])

    def test_go_ignores_queue_entries_of_done_units(self):
        state = self.setup_units("a", "b")
        enqueue(self.dir, state, "b", SHA2, 6.0)
        state["units"]["b"]["done"] = True
        go(self.dir, state, "a", SHA1, 7.0)
        self.assertEqual(state["slot"]["unit"], "a")

    def test_parallel_go_ignores_the_queue(self):
        state = self.setup_units("a", "b")
        enqueue(self.dir, state, "b", SHA2, 6.0)
        set_option(state, "queue", "parallel", "none")
        go(self.dir, state, "a", SHA1, 7.0)
        self.assertEqual(self.pushes(), f"a go {SHA1}\n")

    def test_holder_go_again_keeps_slot(self):
        state = self.setup_units("a")
        go(self.dir, state, "a", SHA1, 5.0)
        go(self.dir, state, "a", SHA2, 6.0)
        self.assertEqual(state["slot"]["unit"], "a")
        self.assertEqual(state["slot"]["sha"], SHA2)
        self.assertEqual(self.pushes(), f"a go {SHA1}\na go {SHA2}\n")

    def test_parallel_go_never_takes_slot(self):
        state = self.setup_units("a", "b", queue_mode="parallel")
        go(self.dir, state, "a", SHA1, 5.0)
        go(self.dir, state, "b", SHA2, 6.0)
        self.assertIsNone(state["slot"])
        self.assertEqual(self.pushes(), f"a go {SHA1}\nb go {SHA2}\n")

    def test_go_refused_for_done_unit(self):
        state = self.setup_units("a")
        state["units"]["a"]["done"] = True
        with self.assertRaises(RunError) as ctx:
            go(self.dir, state, "a", SHA1, 5.0)
        self.assertIn("pr-merged", str(ctx.exception))
        self.assertEqual(self.pushes(), "")

    def test_go_validates_unit_and_sha_and_writes_nothing(self):
        state = self.setup_units("a")
        with self.assertRaises(RunError):
            go(self.dir, state, "zz", SHA1, 5.0)
        with self.assertRaises(RunError):
            go(self.dir, state, "a", "abc123", 5.0)
        self.assertEqual(self.pushes(), "")
        self.assertIsNone(state["slot"])

    def test_go_clears_pending_and_queue(self):
        state = self.setup_units("a", "b")
        state["pending"] = [
            {"unit": "a", "sha": SHA1, "branch": "x", "at": 1},
            {"unit": "b", "sha": SHA1, "branch": "y", "at": 1},
        ]
        state["queue"] = [
            {"unit": "a", "sha": SHA1, "at": 1, "front": False},
            {"unit": "b", "sha": SHA1, "at": 2, "front": False},
        ]
        go(self.dir, state, "a", SHA2, 5.0)
        self.assertEqual([e["unit"] for e in state["pending"]], ["b"])
        self.assertEqual([e["unit"] for e in state["queue"]], ["b"])

    def test_redo_frees_holders_slot(self):
        state = self.setup_units("a")
        go(self.dir, state, "a", SHA1, 5.0)
        redo(self.dir, state, "a", SHA2, "pr-merged")
        self.assertIsNone(state["slot"])

    def test_redo_clears_the_go_head_mark(self):
        state = self.setup_units("a")
        state["marks"]["a"] = {"head": "abc"}
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertIn("go_head", state["marks"]["a"])
        redo(self.dir, state, "a", SHA1, "base-conflict")
        self.assertIsNone(state["slot"])
        self.assertNotIn("go_head", state["marks"]["a"])  # the child must ask again
        self.assertEqual(state["marks"]["a"]["head"], "abc")

    def test_redo_leaves_other_holder_alone(self):
        state = self.setup_units("a", "b")
        go(self.dir, state, "a", SHA1, 5.0)
        redo(self.dir, state, "b", SHA2, "nope")
        self.assertEqual(state["slot"]["unit"], "a")

    def test_redo_line_format(self):
        state = self.setup_units("b")
        redo(self.dir, state, "b", SHA1, "changes-since-review, escalated")
        self.assertEqual(self.pushes(), f"b redo {SHA1} changes-since-review, escalated\n")

    def test_redo_removes_pending_and_queue_entries(self):
        state = self.setup_units("b")
        state["pending"] = [{"unit": "b", "sha": SHA1, "branch": "y", "at": 1}]
        state["queue"] = [{"unit": "b", "sha": SHA1, "at": 2, "front": False}]
        redo(self.dir, state, "b", SHA2, "r")
        self.assertEqual(state["pending"], [])
        self.assertEqual(state["queue"], [])

    def test_redo_rejects_bad_input_and_writes_nothing(self):
        state = self.setup_units("b")
        for sha, reasons in ((SHA1, ""), (SHA1, "two\nlines"), ("short", "r")):
            with self.assertRaises(RunError):
                redo(self.dir, state, "b", sha, reasons)
        with self.assertRaises(RunError):
            redo(self.dir, state, "zz", SHA1, "r")
        self.assertEqual(self.pushes(), "")

    def test_has_open_pr(self):
        state = self.setup_units("a")
        self.assertFalse(has_open_pr(state, "a"))
        state["units"]["a"]["prs"] = {"4": "MERGED"}
        self.assertFalse(has_open_pr(state, "a"))
        state["units"]["a"]["prs"]["5"] = "OPEN"
        self.assertTrue(has_open_pr(state, "a"))

    def test_queue_order_open_pr_first(self):
        state = self.setup_units("a", "b", "c")
        state["units"]["b"]["prs"] = {"5": "OPEN"}
        enqueue(self.dir, state, "c", SHA1, 1.0)
        enqueue(self.dir, state, "b", SHA1, 2.0)
        self.assertEqual([e["unit"] for e in queue_order(state)], ["b", "c"])

    def test_queue_order_by_time_within_group(self):
        state = self.setup_units("a", "b", "c")
        enqueue(self.dir, state, "c", SHA1, 3.0)
        enqueue(self.dir, state, "a", SHA1, 1.0)
        enqueue(self.dir, state, "b", SHA1, 2.0)
        self.assertEqual([e["unit"] for e in queue_order(state)], ["a", "b", "c"])

    def test_enqueue_replaces_units_entry(self):
        state = self.setup_units("a")
        enqueue(self.dir, state, "a", SHA1, 1.0)
        enqueue(self.dir, state, "a", SHA2, 2.0)
        self.assertEqual(state["queue"], [{"unit": "a", "sha": SHA2, "at": 2.0, "front": False}])

    def test_enqueue_again_with_the_same_sha_keeps_its_place(self):
        # A NEXT whose go was refused because a unit with an open PR got in front is queued again as it was.
        state = self.setup_units("a", "b", "c")
        enqueue(self.dir, state, "a", SHA1, 1.0)
        enqueue(self.dir, state, "b", SHA1, 2.0)
        enqueue(self.dir, state, "a", SHA1, 3.0)
        self.assertEqual([(e["unit"], e["at"]) for e in queue_order(state)], [("a", 1.0), ("b", 2.0)])

    def test_enqueue_removes_pending_entry(self):
        state = self.setup_units("a")
        state["pending"] = [{"unit": "a", "sha": SHA1, "branch": "x", "at": 1}]
        enqueue(self.dir, state, "a", SHA1, 2.0)
        self.assertEqual(state["pending"], [])

    def test_enqueue_refusals(self):
        state = self.setup_units("a", "b")
        go(self.dir, state, "a", SHA1, 5.0)
        with self.assertRaises(RunError):
            enqueue(self.dir, state, "a", SHA2, 6.0)
        with self.assertRaises(RunError):
            enqueue(self.dir, state, "b", "bad", 6.0)
        with self.assertRaises(RunError):
            enqueue(self.dir, state, "zz", SHA2, 6.0)
        self.assertEqual(state["queue"], [])
        state["queue_mode"] = "parallel"
        with self.assertRaises(RunError):
            enqueue(self.dir, state, "b", SHA2, 6.0)

    def test_yield_requires_holder(self):
        state = self.setup_units("a", "b")
        with self.assertRaises(RunError):
            yield_slot(state, "a", "owner-wait", 5.0)
        go(self.dir, state, "a", SHA1, 5.0)
        with self.assertRaises(RunError):
            yield_slot(state, "b", "owner-wait", 6.0)
        yield_slot(state, "a", "owner-wait", 7.0)
        self.assertIsNone(state["slot"])
        self.assertNotIn("yielded", state["units"]["a"])

    def test_yield_keeps_the_go_head_mark(self):
        # The child may still push the approved commit, so READY for the old head stays held.
        state = self.setup_units("a")
        state["marks"]["a"] = {"head": "abc"}
        go(self.dir, state, "a", SHA1, 5.0)
        yield_slot(state, "a", "stuck", 6.0)
        self.assertIsNone(state["slot"])
        self.assertEqual(state["marks"]["a"]["go_head"], "abc")

    def test_set_queue_parallel_keeps_the_queue(self):
        state = self.setup_units("a", "b")
        go(self.dir, state, "a", SHA1, 5.0)
        enqueue(self.dir, state, "b", SHA2, 6.0)
        set_option(state, "queue", "parallel", "none")
        self.assertEqual([entry["unit"] for entry in state["queue"]], ["b"])

    def test_merged_frees_slot_and_marks_done(self):
        state = self.setup_units("a")
        go(self.dir, state, "a", SHA1, 5.0)
        record_merged(state, "a", 7, more=False)
        self.assertEqual(state["units"]["a"]["prs"]["7"], "MERGED")
        self.assertTrue(state["units"]["a"]["done"])
        self.assertIsNone(state["slot"])

    def test_merged_part_keeps_unit_open(self):
        state = self.setup_units("a")
        go(self.dir, state, "a", SHA1, 5.0)
        record_merged(state, "a", 7, more=True)
        self.assertFalse(state["units"]["a"]["done"])
        self.assertIsNone(state["slot"])

    def test_merged_by_non_holder_keeps_slot(self):
        state = self.setup_units("a", "b")
        go(self.dir, state, "a", SHA1, 5.0)
        record_merged(state, "b", 7, more=False)
        self.assertEqual(state["slot"]["unit"], "a")

    def test_closed_frees_slot_and_does_not_finish(self):
        state = self.setup_units("a")
        go(self.dir, state, "a", SHA1, 5.0)
        record_closed(state, "a", 8)
        self.assertEqual(state["units"]["a"]["prs"]["8"], "CLOSED")
        self.assertFalse(state["units"]["a"]["done"])
        self.assertIsNone(state["slot"])

    def test_reportable(self):
        state = self.setup_units("a", "b")
        self.assertTrue(reportable(state, "a"))
        self.assertTrue(reportable(state, "b"))
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertTrue(reportable(state, "a"))
        self.assertFalse(reportable(state, "b"))
        state["queue_mode"] = "parallel"
        self.assertTrue(reportable(state, "b"))

    def test_a_stopped_unit_is_never_reportable(self):
        for mode in ("serial", "parallel"):
            with self.subTest(mode=mode):
                self.setUp()
                state = self.setup_units("a", queue_mode=mode)
                go(self.dir, state, "a", SHA1, 5.0)
                stop_gate(self.dir, state, "a", "cancelled")
                self.assertFalse(reportable(state, "a"))

    def test_stop_drops_the_go_head_mark(self):
        state = self.setup_units("a")
        state["marks"]["a"] = {"head": "abc"}
        go(self.dir, state, "a", SHA1, 5.0)
        self.assertIn("go_head", state["marks"]["a"])
        stop_gate(self.dir, state, "a", "cancelled")
        self.assertNotIn("go_head", state["marks"]["a"])


class HoldTests(RunStateTestCase):
    def setup_units(self, *names):
        state = self.init()
        for name in names:
            add(state, name)
        return state

    def pushes(self):
        return (self.dir / "pushes.log").read_text()

    def test_hold_records_reason_and_time(self):
        state = self.setup_units("u")
        hold(self.dir, state, "u", "waiting on owner", 5.0)
        self.assertEqual(state["units"]["u"]["hold"], {"reason": "waiting on owner", "at": 5.0})

    def test_hold_rejects_unknown_done_multiline_and_double_hold(self):
        state = self.setup_units("u", "d", "s", "v")
        record_merged(state, "d", 1, more=False)
        stop_gate(self.dir, state, "s", "dropped")
        hold(self.dir, state, "u", "first", NOW)
        before = json.dumps(state, sort_keys=True)
        cases = (
            ("zz", "reason"),
            ("d", "reason"),
            ("s", "reason"),
            ("u", "second"),
            ("u", "one\ntwo"),
            ("v", "  "),  # R4-F1: blank reasons on a unit that is not held
            ("v", ""),
        )
        for unit, reason in cases:
            with self.subTest(unit=unit, reason=reason), self.assertRaises(RunError):
                hold(self.dir, state, unit, reason, NOW)
        self.assertEqual(json.dumps(state, sort_keys=True), before)
        self.assertEqual(self.pushes(), "")

    def test_a_rejected_hold_leaves_pending_requests_alone(self):
        state = self.setup_units("u")
        state["pending"].append({"unit": "u", "sha": SHA1, "branch": "b", "at": 1.0})
        with self.assertRaises(RunError):
            hold(self.dir, state, "u", "one\ntwo", NOW)
        self.assertEqual(len(state["pending"]), 1)
        self.assertEqual(self.pushes(), "")

    def test_release_requires_a_hold(self):
        state = self.setup_units("u")
        with self.assertRaises(RunError):
            release(state, "u")
        hold(self.dir, state, "u", "why", NOW)
        release(state, "u")
        self.assertIsNone(state["units"]["u"]["hold"])
        with self.assertRaises(RunError):
            release(state, "u")
        with self.assertRaises(RunError):
            release(state, "zz")

    def test_held_unit_is_not_mergeable_or_reportable(self):
        state = self.setup_units("u")
        self.assertTrue(mergeable(state, "u"))
        self.assertTrue(reportable(state, "u"))
        hold(self.dir, state, "u", "why", NOW)
        self.assertFalse(mergeable(state, "u"))
        self.assertFalse(reportable(state, "u"))
        release(state, "u")
        self.assertTrue(mergeable(state, "u"))
        self.assertTrue(reportable(state, "u"))

    def test_go_refuses_a_held_unit_before_the_slot_check(self):
        state = self.setup_units("u", "v")
        go(self.dir, state, "v", SHA2, NOW)
        hold(self.dir, state, "u", "waiting on owner", NOW)
        with self.assertRaises(RunError) as caught:
            go(self.dir, state, "u", SHA1, NOW)
        message = str(caught.exception)
        self.assertEqual(message, "unit 'u' is held: waiting on owner; answer its push requests with: redo <sha> held")
        self.assertNotIn("push slot", message)
        self.assertEqual(self.pushes(), f"v go {SHA2}\n")

    def test_go_refuses_a_held_unit_in_parallel_mode(self):
        state = self.init(queue_mode="parallel")
        add(state, "u")
        hold(self.dir, state, "u", "why", NOW)
        with self.assertRaises(RunError):
            go(self.dir, state, "u", SHA1, NOW)
        self.assertEqual(self.pushes(), "")

    def test_go_works_again_after_release(self):
        state = self.setup_units("u")
        hold(self.dir, state, "u", "why", NOW)
        release(state, "u")
        go(self.dir, state, "u", SHA1, NOW)
        self.assertEqual(state["slot"]["unit"], "u")

    def test_hold_yields_the_slot_and_keeps_go_head(self):
        state = self.setup_units("u")
        state["marks"]["u"] = {"head": SHA2}
        go(self.dir, state, "u", SHA1, NOW)
        self.assertEqual(state["marks"]["u"]["go_head"], SHA2)
        hold(self.dir, state, "u", "why", NOW)
        self.assertIsNone(state["slot"])
        self.assertEqual(state["marks"]["u"]["go_head"], SHA2)

    def test_hold_leaves_another_units_slot_alone(self):
        state = self.setup_units("u", "v")
        go(self.dir, state, "v", SHA2, NOW)
        hold(self.dir, state, "u", "why", NOW)
        self.assertEqual(state["slot"]["unit"], "v")

    def test_hold_answers_pending_requests_with_redo_held(self):
        state = self.setup_units("u", "v")
        (self.dir / "requests.log").write_text(f"u push {SHA1} b\n")
        state["pending"] = [
            {"unit": "u", "sha": SHA1, "branch": "b", "at": 1.0},
            {"unit": "v", "sha": SHA2, "branch": "c", "at": 2.0},
        ]
        hold(self.dir, state, "u", "why", NOW)
        self.assertEqual(self.pushes(), f"u redo {SHA1} held\n")
        self.assertEqual([e["unit"] for e in state["pending"]], ["v"])
        self.assertEqual(state["marks"]["u"]["answered"][SHA1], (self.dir / "requests.log").stat().st_size)

    def test_hold_answers_a_queued_request_with_redo_held(self):
        state = self.setup_units("u", "v")
        (self.dir / "requests.log").write_text(f"u push {SHA1} b\n")
        enqueue(self.dir, state, "u", SHA1, 1.0)
        enqueue(self.dir, state, "v", SHA2, 2.0)
        hold(self.dir, state, "u", "why", NOW)
        self.assertEqual(self.pushes(), f"u redo {SHA1} held\n")
        self.assertEqual([e["unit"] for e in state["queue"]], ["v"])
        self.assertEqual(state["marks"]["u"]["answered"][SHA1], (self.dir / "requests.log").stat().st_size)

    def test_hold_answers_a_sha_pending_and_queued_once(self):
        state = self.setup_units("u")
        state["pending"] = [{"unit": "u", "sha": SHA1, "branch": "b", "at": 1.0}]
        state["queue"] = [{"unit": "u", "sha": SHA1, "at": 1.0, "front": False}]
        hold(self.dir, state, "u", "why", NOW)
        self.assertEqual(self.pushes(), f"u redo {SHA1} held\n")

    def test_queue_refuses_a_held_unit_and_writes_nothing(self):
        state = self.setup_units("u")
        hold(self.dir, state, "u", "waiting on owner", NOW)
        before = json.dumps(state, sort_keys=True)
        with self.assertRaises(RunError) as caught:
            enqueue(self.dir, state, "u", SHA1, NOW)
        self.assertEqual(
            str(caught.exception), "unit 'u' is held: waiting on owner; answer its push requests with: redo <sha> held"
        )
        self.assertEqual(json.dumps(state, sort_keys=True), before)
        self.assertEqual(self.pushes(), "")

    def test_release_restarts_the_stall_clock(self):
        state = self.setup_units("u")
        state["marks"]["u"] = {"signature": {"key": "7 abc", "at": 1.0}, "head": "abc"}
        hold(self.dir, state, "u", "why", NOW)
        state["marks"]["u"]["stalled_key"] = "7 abc"  # R1-F4: reported STALLED before the hold
        release(state, "u")
        self.assertNotIn("signature", state["marks"]["u"])
        self.assertNotIn("stalled_key", state["marks"]["u"])
        self.assertEqual(state["marks"]["u"]["head"], "abc")

    def test_release_forgets_the_ready_report(self):
        state = self.setup_units("u")
        ready = {"ready_head": "7 abc", "ready_at": 1.0, "remind_head": "7 abc"}
        state["marks"]["u"] = {**ready, "head": "abc", "behind_head": "abc"}
        hold(self.dir, state, "u", "why", NOW)
        release(state, "u")
        self.assertEqual(state["marks"]["u"], {"head": "abc", "behind_head": "abc"})

    def test_release_without_marks_is_fine(self):
        state = self.setup_units("u")
        hold(self.dir, state, "u", "why", NOW)
        release(state, "u")
        self.assertNotIn("u", state["marks"])

    def test_hold_notes_no_answer_for_requests_already_read(self):
        state = self.setup_units("u")
        (self.dir / "requests.log").write_text(f"u push {SHA1} b\n")
        state["requests_offset"] = (self.dir / "requests.log").stat().st_size
        state["pending"] = [{"unit": "u", "sha": SHA1, "branch": "b", "at": 1.0}]
        hold(self.dir, state, "u", "why", NOW)
        self.assertNotIn("answered", state["marks"].get("u", {}))

    def test_hold_drops_the_queue_entry(self):
        state = self.setup_units("u", "v")
        enqueue(self.dir, state, "u", SHA1, 1.0)
        hold(self.dir, state, "u", "why", NOW)
        self.assertEqual(state["queue"], [])
        go(self.dir, state, "v", SHA2, NOW)  # the first queued unit would have blocked this
        self.assertEqual(state["slot"]["unit"], "v")

    def test_merged_closed_and_stop_clear_the_hold(self):
        state = self.setup_units("a", "b", "c", "d")
        for name in "abcd":
            hold(self.dir, state, name, "why", NOW)
        record_merged(state, "a", 1, more=False)
        record_merged(state, "b", 2, more=True)
        record_closed(state, "c", 3)
        stop_gate(self.dir, state, "d", "dropped")
        for name in "abcd":
            self.assertIsNone(state["units"][name]["hold"], name)


class AfterTests(RunStateTestCase):
    def test_add_unit_defaults_include_after_hold_title(self):
        state = self.init()
        add(state, "a")
        unit = state["units"]["a"]
        self.assertEqual((unit["after"], unit["hold"], unit["title"]), ([], None, None))

    def test_add_unit_title_set_and_kept(self):
        state = self.init()
        add(state, "a", title="8.7")
        self.assertEqual(state["units"]["a"]["title"], "8.7")
        add(state, "a", specs=True)
        self.assertEqual(state["units"]["a"]["title"], "8.7")
        add(state, "a", title="8.8")
        self.assertEqual(state["units"]["a"]["title"], "8.8")

    def test_add_unit_multi_line_title_refused(self):
        state = self.init()
        for bad in ("one\ntwo", "one\rtwo"):
            with self.assertRaises(RunError) as caught:
                add(state, "a", title=bad)
            self.assertNotIn("\n", str(caught.exception))
        self.assertNotIn("a", state["units"])
        add(state, "b", title="fine")
        with self.assertRaises(RunError):
            add(state, "b", title="x\ny")
        self.assertEqual(state["units"]["b"]["title"], "fine")

    def test_load_fills_new_fields_on_an_old_run(self):
        state = self.init()
        add(state, "a")
        for key in ("after", "hold", "title"):
            del state["units"]["a"][key]
        (self.dir / "run.json").write_text(json.dumps(state))
        unit = load(self.dir)["units"]["a"]
        self.assertEqual((unit["after"], unit["hold"], unit["title"]), ([], None, None))

    def test_after_unknown_or_self_rejected(self):
        state = self.init()
        add(state, "a")
        for after in (["zz"], ["b"]):
            with self.assertRaises(RunError, msg=after):
                add(state, "b", after=after)
        self.assertNotIn("b", state["units"])

    def test_after_and_prereq_on_same_unit_rejected(self):
        state = self.init()
        add(state, "a")
        with self.assertRaises(RunError):
            add(state, "b", prereqs=["a"], after=["a"])
        self.assertNotIn("b", state["units"])

    def test_cycle_across_prereq_and_after_rejected(self):
        state = self.init()
        add(state, "a")
        add(state, "b", prereqs=["a"])
        with self.assertRaises(RunError) as caught:
            add_unit(state, "a", prereqs=None, branch=None, worktree=None, specs=None, after=["b"])
        self.assertIn("wait on itself", str(caught.exception))
        self.assertEqual(state["units"]["a"]["after"], [])

    def test_after_empty_list_clears(self):
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        self.assertEqual(state["units"]["b"]["after"], ["a"])
        add(state, "b", after=[])
        self.assertEqual(state["units"]["b"]["after"], [])

    def test_after_none_keeps_the_list(self):
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        add_unit(state, "b", prereqs=None, branch="x", worktree=None, specs=None)
        self.assertEqual(state["units"]["b"]["after"], ["a"])

    def test_after_does_not_gate_opening(self):
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        self.assertEqual(openable(state), ["a", "b"])

    def test_mergeable_waits_for_after_units(self):
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        self.assertTrue(mergeable(state, "a"))
        self.assertFalse(mergeable(state, "b"))
        record_merged(state, "a", 1, more=False)
        self.assertTrue(mergeable(state, "b"))

    def test_stopped_after_unit_counts_as_satisfied(self):
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        stop_gate(self.dir, state, "a", "dropped")
        self.assertTrue(mergeable(state, "b"))

    def test_wip_exempts_a_unit_an_open_unit_merges_after(self):
        state = self.init(wip=1)
        add(state, "a")
        add(state, "b", after=["a"])
        self.open_unit(state, "b")
        self.assertEqual(openable(state), ["a"])

    def test_wip_exemption_reaches_the_prerequisites_of_an_after_unit(self):
        # R1-F1: a merges after b, b needs c; with a holding the only WIP place, c must still open.
        state = self.init(wip=1)
        add(state, "a")
        add(state, "c")
        add(state, "b", prereqs=["c"])
        add(state, "a", after=["b"])
        self.open_unit(state, "a")
        self.assertEqual(openable(state), ["c"])

    def test_wip_exemption_skips_a_stopped_after_unit(self):
        # R2-F1: a stopped --after unit counts as merged, so nothing waits on its prerequisites.
        state = self.init(wip=1)
        add(state, "a")
        add(state, "s")
        add(state, "c")
        add(state, "x")
        add(state, "s", prereqs=["c"])
        add(state, "a", after=["s"])
        self.open_unit(state, "a")
        stop_gate(self.dir, state, "s", "dropped")
        self.assertEqual(openable(state), [])

    def test_wip_exemption_applies_within_one_open_ready(self):
        # R1-F2: a opens and takes the WIP place; b, which a merges after, opens in the same call.
        state = self.init(wip=1)
        add(state, "a")
        add(state, "b")
        add(state, "a", after=["b"])
        self.assertEqual(openable(state), ["a", "b"])

    def test_go_serial_allowed_when_the_after_unit_is_stopped(self):
        # R1-F6
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        stop_gate(self.dir, state, "a", "dropped")
        go(self.dir, state, "b", SHA1, NOW)
        self.assertEqual(state["slot"]["unit"], "b")

    def test_cycle_of_after_edges_rejected(self):
        # R1-F7
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        with self.assertRaises(RunError):
            add(state, "a", after=["b"])
        self.assertEqual(state["units"]["a"]["after"], [])

    def test_cycle_closed_by_a_prereq_over_an_after_edge_rejected(self):
        # R1-F7
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        with self.assertRaises(RunError):
            add(state, "a", prereqs=["b"])
        self.assertEqual(state["units"]["a"]["prereqs"], [])

    def test_wip_exemption_ends_when_the_open_unit_is_done(self):
        state = self.init(wip=1)
        add(state, "a")
        add(state, "b", after=["a"])
        add(state, "c")
        self.open_unit(state, "b")
        state["units"]["b"]["done"] = True
        self.open_unit(state, "c")
        self.assertEqual(openable(state), [])

    def test_exempt_unit_does_not_use_up_free_wip(self):
        state = self.init(wip=2)
        add(state, "a")
        add(state, "b", after=["a"])
        add(state, "c")
        add(state, "d")
        self.open_unit(state, "b")
        self.assertEqual(openable(state), ["a", "c"])

    def test_reportable_false_until_after_units_merge(self):
        state = self.init(queue_mode="parallel")
        add(state, "a")
        add(state, "b", after=["a"])
        self.assertFalse(reportable(state, "b"))
        record_merged(state, "a", 1, more=False)
        self.assertTrue(reportable(state, "b"))

    def test_go_serial_refuses_a_unit_that_merges_after_an_unmerged_unit(self):
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        with self.assertRaises(RunError) as caught:
            go(self.dir, state, "b", SHA1, NOW)
        self.assertIn("merges after 'a'", str(caught.exception))
        self.assertEqual((self.dir / "pushes.log").read_text(), "")
        self.assertIsNone(state["slot"])

    def test_go_serial_allows_it_once_the_after_unit_merged(self):
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        record_merged(state, "a", 1, more=False)
        go(self.dir, state, "b", SHA1, NOW)
        self.assertEqual((self.dir / "pushes.log").read_text(), f"b go {SHA1}\n")

    def test_go_parallel_allows_it(self):
        state = self.init(queue_mode="parallel")
        add(state, "a")
        add(state, "b", after=["a"])
        go(self.dir, state, "b", SHA1, NOW)
        self.assertEqual((self.dir / "pushes.log").read_text(), f"b go {SHA1}\n")

    def test_first_queued_skips_units_not_mergeable(self):
        state = self.init()
        add(state, "a")
        add(state, "b", after=["a"])
        add(state, "c")
        enqueue(self.dir, state, "b", SHA1, 1.0)
        enqueue(self.dir, state, "c", SHA2, 2.0)
        go(self.dir, state, "c", SHA2, NOW)
        self.assertEqual(state["slot"]["unit"], "c")


class SlotHolderAfterTests(RunStateTestCase):
    """`--after` added to the slot holder mid-run: the holder can no longer merge, so it must not keep the slot."""

    def setup_holder(self):
        state = self.init()
        add(state, "a")
        add(state, "b")
        state["marks"]["b"] = {"head": SHA2}
        go(self.dir, state, "b", SHA1, NOW)
        return state

    def test_after_on_the_slot_holder_frees_the_slot_and_keeps_go_head(self):
        state = self.setup_holder()
        add(state, "b", after=["a"])
        self.assertIsNone(state["slot"])
        self.assertEqual(state["marks"]["b"]["go_head"], SHA2)

    def test_after_on_the_slot_holder_keeps_the_slot_when_the_after_unit_is_done(self):
        state = self.setup_holder()
        record_merged(state, "a", 1, more=False)
        add(state, "b", after=["a"])
        self.assertEqual(state["slot"]["unit"], "b")

    def test_after_on_another_unit_leaves_the_slot_alone(self):
        state = self.setup_holder()
        add(state, "c", after=["a"])
        self.assertEqual(state["slot"]["unit"], "b")

    def test_go_for_the_after_unit_succeeds_once_the_holder_gains_after(self):
        state = self.setup_holder()
        add(state, "b", after=["a"])
        go(self.dir, state, "a", SHA2, NOW + 1)
        self.assertEqual(state["slot"]["unit"], "a")
        enqueue(self.dir, state, "b", SHA1, NOW + 2)
        self.assertEqual([e["unit"] for e in state["queue"]], ["b"])

    def test_queue_by_an_unmergeable_slot_holder_drops_the_slot_and_queues_it(self):
        state = self.setup_holder()
        state["units"]["b"]["after"] = ["a"]  # a run.json written before add_unit freed the slot
        enqueue(self.dir, state, "b", SHA1, NOW + 1)
        self.assertIsNone(state["slot"])
        self.assertEqual([(e["unit"], e["sha"]) for e in state["queue"]], [("b", SHA1)])
        go(self.dir, state, "a", SHA2, NOW + 2)
        self.assertEqual(state["slot"]["unit"], "a")

    def test_freeing_the_holder_marks_it_to_ask_again(self):
        state = self.setup_holder()
        add(state, "b", after=["a"])
        self.assertTrue(state["marks"]["b"]["freed_for_after"])

    def test_answers_and_endings_clear_the_freed_mark(self):
        def freed():
            state = self.setup_holder()
            add(state, "b", after=["a"])
            return state

        def go_after_merge(state):
            record_merged(state, "a", 1, more=False)
            go(self.dir, state, "b", SHA1, NOW + 1)

        for name, action in (
            ("go", go_after_merge),
            ("queue", lambda state: enqueue(self.dir, state, "b", SHA1, NOW + 1)),
            ("redo", lambda state: redo(self.dir, state, "b", SHA1, "changes-since-review")),
            ("merged", lambda state: record_merged(state, "b", 7, more=False)),
            ("closed", lambda state: record_closed(state, "b", 7)),
            ("stop", lambda state: stop_gate(self.dir, state, "b", "dropped")),
        ):
            with self.subTest(name):
                self.dir = self.dir.parent / f"run-{name}"  # a fresh run per case
                state = freed()
                action(state)
                self.assertNotIn("freed_for_after", state["marks"]["b"])

    def test_queue_by_a_mergeable_slot_holder_is_still_refused(self):
        state = self.setup_holder()
        with self.assertRaises(RunError) as caught:
            enqueue(self.dir, state, "b", SHA1, NOW + 1)
        self.assertIn("already holds the push slot", str(caught.exception))
        self.assertEqual(state["slot"]["unit"], "b")


class QueueHeadTests(RunStateTestCase):
    def test_queue_head_is_the_first_entry_not_done_and_mergeable(self):
        state = self.init()
        for name in ("a", "b", "c", "d"):
            add(state, name)
        add(state, "c", after=["d"])
        self.assertIsNone(queue_head(state))
        enqueue(self.dir, state, "a", SHA1, 1.0)
        enqueue(self.dir, state, "c", SHA2, 2.0)
        enqueue(self.dir, state, "b", SHA2, 3.0)
        record_merged(state, "a", 1, more=False)
        self.assertEqual(queue_head(state), {"unit": "b", "sha": SHA2, "at": 3.0, "front": False})


INTEGRATION = {"branch": "integration/x", "final_merge": "manager", "feature_review": True}


class IntegrationTestCase(RunStateTestCase):
    def init_integration(self, **overrides):
        return init_run(
            self.dir,
            repo="o/r",
            base="main",
            method="merge",
            wip=overrides.pop("wip", None),
            queue_mode="serial",
            now=NOW,
            integration={**INTEGRATION, **overrides},
        )

    def add_integration(self, state, name="int", **kwargs):
        add_unit(
            state,
            name,
            prereqs=kwargs.pop("prereqs", None),
            branch=kwargs.pop("branch", None),
            worktree=None,
            specs=None,
            integration=True,
            **kwargs,
        )


class IntegrationConfigTests(IntegrationTestCase):
    def test_init_stores_the_block_with_the_final_gate_closed(self):
        state = self.init_integration()
        expected = {**INTEGRATION, "final_gate": False}
        self.assertEqual(state["integration"], expected)
        self.assertEqual(json.loads((self.dir / "run.json").read_text())["integration"], expected)

    def test_init_refuses_a_rebase_merge(self):
        with self.assertRaisesRegex(RunError, "rebase.*merge or squash"):
            init_run(
                self.dir,
                repo="o/r",
                base="main",
                method="rebase",
                wip=None,
                queue_mode="serial",
                now=NOW,
                integration=dict(INTEGRATION),
            )
        self.assertFalse((self.dir / "run.json").exists())
        state = init_run(self.dir, repo="o/r", base="main", method="rebase", wip=None, queue_mode="serial", now=NOW)
        self.assertEqual(state["method"], "rebase")

    def test_init_refuses_a_bad_final_merge_or_branch(self):
        for overrides in ({"final_merge": "later"}, {"branch": "a b"}, {"branch": ""}):
            with self.subTest(overrides):
                with self.assertRaises(RunError):
                    self.init_integration(**overrides)
                self.assertFalse((self.dir / "run.json").exists())

    def test_load_fills_fields_a_version_0_4_run_lacks(self):
        self.dir.mkdir(parents=True)
        old = {
            "version": 1,
            "repo": "o/r",
            "base": "main",
            "method": "merge",
            "queue_mode": "serial",
            "wip": None,
            "units": {
                "a": {
                    "order": 0,
                    "prereqs": [],
                    "branch": None,
                    "worktree": None,
                    "specs": False,
                    "gate": "closed",
                    "gate_at": None,
                    "done": False,
                    "prs": {},
                }
            },
            "slot": None,
            "queue": [],
            "pending": [],
            "bad_requests": [],
            "requests_offset": 0,
            "marks": {},
        }
        (self.dir / "run.json").write_text(json.dumps(old))
        state = load(self.dir)
        self.assertIsNone(state["integration"])
        self.assertIs(state["units"]["a"]["integration"], False)
        self.assertEqual(openable(state), ["a"])
        self.assertFalse(final_due(state))
        self.assertFalse(all_stopped(state))
        self.assertEqual(late_units(state), ["a"])
        self.assertIsNone(integration_unit(state))

    def test_unit_base_is_the_integration_branch_in_the_mode(self):
        self.assertEqual(unit_base(self.init_integration()), "integration/x")

    def test_unit_base_is_the_base_without_the_mode(self):
        self.assertEqual(unit_base(self.init()), "main")

    def test_set_option_updates_the_block(self):
        state = self.init_integration()
        set_option(state, "final-merge", "owner")
        set_option(state, "feature-review", "no")
        self.assertEqual(state["integration"]["final_merge"], "owner")
        self.assertIs(state["integration"]["feature_review"], False)
        set_option(state, "feature-review", "yes")
        self.assertIs(state["integration"]["feature_review"], True)

    def test_set_option_refuses_bad_values(self):
        state = self.init_integration()
        for key, value in (("feature-review", "maybe"), ("final-merge", "later")):
            with self.subTest(key):
                with self.assertRaises(RunError):
                    set_option(state, key, value)

    def test_set_option_refuses_once_the_final_gate_is_open(self):
        state = self.init_integration()
        state["integration"]["final_gate"] = True
        for key, value in (("final-merge", "owner"), ("feature-review", "no")):
            with self.subTest(key):
                with self.assertRaises(RunError) as caught:
                    set_option(state, key, value)
                self.assertIn("the final gate is open", str(caught.exception))

    def test_set_option_refuses_without_the_mode(self):
        state = self.init()
        for key, value in (("final-merge", "owner"), ("feature-review", "no")):
            with self.subTest(key):
                with self.assertRaises(RunError):
                    set_option(state, key, value)


class IntegrationUnitTests(IntegrationTestCase):
    def test_default_branch_is_the_integration_branch(self):
        state = self.init_integration()
        self.add_integration(state)
        self.assertEqual(state["units"]["int"]["branch"], "integration/x")
        self.assertIs(state["units"]["int"]["integration"], True)
        self.assertEqual(integration_unit(state), "int")

    def test_integration_unit_is_none_without_one(self):
        state = self.init_integration()
        add(state, "a")
        self.assertIsNone(integration_unit(state))
        self.assertIs(state["units"]["a"]["integration"], False)

    def test_a_second_integration_unit_is_refused(self):
        state = self.init_integration()
        self.add_integration(state)
        before = json.dumps(state)
        with self.assertRaises(RunError) as caught:
            self.add_integration(state, "int2")
        self.assertIn("already has an integration unit", str(caught.exception))
        self.assertEqual(json.dumps(state), before)

    def test_prereqs_and_after_are_refused_on_a_fresh_run(self):
        for kwargs in ({"prereqs": ["a"]}, {"after": ["a"]}):
            with self.subTest(kwargs):
                self.dir = self.dir.parent / f"run-{next(iter(kwargs))}"
                state = self.init_integration()
                add(state, "a")
                before = json.dumps(state)
                with self.assertRaises(RunError) as caught:
                    self.add_integration(state, "int", **kwargs)
                self.assertIn("no prerequisites or merge-order units", str(caught.exception))
                self.assertEqual(json.dumps(state), before)

    def test_another_branch_is_refused(self):
        state = self.init_integration()
        before = json.dumps(state)
        with self.assertRaises(RunError) as caught:
            self.add_integration(state, "int", branch="other")
        self.assertIn("integration/x", str(caught.exception))
        self.assertEqual(json.dumps(state), before)

    def test_an_existing_unit_on_another_branch_cannot_be_converted(self):
        state = self.init_integration()
        add_unit(state, "a", prereqs=None, branch="feat", worktree=None, specs=None)
        with self.assertRaises(RunError) as caught:
            self.add_integration(state, "a")
        self.assertIn("'feat'", str(caught.exception))
        self.assertIsNone(integration_unit(state))

    def test_an_existing_unit_with_no_branch_converts_and_gets_the_integration_branch(self):
        state = self.init_integration()
        add(state, "a")
        self.add_integration(state, "a")
        self.assertEqual(state["units"]["a"]["branch"], "integration/x")
        self.assertEqual(integration_unit(state), "a")

    def test_an_existing_unit_on_the_integration_branch_converts(self):
        state = self.init_integration()
        add_unit(state, "a", prereqs=None, branch="integration/x", worktree=None, specs=None)
        self.add_integration(state, "a")
        self.assertEqual(integration_unit(state), "a")

    def test_the_integration_unit_cannot_gain_prereqs_or_be_demoted(self):
        state = self.init_integration()
        self.add_integration(state)
        add(state, "a")
        with self.assertRaises(RunError):
            add(state, "int", prereqs=["a"])
        with self.assertRaises(RunError) as caught:
            add_unit(state, "int", prereqs=None, branch=None, worktree=None, specs=None, integration=False)
        self.assertIn("cannot be changed back", str(caught.exception))
        self.assertEqual(integration_unit(state), "int")

    def test_false_on_a_default_run_writes_no_key(self):
        state = self.init()
        add_unit(state, "a", prereqs=None, branch=None, worktree=None, specs=None, integration=False)
        self.assertNotIn("integration", state["units"]["a"])

    def test_init_refuses_an_incomplete_or_mistyped_block(self):
        for block in (
            {"final_merge": "manager", "feature_review": True},
            {"branch": "integration/x", "feature_review": True},
            {"branch": 5, "final_merge": "manager", "feature_review": True},
            {"branch": None, "final_merge": "manager", "feature_review": True},
            {"branch": "integration/x", "final_merge": "manager"},
            {"branch": "integration/x", "final_merge": "manager", "feature_review": "no"},
        ):
            with self.subTest(block):
                with self.assertRaises(RunError):
                    init_run(
                        self.dir,
                        repo="o/r",
                        base="main",
                        method="merge",
                        wip=None,
                        queue_mode="serial",
                        now=NOW,
                        integration=block,
                    )
                self.assertFalse((self.dir / "run.json").exists())

    def test_an_existing_unit_that_something_waits_on_cannot_become_the_integration_unit(self):
        state = self.init_integration()
        add(state, "a")
        add(state, "b", prereqs=["a"])
        with self.assertRaises(RunError):
            self.add_integration(state, "a")

    def test_refused_without_the_mode(self):
        state = self.init()
        with self.assertRaises(RunError) as caught:
            self.add_integration(state)
        self.assertIn("run has no integration branch", str(caught.exception))

    def test_nothing_may_wait_on_the_integration_unit(self):
        state = self.init_integration()
        self.add_integration(state)
        for kwargs in ({"prereqs": ["int"]}, {"after": ["int"]}):
            with self.subTest(kwargs), self.assertRaises(RunError) as caught:
                add(state, "b", **kwargs)
            self.assertIn("no unit may wait on the integration unit", str(caught.exception))

    def test_openable_never_cuts_or_counts_the_integration_unit(self):
        state = self.init_integration(wip=1)
        self.add_integration(state)
        add(state, "a")
        add(state, "b")
        self.assertEqual(openable(state), ["int", "a"])
        self.open_unit(state, "int")
        self.assertEqual(openable(state), ["a"])
        self.open_unit(state, "a")
        self.assertEqual(openable(state), [])


class FinalGateTests(IntegrationTestCase):
    def setup_run(self):
        state = self.init_integration()
        self.add_integration(state)
        add(state, "a")
        self.open_unit(state, "int")
        return state

    def test_final_due_waits_for_the_other_units(self):
        state = self.setup_run()
        self.assertFalse(final_due(state))
        self.assertEqual(late_units(state), ["a"])
        record_merged(state, "a", 1, more=False)
        self.assertEqual(late_units(state), [])
        self.assertTrue(final_due(state))

    def test_final_due_needs_the_integration_gate_open(self):
        state = self.init_integration()
        self.add_integration(state)
        add(state, "a")
        record_merged(state, "a", 1, more=False)
        self.assertFalse(final_due(state))

    def test_final_due_is_false_when_the_only_other_unit_is_stopped(self):
        state = self.setup_run()
        stop_gate(self.dir, state, "a", "gave up")
        self.assertEqual(late_units(state), [])
        self.assertFalse(final_due(state))
        self.assertTrue(all_stopped(state))

    def test_final_due_with_one_done_and_one_stopped(self):
        state = self.setup_run()
        add(state, "b")
        record_merged(state, "a", 1, more=False)
        stop_gate(self.dir, state, "b", "gave up")
        self.assertTrue(final_due(state))
        self.assertFalse(all_stopped(state))

    def test_specs_unit_is_a_normal_unit(self):
        state = self.setup_run()
        add(state, "s", specs=True)
        record_merged(state, "a", 1, more=False)
        self.assertEqual(late_units(state), ["s"])
        self.assertFalse(final_due(state))

    def test_all_stopped_is_false_once_the_integration_unit_is_stopped_or_done(self):
        state = self.setup_run()
        stop_gate(self.dir, state, "a", "gave up")
        self.assertTrue(all_stopped(state))
        stop_gate(self.dir, state, "int", "every unit stopped")
        self.assertFalse(all_stopped(state))
        state["units"]["int"]["gate"] = "open"
        state["units"]["int"]["done"] = True
        self.assertFalse(all_stopped(state))

    def test_all_stopped_is_false_without_an_integration_unit(self):
        state = self.init_integration()
        add(state, "a")
        stop_gate(self.dir, state, "a", "gave up")
        self.assertFalse(all_stopped(state))

    def test_all_stopped_is_false_in_a_default_run_with_only_stopped_units(self):
        state = self.init()
        add(state, "a")
        stop_gate(self.dir, state, "a", "gave up")
        self.assertFalse(all_stopped(state))

    def test_all_stopped_needs_the_mode_and_a_unit(self):
        self.assertFalse(all_stopped(self.init()))
        self.dir = self.dir.parent / "run-b"
        state = self.init_integration()
        self.add_integration(state)
        self.assertFalse(all_stopped(state))

    def test_open_final_logs_a_review_line(self):
        state = self.setup_run()
        record_merged(state, "a", 1, more=False)
        self.assertEqual(open_final(self.dir, state), "int final review")
        self.assertEqual((self.dir / "gates.log").read_text(), "int open\nint final review\n")
        self.assertTrue(state["integration"]["final_gate"])
        self.assertFalse(final_due(state))

    def test_open_final_logs_a_no_review_line(self):
        state = self.setup_run()
        set_option(state, "feature-review", "no")
        record_merged(state, "a", 1, more=False)
        self.assertEqual(open_final(self.dir, state), "int final no-review")
        self.assertTrue((self.dir / "gates.log").read_text().endswith("int final no-review\n"))

    def test_open_final_twice_is_refused(self):
        state = self.setup_run()
        record_merged(state, "a", 1, more=False)
        open_final(self.dir, state)
        with self.assertRaises(RunError):
            open_final(self.dir, state)

    def test_open_final_when_not_due_is_refused(self):
        state = self.setup_run()
        with self.assertRaises(RunError):
            open_final(self.dir, state)
        self.assertEqual((self.dir / "gates.log").read_text(), "int open\n")


class IntegrationMergeTests(IntegrationTestCase):
    def setup_run(self, queue_mode="serial"):
        if queue_mode == "serial":
            state = self.init_integration()
        else:
            state = init_run(
                self.dir,
                repo="o/r",
                base="main",
                method="merge",
                wip=None,
                queue_mode=queue_mode,
                now=NOW,
                integration=dict(INTEGRATION),
            )
        self.add_integration(state)
        add(state, "a")
        add(state, "b")
        self.open_unit(state, "int")
        self.open_unit(state, "a")
        self.open_unit(state, "b")
        return state

    def test_go_on_the_integration_unit_blocks_unit_merges(self):
        state = self.setup_run()
        self.assertFalse(sync_in_flight(state))
        go(self.dir, state, "int", SHA1, NOW)
        self.assertEqual(state["marks"]["int"]["go_sha"], SHA1)
        self.assertTrue(sync_in_flight(state))
        self.assertEqual(integration_block(state, "a"), "integration sync in flight")
        self.assertFalse(reportable(state, "a"))

    def test_the_block_holds_in_parallel_mode_too(self):
        state = self.setup_run(queue_mode="parallel")
        go(self.dir, state, "int", SHA1, NOW)
        self.assertEqual(integration_block(state, "a"), "integration sync in flight")
        self.assertFalse(reportable(state, "a"))

    def test_the_integration_unit_is_not_blocked_by_its_own_sync(self):
        state = self.setup_run()
        record_merged(state, "a", 1, more=False)
        record_merged(state, "b", 2, more=False)
        go(self.dir, state, "int", SHA1, NOW)
        self.assertIsNone(integration_block(state, "int"))

    def test_a_go_on_another_unit_sets_no_go_sha(self):
        state = self.setup_run(queue_mode="parallel")
        go(self.dir, state, "a", SHA1, NOW)
        self.assertNotIn("go_sha", state["marks"]["a"])
        self.assertFalse(sync_in_flight(state))

    def test_record_synced_clears_the_block_and_frees_the_slot(self):
        state = self.setup_run()
        go(self.dir, state, "int", SHA1, NOW)
        self.assertEqual(state["slot"]["unit"], "int")
        record_synced(state, "int", SHA1)
        self.assertFalse(sync_in_flight(state))
        self.assertIsNone(state["slot"])
        self.assertNotIn("go_sha", state["marks"]["int"])
        self.assertNotIn("go_head", state["marks"]["int"])
        self.assertIsNone(integration_block(state, "a"))

    def test_record_synced_leaves_another_holders_slot(self):
        state = self.setup_run(queue_mode="parallel")
        go(self.dir, state, "int", SHA1, NOW)
        state["slot"] = {"unit": "a", "sha": SHA2, "at": NOW, "head": None}
        record_synced(state, "int", SHA1)
        self.assertEqual(state["slot"]["unit"], "a")

    def test_record_synced_refuses_a_sha_that_is_not_the_go(self):
        state = self.setup_run()
        go(self.dir, state, "int", SHA1, NOW)
        with self.assertRaisesRegex(RunError, "no outstanding go for 2222222"):
            record_synced(state, "int", SHA2)
        self.assertTrue(sync_in_flight(state))

    def test_record_synced_refuses_without_a_go(self):
        state = self.setup_run()
        with self.assertRaisesRegex(RunError, "no outstanding go for 1111111"):
            record_synced(state, "int", SHA1)

    def test_record_synced_refuses_a_non_integration_unit(self):
        state = self.setup_run()
        go(self.dir, state, "int", SHA1, NOW)
        with self.assertRaisesRegex(RunError, "only the integration unit pushes directly"):
            record_synced(state, "a", SHA1)

    def test_record_synced_refuses_an_unknown_unit(self):
        state = self.setup_run()
        with self.assertRaises(RunError):
            record_synced(state, "nope", SHA1)

    def test_hold_keeps_the_go_sha_and_redo_clears_it(self):
        state = self.setup_run()
        go(self.dir, state, "int", SHA1, NOW)
        hold(self.dir, state, "int", "waiting", NOW)
        self.assertEqual(state["marks"]["int"]["go_sha"], SHA1)
        self.assertTrue(sync_in_flight(state))
        release(state, "int")
        redo(self.dir, state, "int", SHA1, "x")
        self.assertNotIn("go_sha", state["marks"]["int"])
        self.assertFalse(sync_in_flight(state))

    def test_yield_spends_the_integration_units_go(self):
        state = self.setup_run()
        go(self.dir, state, "int", SHA1, NOW)
        state["marks"]["int"]["synced_sha"] = SHA1
        yield_slot(state, "int", "stuck", NOW)
        self.assertFalse(sync_in_flight(state))
        self.assertNotIn("go_sha", state["marks"]["int"])
        self.assertNotIn("synced_sha", state["marks"]["int"])
        self.assertIn("go_head", state["marks"]["int"])  # its old final PR head stays unready, as for any unit
        self.assertIsNone(integration_block(state, "a"))

    def announce_sync(self, state, sha=SHA1):
        state["marks"].setdefault("int", {})["syncing"] = {"sha": sha, "at": NOW}

    def test_an_announced_sync_blocks_unit_merges(self):
        state = self.setup_run()
        self.announce_sync(state)
        self.assertTrue(sync_in_flight(state))
        self.assertEqual(integration_block(state, "a"), "integration sync in flight")
        self.assertFalse(reportable(state, "a"))
        self.assertIsNone(state["slot"])  # it takes no slot

    def test_redo_stop_merged_and_closed_end_an_announced_sync(self):
        for end in ("redo", "stop", "merged", "closed", "yield"):
            with self.subTest(end=end):
                self.dir = Path(tempfile.mkdtemp(dir=self.dir.parent)) / "run"
                state = self.setup_run(queue_mode="parallel" if end != "yield" else "serial")
                self.announce_sync(state)
                if end == "redo":
                    redo(self.dir, state, "int", SHA1, "stuck")
                elif end == "stop":
                    stop_gate(self.dir, state, "int", "dropped")
                elif end == "merged":
                    record_merged(state, "int", 9, more=False)
                elif end == "closed":
                    record_closed(state, "int", 9)
                else:
                    go(self.dir, state, "int", SHA2, NOW)
                    self.announce_sync(state)
                    yield_slot(state, "int", "stuck", NOW)
                self.assertNotIn("syncing", state["marks"]["int"])
                self.assertFalse(sync_in_flight(state))

    def test_an_unread_line_from_the_integration_unit_counts_with_the_run_dir(self):
        state = self.setup_run()
        (self.dir / "requests.log").write_text(f"a push {SHA2} feat/a\n")
        self.assertFalse(sync_in_flight(state, self.dir))
        with open(self.dir / "requests.log", "a") as f:
            f.write(f"int syncing {SHA1} integration/x\n")
        self.assertFalse(sync_in_flight(state))  # without the run dir only the state counts
        self.assertTrue(sync_in_flight(state, self.dir))
        self.assertEqual(integration_block(state, "a", self.dir), "integration sync in flight")
        state["requests_offset"] = (self.dir / "requests.log").stat().st_size  # a wait read them all
        self.assertFalse(sync_in_flight(state, self.dir))

    def test_merged_spends_the_integration_units_go(self):
        state = self.setup_run(queue_mode="parallel")
        go(self.dir, state, "int", SHA1, NOW)
        record_merged(state, "int", 9, more=False)
        self.assertNotIn("go_sha", state["marks"]["int"])
        self.assertFalse(sync_in_flight(state))

    def test_closed_spends_the_integration_units_go(self):
        state = self.setup_run(queue_mode="parallel")
        go(self.dir, state, "int", SHA1, NOW)
        record_closed(state, "int", 9)
        self.assertNotIn("go_sha", state["marks"]["int"])
        self.assertFalse(sync_in_flight(state))

    def test_record_synced_forgets_the_other_units_ready_marks(self):
        state = self.setup_run(queue_mode="parallel")
        ready = {"ready_head": f"7 {SHA2}", "ready_at": NOW, "remind_head": f"7 {SHA2}"}
        state["marks"]["a"] = {"head": SHA2, **ready}
        go(self.dir, state, "int", SHA1, NOW)
        state["marks"]["int"].update(ready)
        record_synced(state, "int", SHA1)
        self.assertEqual(state["marks"]["a"], {"head": SHA2})
        self.assertEqual(state["marks"]["int"]["ready_head"], f"7 {SHA2}")

    def report_orphan(self, state, unit, pr):
        state["marks"].setdefault(unit, {}).setdefault("orphans", []).append(pr)

    def test_a_reported_orphan_makes_the_final_pr_wait_until_it_merges(self):
        state = self.setup_run()
        record_merged(state, "a", 1, more=False)
        record_merged(state, "b", 2, more=False)
        self.report_orphan(state, "a", 9)
        self.assertEqual(late_units(state), ["a"])
        self.assertEqual(integration_block(state, "int"), "waits on a")
        self.assertFalse(reportable(state, "int"))
        self.assertFalse(final_due(state))
        record_merged(state, "a", 9, more=False)
        self.assertEqual(late_units(state), [])
        self.assertIsNone(integration_block(state, "int"))
        self.assertTrue(final_due(state))

    def test_a_reported_orphan_makes_the_final_pr_wait_until_it_closes(self):
        state = self.setup_run()
        record_merged(state, "a", 1, more=False)
        record_merged(state, "b", 2, more=False)
        self.report_orphan(state, "b", 9)
        self.assertEqual(integration_block(state, "int"), "waits on b")
        record_closed(state, "b", 9)
        self.assertIsNone(integration_block(state, "int"))

    def test_wrong_base(self):
        state = self.setup_run()
        self.assertEqual((pr_base(state, "a"), pr_base(state, "int")), ("integration/x", "main"))
        self.assertIsNone(wrong_base(state, "a", "integration/x"))
        self.assertEqual(wrong_base(state, "a", "main"), "targets main, not integration/x")
        self.assertIsNone(wrong_base(state, "int", "main"))
        self.assertEqual(wrong_base(state, "int", "integration/x"), "targets integration/x, not main")
        self.assertIsNone(wrong_base(state, "a", None))

    def test_a_default_run_has_no_wrong_base(self):
        state = self.init()
        add(state, "a")
        self.assertIsNone(pr_base(state, "a"))
        self.assertIsNone(wrong_base(state, "a", "elsewhere"))

    def test_stop_clears_the_go_sha(self):
        state = self.setup_run()
        go(self.dir, state, "int", SHA1, NOW)
        stop_gate(self.dir, state, "int", "gave up")
        self.assertFalse(sync_in_flight(state))

    def test_a_queued_request_does_not_block_the_slot_holder(self):
        state = self.setup_run()
        go(self.dir, state, "a", SHA2, NOW)  # takes the slot
        enqueue(self.dir, state, "int", SHA1, NOW)
        self.assertFalse(sync_in_flight(state))
        self.assertIsNone(integration_block(state, "a"))
        self.assertTrue(reportable(state, "a"))
        record_merged(state, "a", 7, more=False)
        self.assertIsNone(state["slot"])
        self.assertEqual(queue_head(state)["unit"], "int")

    def test_an_unrelated_units_go_does_not_block_another_unit(self):
        state = self.setup_run(queue_mode="parallel")
        go(self.dir, state, "a", SHA2, NOW)
        self.assertIsNone(integration_block(state, "b"))

    def test_queue_order_is_unchanged_in_a_default_run(self):
        state = self.init()
        add(state, "a")
        add(state, "b")
        add(state, "c")
        go(self.dir, state, "a", SHA2, NOW)
        enqueue(self.dir, state, "b", SHA2, NOW + 1)
        enqueue(self.dir, state, "c", SHA2, NOW + 2)
        state["queue"][1]["front"] = True
        self.assertEqual([e["unit"] for e in queue_order(state)], ["c", "b"])

    def test_a_pending_request_is_a_sync_in_flight(self):
        state = self.setup_run()
        state["pending"].append({"unit": "int", "sha": SHA1, "branch": "integration/x", "at": NOW})
        self.assertTrue(sync_in_flight(state))

    def test_integration_requests_jump_the_queue(self):
        state = self.setup_run()
        add(state, "c")
        go(self.dir, state, "a", SHA2, NOW)  # takes the slot
        state["units"]["b"]["prs"]["5"] = "OPEN"
        enqueue(self.dir, state, "c", SHA2, NOW)
        enqueue(self.dir, state, "b", SHA2, NOW + 1)  # an open PR: front
        enqueue(self.dir, state, "int", SHA1, NOW + 5)
        self.assertTrue({e["unit"]: e["front"] for e in state["queue"]}["b"])
        self.assertEqual([e["unit"] for e in queue_order(state)], ["int", "b", "c"])
        self.assertEqual(queue_head(state)["unit"], "int")

    def test_integration_waits_on_the_late_units(self):
        state = self.setup_run()
        self.assertEqual(integration_block(state, "int"), "waits on a, b")
        record_merged(state, "a", 1, more=False)
        self.assertEqual(integration_block(state, "int"), "waits on b")
        record_merged(state, "b", 2, more=False)
        self.assertIsNone(integration_block(state, "int"))

    def test_a_waiting_integration_unit_is_not_reportable(self):
        state = self.setup_run()
        self.assertFalse(reportable(state, "int"))
        record_merged(state, "a", 1, more=False)
        record_merged(state, "b", 2, more=False)
        self.assertTrue(reportable(state, "int"))

    def test_a_stopped_unit_does_not_make_integration_wait(self):
        state = self.setup_run()
        stop_gate(self.dir, state, "a", "gave up")
        record_merged(state, "b", 2, more=False)
        self.assertIsNone(integration_block(state, "int"))

    def test_a_default_run_has_no_block(self):
        state = self.init()
        add(state, "a")
        add(state, "b")
        self.open_unit(state, "a")
        go(self.dir, state, "a", SHA1, NOW)
        self.assertNotIn("go_sha", state["marks"]["a"])
        self.assertFalse(sync_in_flight(state))
        self.assertIsNone(integration_block(state, "a"))
        self.assertIsNone(integration_block(state, "b"))
        self.assertTrue(reportable(state, "a"))


class MergeQueueStateTest(RunStateTestCase):
    def mq(self, merge_queue="squash", **kwargs):
        return init_run(
            self.dir,
            repo="o/r",
            base="main",
            method=None,
            wip=None,
            queue_mode="merge-queue",
            now=NOW,
            merge_queue=merge_queue,
            **kwargs,
        )

    def ready(self, state, name="u1", **kwargs):
        add(state, name, **kwargs)
        self.open_unit(state, name)

    def test_merge_queue_mode_takes_the_queue_method(self):
        state = self.mq()
        self.assertEqual(state["method"], "squash")
        self.assertEqual(state["merge_queue"], {"method": "squash"})

    def test_given_method_is_ignored_in_merge_queue_mode(self):
        state = init_run(
            self.dir, repo="o/r", base="main", method="merge", wip=None, queue_mode="merge-queue", now=NOW,
            merge_queue="rebase",
        )  # fmt: skip
        self.assertEqual(state["method"], "rebase")

    def test_unknown_queue_method_stored_as_none(self):
        state = self.mq("unknown")
        self.assertIsNone(state["method"])
        self.assertEqual(state["merge_queue"], {"method": None})

    def test_no_queue_is_stored_as_none(self):
        self.assertIsNone(self.init()["merge_queue"])

    def test_merge_queue_mode_needs_a_queue(self):
        with self.assertRaisesRegex(RunError, "has no merge queue"):
            init_run(
                self.dir, repo="o/r", base="main", method="squash", wip=None, queue_mode="merge-queue", now=NOW,
                merge_queue="none",
            )  # fmt: skip

    def test_serial_refused_on_a_queued_base(self):
        with self.assertRaisesRegex(RunError, "requires the merge queue"):
            init_run(
                self.dir, repo="o/r", base="main", method="merge", wip=None, queue_mode="serial", now=NOW,
                merge_queue="merge",
            )  # fmt: skip

    def test_parallel_refused_on_a_queued_base(self):
        with self.assertRaisesRegex(RunError, "requires the merge queue"):
            init_run(
                self.dir, repo="o/r", base="main", method="merge", wip=None, queue_mode="parallel", now=NOW,
                merge_queue="unknown",
            )  # fmt: skip

    def test_method_is_required_without_a_queue(self):
        with self.assertRaisesRegex(RunError, "--method is required: main has no merge queue"):
            init_run(self.dir, repo="o/r", base="main", method=None, wip=None, queue_mode="serial", now=NOW)

    def test_integration_refuses_a_rebase_queue(self):
        with self.assertRaisesRegex(RunError, "the merge queue rebases: .*rebase"):
            self.mq("rebase", integration=INTEGRATION)

    def test_integration_refuses_an_unknown_queue_method(self):
        with self.assertRaisesRegex(RunError, "merge method is unknown"):
            self.mq("unknown", integration=INTEGRATION)

    def test_integration_with_a_squash_queue(self):
        self.assertEqual(self.mq("squash", integration=INTEGRATION)["method"], "squash")

    def test_old_run_loads_without_merge_queue(self):
        self.init()
        raw = json.loads((self.dir / "run.json").read_text())
        del raw["merge_queue"]
        raw["units"]["a"] = {"order": 0, "prereqs": [], "worktree": None, "specs": False}
        (self.dir / "run.json").write_text(json.dumps(raw))
        state = load(self.dir)
        self.assertIsNone(state["merge_queue"])
        self.assertIsNone(state["units"]["a"]["merge_queue"])

    def test_set_queue_merge_queue_without_queue_refused(self):
        state = self.init()
        with self.assertRaisesRegex(RunError, "has no merge queue"):
            set_option(state, "queue", "merge-queue", "none")
        self.assertEqual(state["queue_mode"], "serial")

    def test_set_queue_refuses_serial_on_a_queued_base(self):
        state = self.mq()
        with self.assertRaisesRegex(RunError, "requires the merge queue"):
            set_option(state, "queue", "serial", "squash")

    def test_set_queue_updates_the_stored_merge_queue(self):
        state = self.init()
        set_option(state, "queue", "merge-queue", "squash")
        self.assertEqual(state["merge_queue"], {"method": "squash"})
        self.assertEqual(state["method"], "squash")
        self.assertEqual(state["queue_mode"], "merge-queue")

    def test_set_queue_refuses_integration_with_a_rebase_queue(self):
        state = self.init()
        state["integration"] = dict(INTEGRATION, final_gate=False)
        with self.assertRaisesRegex(RunError, "rebase"):
            set_option(state, "queue", "merge-queue", "rebase")

    def test_set_queue_needs_the_detection(self):
        state = self.init()
        with self.assertRaisesRegex(RunError, "detected"):
            set_option(state, "queue", "parallel")
        self.assertEqual(state["queue_mode"], "serial")

    def test_bad_queue_mode_names_the_push_queue(self):
        state = self.init()
        with self.assertRaisesRegex(RunError, "push queue mode must be one of"):
            set_option(state, "queue", "fast", "none")

    def test_leaving_merge_queue_refused_while_a_unit_is_in_it(self):
        state = self.mq()
        self.ready(state)
        state["marks"]["u1"] = {"pr": 7, "head": SHA1}
        record_enqueued(state, "u1", 7, SHA1, NOW)
        with self.assertRaisesRegex(RunError, "'u1' is in the merge queue"):
            set_option(state, "queue", "serial", "none")
        self.assertEqual(state["queue_mode"], "merge-queue")

    def test_leaving_an_unknown_method_queue_needs_a_method(self):
        state = self.mq("unknown")
        self.assertIsNone(state["method"])
        with self.assertRaisesRegex(RunError, "--method"):
            set_option(state, "queue", "serial", "none")
        with self.assertRaisesRegex(RunError, "method must be one of"):
            set_option(state, "queue", "serial", "none", "fast")
        set_option(state, "queue", "serial", "none", "merge")
        self.assertEqual((state["queue_mode"], state["method"], state["merge_queue"]), ("serial", "merge", None))

    def test_method_is_refused_when_it_has_no_use(self):
        state = self.mq("squash")
        with self.assertRaisesRegex(RunError, "--method applies only"):
            set_option(state, "queue", "serial", "none", "merge")
        self.assertEqual(state["method"], "squash")
        set_option(state, "queue", "serial", "none")
        self.assertEqual((state["queue_mode"], state["method"]), ("serial", "squash"))

    def test_pushes_parallel(self):
        state = self.mq()
        self.assertTrue(pushes_parallel(state))
        state["queue_mode"] = "parallel"
        self.assertTrue(pushes_parallel(state))
        state["queue_mode"] = "serial"
        self.assertFalse(pushes_parallel(state))

    def test_merge_queue_mode_never_takes_the_slot(self):
        state = self.mq()
        self.ready(state)
        go(self.dir, state, "u1", SHA1, NOW)
        self.assertIsNone(state["slot"])
        with self.assertRaisesRegex(RunError, "not used in merge-queue mode"):
            enqueue(self.dir, state, "u1", SHA2, NOW)

    def test_record_enqueued_and_dequeued(self):
        state = self.mq()
        self.ready(state)
        record_enqueued(state, "u1", 7, SHA1, NOW)
        self.assertEqual(state["units"]["u1"]["merge_queue"], {"pr": 7, "head": SHA1, "at": NOW})
        self.assertEqual(record_dequeued(state, "u1"), 7)
        self.assertIsNone(state["units"]["u1"]["merge_queue"])

    def test_record_enqueued_refused_outside_merge_queue_mode(self):
        state = self.init()
        self.ready(state)
        with self.assertRaisesRegex(RunError, "merge-queue mode"):
            record_enqueued(state, "u1", 7, SHA1, NOW)

    def test_record_enqueued_refused_held_stopped_done(self):
        state = self.mq()
        for name in ("h", "s", "d"):
            self.ready(state, name)
        hold(self.dir, state, "h", "waiting", NOW)
        stop_gate(self.dir, state, "s", "gave up")
        record_merged(state, "d", 3, more=False)
        for name, text in (("h", "held"), ("s", "stopped"), ("d", "done")):
            with self.subTest(name), self.assertRaisesRegex(RunError, text):
                record_enqueued(state, name, 7, SHA1, NOW)

    def test_record_enqueued_refused_twice_and_for_a_bad_sha(self):
        state = self.mq()
        self.ready(state)
        with self.assertRaisesRegex(RunError, "40-character"):
            record_enqueued(state, "u1", 7, "abc", NOW)
        record_enqueued(state, "u1", 7, SHA1, NOW)
        with self.assertRaisesRegex(RunError, "already in the merge queue as PR #7"):
            record_enqueued(state, "u1", 8, SHA1, NOW)

    def test_record_dequeued_refused_when_not_enqueued(self):
        state = self.mq()
        self.ready(state)
        with self.assertRaisesRegex(RunError, "not in the merge queue"):
            record_dequeued(state, "u1")

    def test_merged_and_closed_clear_the_entry(self):
        state = self.mq()
        self.ready(state, "a")
        self.ready(state, "b")
        record_enqueued(state, "a", 1, SHA1, NOW)
        record_enqueued(state, "b", 2, SHA1, NOW)
        record_merged(state, "a", 1, more=False)
        record_closed(state, "b", 2)
        self.assertIsNone(state["units"]["a"]["merge_queue"])
        self.assertIsNone(state["units"]["b"]["merge_queue"])

    def test_dequeue_due_reasons(self):
        state = self.mq()
        self.ready(state, "u2")
        self.ready(state, "u1")
        self.assertIsNone(dequeue_due(state, "u1"))
        record_enqueued(state, "u1", 7, SHA1, NOW)
        self.assertIsNone(dequeue_due(state, "u1"))
        hold(self.dir, state, "u1", "needs a look", NOW)
        self.assertEqual(dequeue_due(state, "u1"), "held: needs a look")
        release(state, "u1")
        stop_gate(self.dir, state, "u1", "gave up")
        self.assertEqual(dequeue_due(state, "u1"), "stopped")

    def test_dequeue_due_after_and_go(self):
        state = self.mq()
        self.ready(state, "u2")
        self.ready(state, "u1")
        record_enqueued(state, "u1", 7, SHA1, NOW)
        add_unit(state, "u1", prereqs=None, branch=None, worktree=None, specs=None, after=["u2"])
        self.assertEqual(dequeue_due(state, "u1"), "merges after u2")
        record_merged(state, "u2", 2, more=False)
        self.assertIsNone(dequeue_due(state, "u1"))
        go(self.dir, state, "u1", SHA2, NOW)
        self.assertEqual(dequeue_due(state, "u1"), "push approved")
        self.assertIsNone(dequeue_due(state, "u2"))

    def test_dequeue_due_head_moved(self):
        state = self.mq()
        self.ready(state, "u1")
        record_enqueued(state, "u1", 7, SHA1, NOW)
        state["marks"].setdefault("u1", {})["head"] = SHA1
        self.assertIsNone(dequeue_due(state, "u1"))
        go(self.dir, state, "u1", SHA2, NOW)
        self.assertEqual(dequeue_due(state, "u1"), "push approved")
        # The child pushed: the watcher drops the go mark and polls the new head.
        state["marks"]["u1"].pop("go_head")
        state["marks"]["u1"]["head"] = SHA2
        self.assertEqual(dequeue_due(state, "u1"), "head moved")
        record_dequeued(state, "u1")
        self.assertIsNone(dequeue_due(state, "u1"))

    def test_dequeue_due_head_moved_for_the_integration_unit_after_synced(self):
        state = self.mq(integration=INTEGRATION)
        add_unit(state, "int", prereqs=None, branch=None, worktree=None, specs=None, integration=True)
        self.open_unit(state, "int")
        record_enqueued(state, "int", 9, SHA1, NOW)
        marks = state["marks"].setdefault("int", {})
        marks["head"] = SHA1
        marks["go_sha"] = SHA2
        self.assertEqual(dequeue_due(state, "int"), "push approved")
        marks.pop("go_sha")  # SYNCED seen
        marks["head"] = SHA2
        self.assertEqual(dequeue_due(state, "int"), "head moved")

    def test_dequeue_due_final_pr_waits_on_late_unit(self):
        state = self.mq(integration=INTEGRATION)
        add_unit(state, "int", prereqs=None, branch=None, worktree=None, specs=None, integration=True)
        self.open_unit(state, "int")
        record_enqueued(state, "int", 9, SHA1, NOW)
        self.assertIsNone(dequeue_due(state, "int"))
        self.ready(state, "late")
        self.assertEqual(dequeue_due(state, "int"), "waits on late")


if __name__ == "__main__":
    unittest.main()
