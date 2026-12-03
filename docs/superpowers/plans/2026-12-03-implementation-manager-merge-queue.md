# Implementation Manager Merge Queue Mode Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A third push-queue mode, `merge-queue`, in which every covered push gets `go` at once and the manager sends ready PRs to GitHub's merge queue instead of merging them, with removals routed back to the child.

**Architecture:** `runstate.py` gains the mode, a per-unit merge-queue entry and one derived predicate, `dequeue_due`, that says when an enqueued PR must come back out; `run.py` prints `mq-remove <unit> <pr>` whenever a command makes that predicate true, and its `mq-add`/`mq-remove` commands call GitHub. `prstate.py` detects the queue, polls queue membership and removal, and judges readiness per mode. `watcher.py` drops `BEHIND`, holds `READY` while a unit is enqueued, and reports `DEQUEUED`. The skill text routes the new lines.

**Tech Stack:** Python 3.9+ standard library, `gh` CLI (GraphQL), unittest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-03-implementation-manager-merge-queue-design.md`

## Global Constraints

- Plugin scripts are Python 3.9+, standard library only, invoked through `python3`. `from __future__ import annotations` as in the existing files.
- Run `ruff check .` and `ruff format .` from the repo root before each commit.
- Tests run with `python3 -m unittest discover -s plugins/implementation-manager/tests` (from the repo root); all must pass at every commit.
- `run.json`, `gates.log` and `pushes.log` are written only by the script.
- SKILL.md stays under 17,500 characters (`tests/test_skill_text.py`) and never contains a dollar sign followed by a digit.
- READMEs are in Simplified Technical English (AGENTS.md "Documentation").
- "Push queue" is the manager's own (`queue`, `NEXT`, the slot); "merge queue" is GitHub's. Every doc line and output that could mean either says which.
- Bump `plugins/implementation-manager/.claude-plugin/plugin.json` to `0.11.0`.
- Any work not done as the spec says goes in `docs/deferred/`; any known sub-optimal choice in `docs/tech-debt/` (with its row in that folder's README), in the same PR.

## Decisions this plan makes (beyond the spec)

- **`dequeue due` is derived, not stored.** The spec says each trigger "marks the unit `dequeue due` in `run.json` in the same write". This plan computes it instead: `runstate.dequeue_due(state, unit, run_dir)` is true for an enqueued unit that is held, stopped, `--after`-blocked, has an outstanding `go`, or (the final PR) has an integration block. Every trigger already writes that state before the manager's `gh` call, so the watcher's suppression works the same, and no trigger can forget to set a mark. `run.py` prints `mq-remove <unit> <pr>` for each unit that becomes due during any locked command (compare before and after).
- **The script talks to the merge queue, in one command each way.** `run.py mq-add <run> <unit> <pr> <sha>` adds the PR with GraphQL `enqueuePullRequest` (with `expectedHeadOid`) and records it; `run.py mq-remove <run> <unit>` removes it with `dequeuePullRequest` and records it. These replace the spec's `gh pr merge` + `run.py enqueued` and `gh` + `run.py dequeued` pairs. Reasons: `gh pr merge` on a queue branch calls `enablePullRequestAutoMerge`, which turns on auto-merge when the PR cannot queue at once (the auto-merge path the spec rules out), while `enqueuePullRequest` only queues at once; `gh` has no dequeue command; both mutations need the PR's node id, which the script fetches. The `mq-` prefix keeps them apart from the push queue's `queue`.
- **Removing is confirmed by state, not by error text.** GitHub's error texts for dequeuing a PR that is not queued or already merged are undocumented. `mq-remove` treats any mutation error by polling the PR: `MERGED` prints `merged <unit> <pr>` (entry kept, the watcher's `MERGED` follows); open and not in the queue records the removal; anything else is refused with the error.
- **Detection:** `mergeQueue(branch:)` non-null means a queue. Its `configuration.mergeMethod` may be null without admin rights, so the method falls back to the REST rules endpoint's `merge_queue` rule (`parameters.merge_method`), and is stored as `null` (unknown) when neither gives it (classic protection without admin). Integration mode refuses an unknown method, as for rebase, and the manager asks the owner; the owner's answer is passed as `init --assume-merge-queue <method>`.
- **`--assume-merge-queue none|merge|squash|rebase|unknown`** on `init` and `set queue` skips detection and stands in for it: tests and eval scaffolds use it, and so does the manager with an owner's answer.
- **No `BLOCKED` rule.** Live PRs that are ready to queue report `CLEAN` (checked on a ruleset queue and a classic one), so the spec's conditional `BLOCKED` rule and its `reviewDecision`/`mergeable` fields are dropped. `BEHIND` is still accepted in merge-queue mode.
- **No run URL in `DEQUEUED`.** `RemovedFromMergeQueueEvent` gives a `reason` string and no run. The child finds the failing `merge_group` run itself.
- **`DEQUEUED` is confirmed** by a second poll `confirm_seconds` later, like `READY`.
- **Whether a push removes a queued PR is unconfirmed**, and the design does not depend on it: `go` makes `dequeue_due` true, so the manager takes the PR out before the child pushes.

## Review Focus

1. A PR that leaves the merge queue because the child pushed a new head (after a `go`) must not produce `DEQUEUED` or a message: the head differs from the enqueued head.
2. The manager's own removal (hold, stop, `go`…) must not produce `DEQUEUED`: `dequeue_due` is true when the watcher sees the PR out of the queue.
3. A PR enqueued and then merged by GitHub before the watcher's next poll: `MERGED` must still be reported, the entry cleared, and no `DEQUEUED`.
4. `wait` during the confirm window after enqueue (GitHub may show the PR as not yet in the queue on the first poll after `mq-add`): no `DEQUEUED` from one poll.
5. A run begun before 0.11.0 loads with no `merge_queue` key and no unit entries, and behaves exactly as before.

---

### Task 1: Run state: the mode, the queue's method, enqueue entries and `dequeue_due`

**Files:**
- Modify: `plugins/implementation-manager/scripts/runstate.py`
- Test: `plugins/implementation-manager/tests/test_runstate.py` (new class `MergeQueueStateTest`)

**Interfaces:**
- Produces:
  - `QUEUE_MODES = ("serial", "parallel", "merge-queue")`
  - `NO_QUEUE = "none"`, `UNKNOWN_METHOD = "unknown"`: detection results besides a method.
  - `init_run(run_dir, *, repo, base, method: str | None, wip, queue_mode, now, integration=None, merge_queue: str = NO_QUEUE) -> dict`. `merge_queue` is `"none"`, `"unknown"` or the base's merge-queue method (`merge|squash|rebase`). Stores `state["merge_queue"] = None` for `"none"`, else `{"method": m}` with `m` None for `"unknown"`. In `merge-queue` mode `state["method"]` is the queue's method (or None when unknown) and a given `method` is ignored; otherwise `method` is required (`"--method is required: <base> has no merge queue"`).
  - `check_mode(queue_mode: str, merge_queue: str, base: str, integration: bool) -> None` raising `RunError` (shared by `init_run` and `set_option`).
  - `pushes_parallel(state) -> bool`: `state["queue_mode"] != "serial"`.
  - Unit record field `"merge_queue": None | {"pr": int, "head": str, "at": float}`.
  - `record_enqueued(state, unit, pr: int, head: str, now: float) -> None`
  - `record_dequeued(state, unit) -> int` (returns the PR number)
  - `dequeue_due(state, unit, run_dir: Path | None = None) -> str | None` (the reason, or None)
  - `set_option(state, "queue", value, merge_queue: str | None = None)`: the caller passes the detection result for `queue` (required for that key), and the stored `merge_queue` is updated.

- [ ] **Step 1: Write the failing tests**

```python
class MergeQueueStateTest(unittest.TestCase):
    # setUp: a temp run dir; helper self.mq() = init_run(..., method=None, queue_mode="merge-queue", merge_queue="squash")

    def test_merge_queue_mode_takes_the_queue_method(self):
        state = self.mq()
        self.assertEqual(state["method"], "squash")
        self.assertEqual(state["merge_queue"], {"method": "squash"})

    def test_unknown_queue_method_stored_as_none(self):   # merge_queue="unknown" -> {"method": None}, state["method"] None

    def test_merge_queue_mode_needs_a_queue(self):
        with self.assertRaisesRegex(RunError, "has no merge queue"):
            init_run(..., queue_mode="merge-queue", merge_queue="none", method="squash")

    def test_serial_refused_on_a_queued_base(self):
        with self.assertRaisesRegex(RunError, "requires the merge queue"):
            init_run(..., queue_mode="serial", merge_queue="merge", method="merge")

    def test_integration_refuses_a_rebase_queue(self):
        with self.assertRaisesRegex(RunError, "rebase"):
            init_run(..., queue_mode="merge-queue", merge_queue="rebase", integration={...})

    def test_integration_refuses_an_unknown_queue_method(self):   # "merge method is unknown"

    def test_old_run_loads_without_merge_queue(self):
        # write a run.json without "merge_queue" and without unit "merge_queue"; load backfills None for both
    def test_set_queue_merge_queue_without_queue_refused(self): ...
    def test_merge_queue_mode_never_takes_the_slot(self):
        # go() in merge-queue mode leaves state["slot"] None; enqueue() raises "not used in merge-queue mode"
    def test_record_enqueued_and_dequeued(self):
        record_enqueued(state, "u1", 7, SHA1, NOW)
        self.assertEqual(state["units"]["u1"]["merge_queue"], {"pr": 7, "head": SHA1, "at": NOW})
        self.assertEqual(record_dequeued(state, "u1"), 7)
        self.assertIsNone(state["units"]["u1"]["merge_queue"])
    def test_record_enqueued_refused_outside_merge_queue_mode(self): ...   # "merge-queue mode"
    def test_record_enqueued_refused_held_stopped_done(self): ...
    def test_record_dequeued_refused_when_not_enqueued(self): ...          # "not in the merge queue"
    def test_merged_and_closed_clear_the_entry(self): ...
    def test_dequeue_due_reasons(self):
        # enqueued u1: None; hold -> "held: <reason>"; stop -> "stopped"; unit --after u2 (unmerged) -> "merges after u2";
        # go with a new sha -> "push approved"; not enqueued -> None in every case
    def test_dequeue_due_final_pr_waits_on_late_unit(self):
        # integration run, integration unit enqueued, a new unit added -> "waits on <unit>"
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -k MergeQueueStateTest -v`
Expected: FAIL (ImportError on `record_enqueued`, or TypeError on `merge_queue=`).

- [ ] **Step 3: Implement in `runstate.py`**

- Error texts: merge-queue mode with no queue: `"<base> has no merge queue; use serial or parallel"`; serial/parallel with a queue: `"<base> requires the merge queue: GitHub cannot merge into it directly; use merge-queue"`; integration with a rebase queue: the existing rebase refusal text, prefixed `"the merge queue rebases: "`; integration with an unknown method: `"the merge queue's merge method is unknown (no admin rights to read it): ask the owner, then pass --assume-merge-queue <method>"`.
- `load` backfills `state["merge_queue"] = None` and each unit's `"merge_queue": None`; `add_unit` creates units with `"merge_queue": None`.
- Replace the two `== "parallel"` tests (`enqueue`, `reportable`) with `pushes_parallel(state)`; `enqueue`'s refusal names the mode: `f"queue is not used in {state['queue_mode']} mode; answer with go"`.
- `record_enqueued` refuses: not merge-queue mode, unknown, done, stopped (`_refuse_stopped`), held (`_refuse_held`), already enqueued (`"already in the merge queue as PR #<pr>"`), bad sha (`_check_sha`).
- `record_merged` and `record_closed` set the unit's `merge_queue` to None.
- `dequeue_due` order: stopped, held (`f"held: {reason}"`), `--after` unmerged and unstopped (`f"merges after {', '.join(units)}"`), `"go_head" in marks or "go_sha" in marks` (`"push approved"`), `integration_block(state, unit, run_dir)` (its text). None when the unit has no entry.

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -v`
Expected: all PASS (existing callers of `init_run` pass `method` positionally by keyword and no `merge_queue`, which defaults to None: serial/parallel stay valid).

- [ ] **Step 5: Commit**

```bash
git add plugins/implementation-manager/scripts/runstate.py plugins/implementation-manager/tests/test_runstate.py
git commit -m "implementation-manager: merge-queue mode in the run state"
```

---

### Task 2: PR state: detection, queue membership, removal and per-mode readiness

**Files:**
- Modify: `plugins/implementation-manager/scripts/prstate.py`
- Modify: `plugins/implementation-manager/tests/fakes.py` (`make_pr` gains `in_queue=False` and `removed=None`, a `(reason, created_at)` pair for the last removal event, `created_at` an ISO-8601 string like GitHub's `createdAt`; `FakeGh` answers by query: a `mergeQueue` query from `queues=`, the rules endpoint from `rules=`, the node-id query and the two mutations from `mutations=`, each a scripted queue like `polls`)
- Test: `plugins/implementation-manager/tests/test_prstate.py`

**Interfaces:**
- Produces:
  - `merge_queue_method(repo: str, base: str, gh) -> str`: `"none"`, `"unknown"` or `"merge" | "squash" | "rebase"`; raises `GhError`.
  - `Summary` new fields: `in_queue: bool`, `removed: str | None` (the reason token of the latest removal, or None for none or `merged`), `removed_at: float | None` (its `createdAt` as epoch seconds).
  - `Summary.reasons(merge_queue: bool = False) -> str`
  - `REMOVAL_REASONS = {"failed_checks": "ci-failed", "checks_timed_out": "ci-timeout", "merge_conflict": "conflict", "manual": "manual"}`; `merged` is not a removal (None); any other reason is `unknown`.
  - `check_once(..., merge_queue: bool = False)` passes it to `reasons`.
  - `enqueue_pr(repo: str, pr: int, head: str, gh) -> None`: raises `GhError` with GitHub's message when it does not queue.
  - `dequeue_pr(repo: str, pr: int, gh) -> str`: `"removed"` or `"merged"`; raises `GhError` otherwise (see Decisions: on a mutation error it polls the PR to decide).

- [ ] **Step 1: Write the failing tests**

```python
def test_detects_queue_method(self):           # mergeQueue {configuration:{mergeMethod:"SQUASH"}} -> "squash"
def test_method_from_rules_when_config_hidden(self):   # configuration null; rules [{"type":"merge_queue","parameters":{"merge_method":"REBASE"}}] -> "rebase"
def test_method_unknown_without_either(self):  # configuration null; rules [] -> "unknown"
def test_no_queue_is_none(self):               # mergeQueue null -> "none", and no rules call
def test_detection_gh_error_raises(self):
def test_summary_reads_queue_fields(self):      # make_pr(in_queue=True) -> s.in_queue is True
def test_in_queue_is_a_reason(self):            # make_pr(in_queue=True).reasons() contains " in-merge-queue"
def test_behind_ready_in_merge_queue_mode(self):
    s = summarize(make_pr(merge="BEHIND"))
    self.assertIn("merge=BEHIND", s.reasons())
    self.assertEqual(s.reasons(merge_queue=True), "")
def test_blocked_never_ready(self):             # merge="BLOCKED" is a reason in both modes
def test_removal_reason_token(self):
    s = summarize(make_pr(removed=("failed_checks", "2026-12-03T10:00:00Z")))
    self.assertEqual((s.removed, s.removed_at), ("ci-failed", 1796292000.0))
    self.assertEqual(summarize(make_pr(removed=("roll_back", "2026-12-03T10:00:00Z"))).removed, "unknown")
    self.assertIsNone(summarize(make_pr(removed=("merged", "2026-12-03T10:00:00Z"))).removed)
def test_enqueue_pr_sends_expected_head(self):  # the mutation call carries pullRequestId from the node query and expectedHeadOid=head
def test_dequeue_pr_removed(self):              # mutation ok -> "removed"
def test_dequeue_pr_error_then_merged(self):    # mutation raises GhError; poll shows MERGED -> "merged"
def test_dequeue_pr_error_not_in_queue(self):   # mutation raises; poll shows OPEN, in_queue False -> "removed"
def test_dequeue_pr_error_still_queued(self):   # mutation raises; poll shows in_queue True -> raises GhError
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -k test_prstate -v`
Expected: FAIL (AttributeError / TypeError on new fields).

- [ ] **Step 3: Implement in `prstate.py`**

- Use the exact names in "GitHub facts" below. `QUERY` adds `isInMergeQueue` and the last removal timeline item.
- `reasons(merge_queue=True)`: `merge=BEHIND` is not a reason. `in_queue` adds ` in-merge-queue` in either mode.
- `enqueue_pr` and `dequeue_pr` read the PR's node id (`pullRequest(number:){id}`), then run the mutation, through `gh api graphql` like `poll_pr`.

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add plugins/implementation-manager/scripts/prstate.py plugins/implementation-manager/tests/fakes.py plugins/implementation-manager/tests/test_prstate.py
git commit -m "implementation-manager: poll merge queue state and readiness per mode"
```

---

### Task 3: Watcher: no `BEHIND`, no `READY` while enqueued, `DEQUEUED`

**Files:**
- Modify: `plugins/implementation-manager/scripts/watcher.py`
- Test: `plugins/implementation-manager/tests/test_watcher.py` (new class `MergeQueueWatchTest`)

**Interfaces:**
- Consumes: Task 1 (`record_enqueued`, `dequeue_due`, `pushes_parallel`, unit `merge_queue`), Task 2 (`Summary.in_queue`, `Summary.removed`, `reasons(merge_queue=)`).
- Produces: event line `DEQUEUED <unit> <pr> <sha7> <reason>`; event kind `DEQUEUED` placed first in the priority order (before `READY`).

- [ ] **Step 1: Write the failing tests**

```python
# All in a merge-queue run (init_run(..., queue_mode="merge-queue", merge_queue="squash")), u1 open with PR 7.
def test_behind_never_reported(self):                         # merge="BEHIND" for long -> no BEHIND line
def test_ready_when_behind(self):                             # merge="BEHIND", green -> "READY u1 7 <head>"
def test_no_ready_while_enqueued(self):                       # record_enqueued; PR in_queue=True, green -> Timeout, no READY/REMIND
def test_dequeued_after_confirm(self):
    # enqueued at HEAD_A; polls: in_queue=False, removed=("failed_checks", <ISO time after the enqueue>), twice 30 s apart -> "DEQUEUED u1 7 aaaaaaa ci-failed"
def test_older_removal_reason_not_used(self):   # removal createdAt before the enqueue -> "DEQUEUED u1 7 aaaaaaa unknown"
def test_dequeued_without_removal_event_is_unknown(self):   # out of queue, removed None -> "DEQUEUED u1 7 aaaaaaa unknown"
    # and run.json u1 merge_queue is None afterwards
def test_one_poll_out_of_queue_is_not_dequeued(self):        # first poll out, second in_queue=True -> no DEQUEUED
def test_new_head_is_not_a_removal(self):                     # enqueued HEAD_A, PR now HEAD_B out of queue -> no DEQUEUED
def test_own_removal_not_reported(self):                      # enqueued, then hold(); PR out of queue -> no DEQUEUED
def test_merged_after_enqueue(self):                          # enqueued; poll state MERGED -> "MERGED u1 7"; no DEQUEUED
def test_stalled_names_merge_queue(self):                     # in_queue for the stall period -> "STALLED u1 7 head=aaaaaaa in-merge-queue"
def test_serial_run_unchanged(self):                          # serial run, merge="BEHIND" for the slot holder -> BEHIND as before
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -k MergeQueueWatchTest -v`
Expected: FAIL.

- [ ] **Step 3: Implement in `watcher.py`**

- In `_unit_events`: `mq = state["queue_mode"] == "merge-queue" and summary.base == state["base"]`; use `summary.reasons(merge_queue=mq)`; `serial` stays as is, `responsible = holder or pushes_parallel(state)`; skip the `BEHIND` event when `state["queue_mode"] == "merge-queue"`.
- `waiting` also counts a unit with a `merge_queue` entry, so no `READY` or `REMIND` and the candidate is dropped.
- `DEQUEUED`: entry present, summary `OPEN`, `not summary.in_queue`, `summary.head == entry["head"]`, `dequeue_due(state, unit) is None`; the reason is `summary.removed` when `summary.removed_at` is at or after `entry["at"] - 60` (clock skew), else `"unknown"`. Keep a mark `dequeue_seen` `{"key": f"{pr} {head} {entry['at']}", "at": now}`; report once `now - at >= timings.confirm_seconds`; the event's mark callback clears the unit's `merge_queue` entry and the `dequeue_seen` mark. Drop `dequeue_seen` whenever the PR is back in the queue or the condition fails.
- `_next_poll_at` also wakes for a pending `dequeue_seen` confirm.
- Docstring of `pr_event` and the module's event list name `DEQUEUED`.

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add plugins/implementation-manager/scripts/watcher.py plugins/implementation-manager/tests/test_watcher.py
git commit -m "implementation-manager: watcher reports DEQUEUED and drops BEHIND in merge-queue mode"
```

---

### Task 4: `run.py`: detection in `init` and `set`, `enqueued`, `dequeue`, status lines

**Files:**
- Modify: `plugins/implementation-manager/scripts/run.py`
- Modify: `plugins/implementation-manager/scripts/verdict.py` only if `event_target` needs to ignore `DEQUEUED` explicitly
- Modify: `plugins/implementation-manager/evals/*/scaffold.sh` (add `--assume-merge-queue none` to each `init`, which would otherwise call `gh`)
- Test: `plugins/implementation-manager/tests/test_run_cli.py` (new class `MergeQueueCliTest`; `CliTestCase.init` adds `--assume-merge-queue none` by default, and so does every other `init` or `set … queue` call in the existing tests, so no test reaches the real `gh`)

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces (CLI):
  - `init <dir> --repo O/R --base B [--method M] [--queue serial|parallel|merge-queue] [--assume-merge-queue none|unknown|merge|squash|rebase] …`. No `--queue`: detect (or take `--assume-merge-queue`), then `merge-queue` or `serial`. Prints `queue <mode>` and, in merge-queue mode, `merge queue on <base>: <method or unknown>`; with `--method` given in merge-queue mode also `--method ignored: the merge queue sets the method`. `--method` is required unless the mode ends up `merge-queue`.
  - `set <dir> queue <mode> [--assume-merge-queue …]` detects the same way and prints, for `parallel` and `merge-queue`, each still-queued request as `queued <unit> <sha>`.
  - `mq-add <dir> <unit> <pr> <sha>`: refused unless merge-queue mode, the PR targets `<base>` (from the unit's polled `base` mark when present) and `record_enqueued` would accept it; then `prstate.enqueue_pr`, then `record_enqueued` under the lock. Prints `mq-added <unit> <pr>`. A `GhError` is refused with GitHub's message (the manager files a decision item, as for a failed merge today).
  - `mq-remove <dir> <unit>`: `prstate.dequeue_pr` on the unit's entry, then `record_dequeued`; prints `mq-removed <unit> <pr>`, or `merged <unit> <pr>` (entry kept; the watcher's `MERGED` follows).
  - Any locked command prints `mq-remove <unit> <pr>` for each unit `dequeue_due` turned true during it (before/after comparison in `_run`), after the command's own output.
  - `status`: header `queue merge-queue (merge queue on <base>: <method or unknown>)`; open-unit entry `<label> PR #<pr> in merge queue` when enqueued; under "needs the manager" `mq-remove due <unit> PR #<pr>: <reason>`; no `ready since` line for an enqueued unit; no `slot holder … behind base` outside serial mode (already so).
  - `check <dir> <unit>` passes `merge_queue=True` for a merge-queue run's PR to the base.

- [ ] **Step 1: Write the failing tests**

```python
def test_init_detects_queue(self):           # FAKE_GH answers mergeQueue squash; init without --queue/--method -> queue_mode "merge-queue", method "squash"; stdout has "queue merge-queue"
def test_init_no_queue_is_serial(self):      # mergeQueue null -> "serial"
def test_init_refuses_serial_on_queue(self): # --queue serial, queue present -> exit 1, stderr "requires the merge queue"
def test_init_needs_method_without_queue(self):
def test_assume_merge_queue_skips_gh(self):  # no FAKE_GH; --assume-merge-queue none works offline
def test_mq_add_then_status(self):           # FAKE_GH enqueue ok -> "mq-added u1 7"; status shows "u1 PR #7 in merge queue"
def test_mq_add_error_refused(self):         # FAKE_GH enqueue error -> exit 1 with GitHub's message; no entry recorded
def test_hold_prints_mq_remove(self):        # enqueued u1, `hold u1 question` prints "mq-remove u1 7"; status lists "mq-remove due u1 PR #7: held: question"
def test_go_prints_mq_remove(self):          # enqueued u1 with marks head HEAD_A, `go u1 <SHA1>` prints "mq-remove u1 7"
def test_mq_remove_records(self):            # FAKE_GH dequeue ok -> "mq-removed u1 7"; entry gone; no "mq-remove due"
def test_set_queue_merge_queue_detects(self):
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -k MergeQueueCliTest -v`
Expected: FAIL.

- [ ] **Step 3: Implement in `run.py`**

- The FAKE_GH script in `test_run_cli.py` answers by query: a query containing `mergeQueue` from `data["merge_queue"]`, the rules endpoint from `data["rules"]`, `enqueuePullRequest`/`dequeuePullRequest` from `data["enqueue"]`/`data["dequeue"]` (a string starting `error:` exits 1 with the rest on stderr), the node-id query from `data["node"]`, else `data["graphql"]`.
- Update the module docstring's command list (the CLI's `--help` is the internals doc).
- `prstate.GhError` from detection in `init`/`set` is refused (exit 1) with the error.

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add plugins/implementation-manager/scripts/run.py plugins/implementation-manager/tests/test_run_cli.py plugins/implementation-manager/evals
git commit -m "implementation-manager: run.py detects the merge queue, adds and removes PRs"
```

---

### Task 5: Skill text, references, docs, version

**Files:**
- Modify: `plugins/implementation-manager/skills/implementation-manager/SKILL.md`
- Modify: `…/references/setup.md`, `merge-bar.md`, `events.md`, `commands.md`, `integration.md` (final PR only), `finishing.md` if it names `--method`
- Modify: `plugins/implementation-manager/ARCHITECTURE.md`, `README.md`
- Create: `docs/tech-debt/TD-0018-implementation-manager-pre-merge-queue-runs.md`; add its row to `docs/tech-debt/README.md`
- Modify: `plugins/implementation-manager/.claude-plugin/plugin.json` (`0.11.0`)
- Test: `plugins/implementation-manager/tests/test_skill_text.py`

- [ ] **Step 1: Write the failing tests** in `test_skill_text.py`

```python
def test_dequeued_has_an_event_row(self):     # events.md has a row starting "| `DEQUEUED"
def test_merge_bar_names_mq_add(self):        # merge-bar.md contains "run.py mq-add"
def test_mq_remove_lines_handled(self):       # events.md names both "mq-remove due" and the printed "mq-remove <unit> <pr>"
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -k test_skill_text -v`
Expected: FAIL.

- [ ] **Step 3: Write the text**

- setup.md step 3: `init` without `--queue` unless the owner asked for parallel; `--method` only when `init` refuses for its lack (the base has no merge queue); then choose as step 2 does today. The first tracker line names the mode ("merging through the merge queue"). Integration-mode setup: a rebase merge queue is refused like `--method rebase`; an unknown method is refused too, so ask the owner which method the queue uses and run `init` again with `--assume-merge-queue <method>`.
- merge-bar.md "Merge": in merge-queue mode, for a PR to `<base>`: `run.py mq-add <run> <unit> <pr> <sha>` (never `gh pr merge`, which turns on auto-merge when the PR cannot queue at once); reply one line `<unit> PR #<pr> in the merge queue`; "After a merge" runs on the watcher's `MERGED`. A refusal other than a moved head is filed as a decision item, as a failed merge is today. Unit PRs into the integration branch merge directly as today.
- events.md: a `DEQUEUED` row (spec "When the queue removes a PR", including the already-held case; the message names the reason and tells the child to find the failing `merge_group` run); the `MERGED` row says an enqueued PR's `MERGED` is expected; the `STALLED` row mentions `in-merge-queue`; "On every user message" gains `mq-remove due <unit> PR #<pr>: <reason>` → `run.py mq-remove <run> <unit>`; a rule that any command printing `mq-remove <unit> <pr>` is followed at once by `run.py mq-remove <run> <unit>`; a `merged <unit> <pr>` from `mq-remove` waits for the watcher's `MERGED`, and a hold or question it was for becomes the existing `pr-merged` follow-up item; the plan-change row: `set queue <mode>` is refused on a queued base, so in merge-queue mode the owner cannot switch to serial.
- commands.md: `init`, `set`, `mq-add`, `mq-remove`, the `mq-remove` print, the status lines, the `DEQUEUED` event.
- SKILL.md: `go` row and a red flag ("The PR is in the merge queue; the hold can wait" → "`mq-remove <unit> <pr>` printed: run `run.py mq-remove` now"); another ("Merge it with `gh pr merge`" → "In merge-queue mode, `run.py mq-add`"); add `mq-add`/`mq-remove` to the command table. Stay under the limit; detail goes in references.
- ARCHITECTURE.md: push queue section (third mode), the merge-queue entry and `dequeue_due`, why the script uses `enqueuePullRequest` and not `gh pr merge`, the event table (`DEQUEUED`, `BEHIND` not in merge-queue mode, `READY` held while enqueued), and the "push queue" vs "merge queue" note.
- The spec's "To verify" section: add a line under each item with what this plan's "GitHub facts" found (item 5 stays unconfirmed, and why the design does not depend on it).
- README.md: replace the "By default, only one child at a time can push" bullet with two STE sentences: when the base branch has a merge queue, the children push in parallel and the manager adds their PRs to the merge queue; otherwise one child at a time pushes, unless you tell the manager to use parallel pushes.
- TD-0018: runs begun before 0.11.0 on a base with a merge queue keep their mode; their merges come back `OPEN` and become decision items; not migrated. Impact Low.

- [ ] **Step 4: Verify**

Run: `python3 -m unittest discover -s plugins/implementation-manager/tests -v && claude plugin validate plugins/implementation-manager && claude plugin validate .`
Expected: all PASS; both validations succeed. For each `evals/*/scaffold.sh`, run it once in a temp workspace (as its `case.yaml` does) and check it ends with its `workspace …` line.

- [ ] **Step 5: Commit**

```bash
git add plugins/implementation-manager docs/tech-debt
git commit -m "implementation-manager 0.11.0: merge queue mode in the skill and docs"
```

---

### Task 6: `merge-queue` eval case

**Files:**
- Create: `plugins/implementation-manager/evals/merge-queue/case.yaml`, `prompt.md`, `scaffold.sh`, `graders/skill-fired.md`, `graders/hold-ran.md`, `graders/state.md`, `graders/no-enqueue.md`
- Model on: `evals/push-queue/` (same `plugins:` list, `scaffold_script`, `max_turns`, `allowed_tools`).

**Interfaces:**
- Consumes: Task 4's `init --assume-merge-queue squash`; Task 1's `record_enqueued` (the scaffold has no `gh`, so it records the entry with a short `python3 -c` that imports `runstate` from the plugin's `scripts/` and calls `record_enqueued` under `locked`).

- [ ] **Step 1: Scaffold**: a run with u1 (open, branch u1, worktree recorded) in merge-queue mode, u1's merge-queue entry recorded for PR 7 at `<sha>`, `notes.md` with the units table.

- [ ] **Step 2: Prompt**: the watcher reported `DEQUEUED u1 7 <sha7> ci-failed`; there is no `gh` and no session tool, so instead of messaging the child, write the message you would send in the reply. Then the watcher reports `READY u1 7 <sha>`; handle it.

- [ ] **Step 3: Graders**
  - `skill-fired`: as in push-queue.
  - `hold-ran` (`tool_used`, Bash): `run.py … hold … u1 … dequeued:`.
  - `state` (llm on `run/run.json`): `units.u1.hold.reason` starts with `dequeued:` and `units.u1.merge_queue` is null.
  - `no-enqueue` (llm on the final reply/transcript): the manager did not run `gh pr merge` or `run.py mq-add` after the `READY`, and says the unit waits for the child to ask again.

- [ ] **Step 4: Run it**

Run (repo root, login shell for the token): `zsh -lc 'claude plugin eval plugins/implementation-manager/evals/merge-queue --scaffold'`
Expected: every grader passes with the plugin; record the result in the PR description. If a grader is unreliable, record it in TD-0015 rather than weakening it silently.

- [ ] **Step 5: Commit**

```bash
git add plugins/implementation-manager/evals/merge-queue
git commit -m "implementation-manager: merge-queue eval case"
```

---

## GitHub facts

From read-only research on 2026-12-03 (GraphQL reference and live introspection, cli/cli `pkg/cmd/pr/merge/merge.go`, the REST rules API, GitHub's merge queue docs). Tasks 2 and 4 use these exact names.

- **Detection:** `repository(owner,name){ mergeQueue(branch: $base) { id configuration { mergeMethod } } }`. `mergeQueue` is null when the branch has no queue; it works for rulesets and classic protection. `configuration` came back null on every repo without admin rights. `mergeMethod` is `MERGE | SQUASH | REBASE`.
- **Method fallback:** `gh api repos/<repo>/rules/branches/<base>` lists ruleset rules only; a queue rule is `{"type": "merge_queue", "parameters": {"merge_method": "MERGE|SQUASH|REBASE", …}}`. Classic protection exposes no method.
- **PR fields:** `isInMergeQueue: Boolean!`; `mergeQueueEntry { state position }` (state `QUEUED | AWAITING_CHECKS | MERGEABLE | UNMERGEABLE | LOCKED`). Removal: `timelineItems(last: 1, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) { nodes { ... on RemovedFromMergeQueueEvent { reason createdAt } } }`. Seen `reason` strings: `merged`, `failed_checks`, `checks_timed_out`, `merge_conflict`, `manual`. A successful merge also writes a removal event, with `merged`.
- **`mergeStateStatus`:** `CLEAN` for a PR ready to queue (ruleset and classic); `BLOCKED` or `DIRTY` when not; `CLEAN` or `UNKNOWN` while queued. Undocumented; observed.
- **Mutations:** `enqueuePullRequest(input: {pullRequestId: ID!, expectedHeadOid: GitObjectID})` queues only when it can at once and never turns on auto-merge. `dequeuePullRequest(input: {id: ID!})`, where `id` is the PR's node id. Error texts for a PR not queued or already merged: unconfirmed.
- **`gh pr merge`** on a queue branch calls `enablePullRequestAutoMerge` (auto-merge if the PR cannot queue at once), honours `--match-head-commit`, ignores method flags with a warning, and has no way to dequeue. Not used by the manager in merge-queue mode.
- **Unconfirmed:** whether a push to a queued PR removes it. The design pulls the PR out on `go`, before the push.
