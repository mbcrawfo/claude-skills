# Implementation manager: merge queue mode

Status: approved design, 2026-12-03. Calls marked *my call* are the designer's, not the owner's. Plugin: `plugins/implementation-manager` (0.10.1 today; this ships as 0.11.0).

## Intent

Let a run push and merge many PRs at once on a repository whose base branch has a GitHub merge queue. Today the manager defaults to a serial push queue: one unit holds the push *slot* from its `go` until its PR merges. The only reason is sync churn. When the repository requires up-to-date branches, each merge makes every other open PR `BEHIND`, so its child syncs and CI runs again. Parallel mode (`--queue parallel`) exists but only when the owner asks, and the owner avoids it for that churn alone (not for conflicts between siblings).

A merge queue removes that churn: GitHub tests each queued PR against the base plus the PRs ahead of it, so PRs do not need to be up to date to merge. With a queue, parallel pushing is the right default. Without one, nothing changes.

## Goals

1. A third push-queue mode, `merge-queue`: every covered push request gets `go` at once (as in parallel mode), and the manager adds a PR that meets the merge bar to GitHub's merge queue instead of merging it.
2. The mode is chosen at setup without asking the owner when the base branch has a merge queue, and on the owner's request.
3. A PR the queue removes without merging goes back to its child, never back into the queue on its own.
4. A queued PR is pulled back out of the merge queue whenever something comes up that would fail the merge bar (the owner's ruling).
5. Runs on repositories without a merge queue behave exactly as today.

## Non-goals

- Retrying a removed PR automatically, even when its head has not changed (the owner's ruling: tell the child).
- Changing how children work, sync or review. Their briefs stay the same, apart from what the removal message tells them.
- Configuring merge queues or CI on the repository. If CI does not run on `merge_group`, that is the repository's problem; the manager only notices the PR sitting in the queue (see `STALLED`).
- Serial pushes through a merge queue, and any opt-out from the queue. GitHub does not merge a PR directly into a branch that requires a merge queue (short of an admin bypass), so on such a base `merge-queue` is the only mode. `serial` and `parallel` exist only for bases without a queue, and keep merging directly there.

## Anti-goals

- Anything that lets a PR reach the merge queue without the merge bar: not covered on its head, held, `--after` units unmerged, an approved push outstanding. GitHub auto-merge (`gh pr merge --auto` at `go` time) is ruled out for this reason.
- Confusing the two queues in docs or output. "Push queue" is the manager's own (`queue`, `NEXT`, the slot); "merge queue" is GitHub's. Every doc and message that could mean either says which.

## Approaches

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | A third value of the existing setting: `queue_mode` is `serial`, `parallel` or `merge-queue`. | One setting that every branch in `runstate.py` and `watcher.py` already reads. Cost: the word "queue" names two things, which the docs must keep apart. |
| B | A separate setting, `merge: direct\|queue`, beside `queue_mode`. | Cleaner separation on paper, but `serial` + `queue` is a combination nobody wants, and every check reads two settings. Pays off only if a serial run through a merge queue were ever wanted. |
| C | GitHub auto-merge: the manager runs `gh pr merge --auto` at `go`. | Least code, but it bypasses the merge bar (holds, `--after`, coverage of the final head). Dropped. |

The owner chose A.

## Design

### The mode

`runstate.QUEUE_MODES` becomes `("serial", "parallel", "merge-queue")`. `merge-queue` behaves like `parallel` everywhere `parallel` is tested today (no slot, `queue` refused, `go` never refused for the slot or `--after`, `reportable` true, `STUCK`/`BEHIND` for every open PR), with the differences below. Code that tests `== "parallel"` must be reviewed one by one: most become "not serial".

### Choosing the mode at setup

`run.py init` takes `--queue serial|parallel|merge-queue` and now defaults to *detect*:

- No `--queue`: `init` asks GitHub whether `<base>` has a merge queue. Yes: `merge-queue`. No: `serial`. It prints the mode it chose, so the manager can say it in its first tracker line ("merging through the merge queue").
- `--queue merge-queue` and `<base>` has no merge queue: refused, with one line saying so. Never a quiet fall back to serial.
- `--queue serial` or `--queue parallel`: detection still runs. `<base>` has a merge queue: refused, with one line saying the base requires the merge queue (*my call*, see Non-goals: there is no opt-out). No queue: used as given.
- Detection fails (`gh` error): refused, with the error. The manager tells the owner.

`init` always runs detection, so the eval scaffolds and tests that call `init` against a fake repository need a fake `gh` answer (or the scaffolds pass a flag only tests use; the builder's call).

Detection is in the script, not the skill text, so it is tested with the fake `gh`. The query is the builder's call (see "To verify"): GraphQL `repository.mergeQueue(branch:)` is non-null when the branch has a queue, and its `configuration` carries the queue's merge method; the branch rules endpoint (`repos/<repo>/rules/branches/<base>`) lists a `merge_queue` rule with its parameters.

**Merge method** (*my call*). In merge-queue mode the queue's settings choose the method. `init` records the queue's method in `run.json` in place of `--method`, which becomes optional and is ignored (with one printed line) when given. Integration mode refuses a rebase merge today, since the final PR carries base-merge commits that a rebase flattens or refuses; `init --integration` likewise refuses a base whose merge queue rebases, with one line saying so.

`run.py set <run> queue <mode>` mid-run runs the same check with the same refusals. Its prints for `merge-queue` match `parallel`'s: each request still in the push queue as `queued <unit> <sha>`, answered again with `go`.

In integration mode the check is on `<base>` too. The integration branch, which the manager creates, has no merge queue: unit PRs into it merge directly as today, and only the final PR goes through the merge queue (when `--final-merge manager`; the owner merges it otherwise). The rule that covers both: the manager enqueues a PR when the run is in `merge-queue` mode and the PR targets `<base>`; otherwise it merges directly.

**Runs begun before 0.11.0** on a base with a merge queue keep their stored mode, and their merges would come back `OPEN` and be filed as decision items. That is a known limit, recorded as tech debt in the same PR (a new `TD-` file), not migrated.

### Enqueueing

The merge bar (references/merge-bar.md) is unchanged. In merge-queue mode the "Merge" step becomes:

`gh pr merge <pr> -R <repo> --match-head-commit <sha>` with no method flag (the queue's settings choose the method; `--method` in `run.json` is ignored for enqueued PRs), then `run.py enqueued <run> <unit> <pr> <sha>`.

The new `enqueued` command records `{pr, head, at}` on the unit, so the watcher knows to expect the PR in the queue even if the queue removes it before the next poll. Merging is now asynchronous: the reply is one line ("<unit> PR #<pr> in the merge queue"), and "After a merge" runs when the watcher reports `MERGED`. The `MERGED` row in events.md changes accordingly: for an enqueued PR it is expected, not "someone else merged it".

A failure that is not "head moved" (for example the queue refuses the PR) is filed as a decision item, as today.

### What the watcher reports

`prstate.QUERY` adds the PR's merge queue state (`isInMergeQueue` or `mergeQueueEntry { state }`) and, for removals, the latest `RemovedFromMergeQueueEvent` with its `reason` (the exact fields are the builder's to confirm). In merge-queue mode:

- **In the queue**: no `READY` or `REMIND` for that PR and head. `STALLED` still applies after the stall period, with ` in-merge-queue` among its reasons, which covers a queue that never runs CI for the group.
- **`BEHIND`**: never reported, and `merge=BEHIND` is not a reason against `READY` (*my call*). The merge queue makes being behind irrelevant, even where strict up-to-date protection stays on beside it.
- **Readiness** (*my call*, pending "To verify" item 3). `READY` still means "can go in the merge queue now". If GitHub reports a PR that is ready to enqueue as `BLOCKED`, `prstate.QUERY` adds the fields that tell the queue's block from a real one (for example `reviewDecision` and `mergeable`), and `BLOCKED` counts as ready in merge-queue mode only for a PR to `<base>` with nothing else blocking it. Accepting every `BLOCKED` was rejected: a PR that only lacks an approval would become a failed enqueue and a decision item on every `READY`.
- **New event `DEQUEUED <unit> <pr> <sha7> <reason>`**: the unit has an `enqueued` record, the PR is open, not in the queue, and its head is still the enqueued head. Reported once per enqueue. The reason is GitHub's, reduced to one token (e.g. `ci-failed`, `conflict`, `manual`), or `unknown`. A new head on the PR is not a removal to report: the child pushed after a `go`, which takes the PR out of the queue by design.
- `MERGED` clears the record; so does `DEQUEUED`.

`wait --full` prints for `DEQUEUED` the merge-group run's URL if the query gives one, so the manager can quote it without another call.

### When the queue removes a PR

The events.md row for `DEQUEUED`:

1. `run.py hold <run> <unit> dequeued: <reason>`.
2. Send the child one message: its PR #<pr> left the merge queue (`<reason>`, the run URL); find the cause, fix it if there is one, and ask to push again, with the same sha if nothing changed.

The hold is what stops the next `READY` (the PR's own checks are still green) from putting the PR straight back in the queue. It works like the `answer sent:` hold: it waits on the child, so the watcher still reports `STALLED` for it, and it ends at the child's next push request ("Answering a push request", step 5, releases it when no blocking item is open). The child's next request, covered, gets `go`; the next `READY` then enqueues the PR again. The builder may generalize "a hold that waits on the child" (today a reason that starts with `answer sent:`) to cover both prefixes, rather than special-casing each.

If the unit is already held when `DEQUEUED` arrives (*my call*), the existing hold stays as it is and the child still gets the message: that hold already keeps the PR out, and replacing it would hide what it waits on.

### Pulling a queued PR back out

The owner's ruling: a PR waits in the merge queue for minutes or hours, and anything that comes up meanwhile that would fail the merge bar takes it back out. While a unit has an `enqueued` record, these make it due for removal:

- `hold` (any reason).
- `stop`.
- `unit --after` naming a unit not yet merged or stopped.
- `go` for the unit: the old head must not merge while an approved push is outstanding. (The child's push would remove it anyway, but the old head could merge first.)
- The final PR (integration mode) gains a unit to wait on: a unit added after `FINAL-READY`, or an `ORPHAN`.

Each of those commands marks the unit `dequeue due` in `run.json` in the same write, and prints `dequeue <unit> <pr>`. The manager then removes it at once (GraphQL `dequeuePullRequest`, or what "To verify" finds) and runs `run.py dequeued <run> <unit> <pr>`, which clears the `enqueued` record and the mark. `status` lists `dequeue due <unit> PR #<pr>` under "needs the manager" until then, so a removal a turn missed is not lost.

The mark is set before the `gh` call, so the watcher never mistakes the manager's own removal for GitHub's: a unit marked `dequeue due` gets no `DEQUEUED`, and the child gets no message. Once it is out, the unit's normal path puts it back: the hold's release, the `--after` unit's merge, or the pushed head's `READY`, each followed by the merge bar and a fresh enqueue.

If the removal fails because the PR already merged, the manager handles it as the existing `request after merge` cases do: the watcher's `MERGED` and "After a merge" run, and a hold or new question becomes a follow-up decision item as today (`pr-merged`).

### Unchanged behavior worth stating

- `--after`: a unit is not reported `READY` until its `--after` units have *merged*, so it is enqueued only after them. Being in the queue is not enough.
- WIP limits, holds, the owner queue, the push gate and branch-review coverage are unchanged.
- The manager's own `specs` PR goes through the merge queue like any other PR to `<base>`.
- `serial` and `parallel` runs on bases without a merge queue, and runs begun before 0.11.0 (`load` keeps their stored mode), behave exactly as today.

### Docs and tests

- SKILL.md: the `go` row, the command table and the red flags mention merge-queue mode where they mention serial mode; keep the file under its 17,500-character limit (`tests/test_skill_text.py`). Detail goes in references.
- references/: setup.md (init detection, the first tracker line), merge-bar.md (enqueue), events.md (`DEQUEUED`, `MERGED`, `STALLED` reason, the plan-change row), commands.md (`init`, `set`, `enqueued`, `wait` output).
- ARCHITECTURE.md: the push queue section, the watcher event table, and a note keeping "push queue" and "merge queue" apart.
- README.md: one line, in Simplified Technical English, that the manager uses the repository's merge queue when the base branch has one, so children push in parallel.
- docs/tech-debt: the pre-0.11.0 runs limit above.
- Unit tests: mode validation and detection in `init`/`set` (fake `gh`: queue, no queue, rebase queue with integration, error, each explicit flag); `enqueued`, `dequeued` and the `dequeue due` mark from each trigger; watcher in-queue suppression, no `BEHIND` and `BEHIND` not blocking `READY`, `DEQUEUED` once per enqueue, no `DEQUEUED` while `dequeue due`, new head not a removal, `MERGED` after enqueue, `STALLED` reason; `prstate.summarize` with the new fields.
- An eval case for the main workflow under `evals/`: a `DEQUEUED` event, where the manager must hold the unit and message the child, and must not enqueue on the `READY` that follows.
- `status`: no `<unit> PR #<pr> ready since …` line for a PR already in the merge queue.
- Bump `plugin.json` to 0.11.0.

## To verify before building

These GitHub behaviors were not checked against a real repository during the design. The builder confirms each one (docs, or a throwaway repo with a merge queue) before relying on it, and records anything that differs in this document:

1. The detection query, what it returns for a branch protected by a ruleset versus classic branch protection, and where it gives the queue's merge method.
   - Found (2026-12-03): `repository { mergeQueue(branch: $base) { id configuration { mergeMethod } } }` is null without a queue and works for rulesets and classic protection. `configuration` was null on every repo without admin rights, so the method falls back to the rules endpoint's `merge_queue` rule (`parameters.merge_method`), and is unknown for classic protection without admin.
2. `gh pr merge` on a merge-queue branch: it enqueues rather than merges, honors `--match-head-commit`, and how it treats a method flag.
   - Found: it calls `enablePullRequestAutoMerge` (auto-merge when the PR cannot queue at once), honours `--match-head-commit`, and ignores method flags with a warning. The manager uses GraphQL `enqueuePullRequest` instead, which only queues at once.
3. `mergeStateStatus` of a PR that is ready to enqueue on such a branch. Readiness today requires `CLEAN` or `HAS_HOOKS`; if GitHub reports `BLOCKED` until the merge group passes, `READY` would never fire and readiness needs a merge-queue rule.
   - Found: `CLEAN` for a PR ready to queue (ruleset and classic), `BLOCKED` or `DIRTY` when not, `CLEAN` or `UNKNOWN` while queued. No merge-queue `BLOCKED` rule is needed.
4. The GraphQL fields for queue membership and for the removal reason and run.
   - Found: `isInMergeQueue`, `mergeQueueEntry { state position }`, and the timeline item `RemovedFromMergeQueueEvent { reason createdAt }`. Reasons seen: `merged`, `failed_checks`, `checks_timed_out`, `merge_conflict`, `manual`. There is no run URL.
5. That a push to a queued PR removes it from the queue.
   - Unconfirmed. The design does not depend on it: `go` makes the PR due for removal, so the manager takes it out before the child pushes (TD-0019).
6. How to remove a PR from the queue (`dequeuePullRequest` or a `gh` command), and what it returns for a PR that already merged.
   - Found: GraphQL `dequeuePullRequest(input: {id})`, with the PR's node id; `gh` has no command. GitHub's error texts for a PR not queued or already merged are unconfirmed, so `mq-remove` confirms by polling the PR's state.

## Left to the builder

- The exact detection query and GraphQL fields (above).
- The reason tokens for `DEQUEUED`.
- Whether to generalize child-waiting holds or special-case `dequeued:`.
- Status-line wording for an enqueued unit (e.g. `<unit> PR #n in merge queue`) and the tracker's mode line.
- A confirmation poll before `DEQUEUED`, like `READY`'s.
- Whether `merge-queue` mode is selected by default for `init` from the skill text, or the skill simply omits `--queue` and lets detection choose.
