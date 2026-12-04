# implementation-manager architecture

How the manager, its child sessions and the run script work together. This page is for contributors; users start at the [README](README.md).

The manager drives `scripts/run.py`:

```
python3 scripts/run.py <command> <run folder> [args]
```

It exits 0 on success, 1 when a command is refused (one line on stderr, nothing changed) and 2 on a usage error. Its commands, options and refusals are listed in the module docstring at the top of that file, and in `python3 scripts/run.py <command> --help`.

## The push protocol

Pushes go through the manager. A child reviews its change with `/branch-review:review` until it converges, then asks to push by appending `<unit> push <sha> <branch>` to the run's `requests.log` and ending its turn with `[push-request] <sha>`. The run watcher reports the request; the manager reads the coverage verdict for that commit in the child's worktree (the `verdict` line `run.py wait --full` prints for the request's own sha, or `branch-review:check` when that line is unavailable) and answers through the run script, which appends `<unit> go <sha>`, or `<unit> redo <sha> <reasons>` with the check's reasons joined by `, `, to `pushes.log`. The child's poll reads only lines added after it asked, so it can ask again with the same sha. An Auto-fix wake-up in a child (CI failure, review comment, merge conflict) is never permission to push.

Before its last validation ahead of a request, and before it applies an owner's answer, a child syncs with the base if the base moved, so the sync on `go` is usually a no-op. On `go`, the child syncs with the base right before it pushes. A clean merge is pushed after validation, with no new request; the review check counts a clean base merge as covered. A conflicting merge, or a failed validation, sends the child back to ask again; for a conflicting merge the check reports `base-conflict`, and the child's review checks the resolutions in a small merge-check round.

The child copies the review's generated Review notes block (`review-notes.md`) into its PR description itself. Findings outside the change are not deferrals: where the repository forbids deferring review findings, the review escalates them, and the check reports `escalated` until the owner answers. The child prompt's review command has no `--no-second-opinion`, so a second opinion the review calls for always runs; until it does, the check reports `second-opinion-pending`.

A child asks the owner, through the manager, as soon as it meets a choice the spec does not settle that changes what a test guarantees, behavior users can see or the unit's scope; a plan workflow's own rulings cover implementation choices only. `/branch-review:review` is the child's review, so it skips a plan workflow's per-task code-quality reviews and runs the full validation once the change is complete, unless the repository requires it per commit.

### Detached children

The app sends the manager a note each time a child's turn ends, and a child ends a turn at every subagent dispatch, so notes run to dozens per child and carry nothing the manager acts on. The app can also hold them for hours. So the manager detaches each child once it has recorded the child's branch and worktree, which stops its notes, and nothing in the protocol waits on one: requests are lines in a file, questions and `[blocked]` turns are messages, and the manager learns everything else from the run watcher. Detached children are not nested under the manager in the sidebar, and are not archived with it; the manager offers to archive them by id at the end.

### Child briefs

Child sessions run their commands in the foreground (Bash `timeout` 600000), and paste a fixed block into every implementer and fixer brief that says the same, forbids recording tech debt or follow-ups without the owner, and keeps hand-backs short. A subagent waiting on a background command costs the child a turn for nothing. Escalated findings reach the owner with their fix options quoted word for word, and an owner answer applied only in part goes back to the manager before the child asks to push.

## Push queue

*Push queue* is this plugin's own: the manager's order of push requests (`queue`, `NEXT`, the slot). GitHub's *merge queue* is a different thing: a branch feature that merges PRs after checks on a merge group. Docs and output here say "push queue" and "merge queue" and never the bare word where either could be meant.

The push queue has three modes: `serial`, `parallel` and `merge-queue`. `init` picks `merge-queue` when `<base>` has a merge queue (else `serial`), and refuses `serial` and `parallel` on such a base. Serial mode: only one unit's PR is in flight at a time, so every other open PR doesn't sync and run CI again after each merge. That unit holds the *slot*, from the `go` that opens or updates its PR until the PR merges or closes, or the unit gives the slot up.

- A covered request from the slot holder gets `go` at once. A covered request from any other unit gets `go` if the slot is free and no other unit is first in the queue, and is queued otherwise. A request that is not covered gets `redo` at once, wherever the unit stands, so it can fix things while it waits.
- The queue serves units that already have an open PR and gave up the slot first, then everyone else, each in the order they asked.
- A held unit (see below) or one with an `--after` unit that has neither merged nor stopped never takes the slot: `go` and `queue` refuse a held unit, `go` refuses an `--after`-blocked one in serial mode, and the queue skips an `--after`-blocked unit at its head, so the next one is served. Giving the slot holder such an `--after` unit frees the slot, and `queue` on a slot holder that is `--after`-blocked gives up the slot and queues it. Nothing else makes a freed holder's child ask again, so once its `--after` units merge, `status` lists `<unit> can merge now its --after units merged: ask it to sync and push` until it asks.
- The holder gives up the slot (`yield`) when it reports `[blocked]` on something that does not block the merge, and when the watcher reports it `STUCK`. A `redo` to the holder frees the slot too. A question or escalated finding that blocks the merge gets `hold` instead, which also frees the slot. After either, the unit's PR stays open, and it goes to the front of the queue when it asks again; after an owner answer, it always asks again. A `go` the holder has not pushed yet stays outstanding through a `yield` or `hold`, so its old head is not reported ready while the approved push may still land; a `redo` or the unit's next request ends it.
- When the slot frees, the watcher reports `NEXT` for the first queued request. The manager checks it again and answers `go`; the child's sync on `go` keeps the waiting request from going stale.
- A request after the unit's last PR merged gets `redo <sha> pr-merged`, and the manager asks the owner whether it becomes a follow-up.
- Parallel mode (`set queue parallel`, only when the owner asks) answers every covered request with `go` at once. Requests still in the push queue when it is turned on are answered again, one `go` each.
- Merge-queue mode answers every covered request with `go` at once, like parallel mode, and the manager adds each ready PR to GitHub's merge queue, which brings it up to date and runs its checks on the merge group. `run.py mq-add` does that with the GraphQL `enqueuePullRequest` mutation (with `expectedHeadOid`) and records the PR in the unit's `merge_queue` entry. It does not use `gh pr merge`: on a merge-queue branch that calls `enablePullRequestAutoMerge`, which turns on auto-merge when the PR cannot join the queue at once. `gh` has no dequeue command either, so `run.py mq-remove` uses `dequeuePullRequest`; where GitHub's error is unclear it polls the PR (merged, still queued, or out). Only a PR into `<base>` joins the merge queue (`mq-add` also reads the PR's `baseRefName` in the query that finds its node id, so a PR the watcher has not polled, or one in a default run, whose watcher records no base, is refused before the enqueue mutation too); in integration mode that is the final PR, and unit PRs into the integration branch merge directly.
- A PR in the merge queue must leave it when it is no longer fit to merge. `runstate.dequeue_due` derives this from the run state, so no trigger can forget a mark: the unit is held or stopped, it merges after an unmerged unit, a push was approved (`go`), its head moved since the enqueue (the child pushed after a `go`, and the watcher already dropped the `go` mark, so the entry is stale and still names the old head), or (the final PR) the integration branch blocks it. Every locked command compares before and after and prints `mq-remove <unit> <pr>` for each unit that became due; `status` lists `mq-remove due` under "needs the manager" until `mq-remove` runs (when GitHub had already removed the PR, `mq-remove` appends GitHub's reason only if a hold made the unit due: for a `go`, a moved head, a `stop`, an `--after` or the integration block, the child must not be told to find a cause), so a missed line is not lost. The state is written before the manager's `gh` call, so the watcher does not report the manager's own removal as `DEQUEUED`. Whether a push removes a queued PR on its own is unconfirmed (TD-0019), so the `go` makes the PR due first. `mq-remove` on a PR that GitHub dropped already (a hold, then a `ci-failed` drop) prints GitHub's latest removal reason after the enqueue, so the manager can still tell the child.

### Holds and ordering

A question the owner must answer before the PR can merge puts the unit on *hold* (`hold <unit> <reason>`). A held unit gets no `READY` or `REMIND` and, with the two exceptions below, no `STALLED`; it frees the slot if it holds it, loses its queue entry, and has every waiting request answered `redo <sha> held`. Its later requests are refused the same way (`go` and `queue` refuse it, naming the reason), so the child waits for the answer. Children mark each question they send "blocks merge: yes" or "blocks merge: no"; an escalated finding always blocks.

Once the owner has answered and `forward due` lists the unit (see "Owner queue"), the manager forwards the answers and holds the unit again as `answer sent: <topic>`, which ends at the child's next push request: the manager releases it (`release`) once no blocking question is left open and answers the request normally. That hold waits on the child, not the owner, so it is one of two holds the watcher still reports `STALLED` (the other is `dequeued: <reason>`, the hold for a PR GitHub's merge queue removed, `runstate.CHILD_HOLD_PREFIXES`): a child that never asks again is noticed, and the manager reminds it. A unit the owner designs in the child's own session is held as `own session: <topic>` while such a question is open. `release` restarts the stall clock and reports a ready PR `READY` again. `merged`, `closed` and `stop` clear a hold.

`--after U` on a unit says the unit must merge after `U`, without needing `U` merged to start (`--prereq` does that). `--after none` clears it. A unit cannot both need and merge after the same unit, and a cycle is refused. An `--after` unit that is stopped counts as satisfied. A unit that an open unit merges after, and every unit that one needs or merges after in turn (none through a stopped unit), may open past the WIP limit (in the same `open-ready` call), so the limit cannot deadlock the ordering.

`stop` ends a unit for good: its gate never opens again, it gives up the slot, its queued and unanswered requests are dropped, and its later requests get `redo <sha> unit-stopped`. A child that has already started never reads `gates.log` again, so the manager also tells it by message.

A WIP limit (`init --wip N` or `set wip N|none`) caps the units whose gate is open and that have not merged. Every unit is gated, so a lower limit holds back units that have not started; it never stops one that has. The manager's own `specs` unit is not counted.

## Owner queue

Everything a child (or the manager) needs from the owner is an *item*: a `question`, `finding`, `command` or `decision`, filed with `run.py item add`. The owner sees one item at a time, so questions that arrive in bursts from several children do not interleave. An item has an id (`<unit>-<n>`, or `run-<n>` for a run-wide item; counters never reuse an id), the child's `ref` (`Q1`, `Q2`, ... within the child's session), whether it blocks the unit's merge, a one-line summary and the refs it depends on. A run-wide item is always a `decision`, takes no `ref` and is never forwarded to a child.

Records live in `run.json` under `items`: the `list`, the `current` id, the `sticky` unit, the `resume` item and the id counters. Each item's body is `items/<id>.md` in the run folder, and the owner's answer is `items/<id>.answer.md`. `run.json` is written only by the script, so only the script changes items: `run.py item`, plus `stop` and `unit --worktree`, which drop a unit's open items (all of them, or those of its earlier sessions). `load` fills in `items` and each unit's `generation` for a run that began before they existed.

Statuses: `queued`, `current` (the one shown to the owner), `parked`, `answered` (the owner replied, the child has not been told), `forwarded` and `dropped`. A `decision` goes straight from the owner's answer to `forwarded`, since no child waits for it.

**Ordering.** The owner stays on one unit. `queue_order` puts the items of the sticky unit (the unit of the current item) first, then the resume item, then the oldest queued item, whose unit becomes the sticky one. Whether an item blocks never changes the order. `item current` shows the head, and every command that changes the queue makes the head current when nothing is.

**Parking.** `item park` sets an item aside with a one-line note, together with every queued or current item that depends on it and any `--with` item. Those are parked with it (`parked_with` names the parent, and the note reads `with <parent>`), and an item filed later that depends on a parked item is parked on arrival. `item unpark` makes the item current at once and returns what was parked with it to the queue. The item it displaces becomes the resume item, shown once the unparked unit has nothing queued. There is one resume slot: unparking a second item while a resume item is set makes the newly displaced item the resume item, and the earlier one falls back to plain arrival order. `unpark --queue` only puts the item back in the queue at its old place.

**Session generations.** A child's refs are only unique within one child session. A unit's `generation` goes up when a new session takes the unit over (its worktree changes), so a later session can reuse `Q1` and `--depends` only resolves refs of the unit's current generation. Worktree paths are compared normalized, so a trailing slash is not a new session. When `unit --worktree` starts a new generation, it drops the unit's queued, current, parked and answered items from earlier generations (reason `new session`) and prints `dropped <id>` for each, so no old answer is forwarded to the new child under a reused ref.

**Forwarding.** When a unit has `answered` items and none of its items is current or queued, `item done`, `item park` and `status` print `forward due <unit> <ids>`. The manager sends all the unit's answers to its child in one message, so answering a burst costs one message per unit, then runs `item forwarded <unit>`, which is refused until `forward due` lists the unit. Until it does, `status` lists the line under "needs the manager". Parked items do not hold the forward back.

**Stopping.** `stop` drops the unit's queued, current, parked and answered items and prints `dropped <id>` for each; the next queued item becomes current. `item drop` drops a single item and prints nothing; `item current` shows the item that takes its place.

Holds are separate. A blocking item still puts its unit on `hold`, and the hold ends with `release`, as described above; items only record what is open, and `run.py item list` replaces keeping the open questions in `notes.md`.

`status` adds `- items: current <id> [(<ref>)] <summary> · <N> more: <unit> ×<n>, ...` (counts in queue order, `run` for run-wide items; `· nothing more` when none is queued; `- items: none` when nothing is current) after the `- gated:` line, and `- parked: <id> [(<ref>)] <summary>, <note>, since HH:MM; ...` when something is parked.

## Merge bar

The manager merges a PR when all of these hold:

- The watcher reported `READY` (or `REMIND`) for its head, or `run.py check` printed `READY`.
- the review covers that head commit: the `verdict` line `wait --full` printed with the READY or REMIND event, when it is for that same head sha, or else `branch-review:check` run in the unit's worktree.
- The unit has no unanswered or queued request, and in serial mode the slot is free or the unit's own.
- The unit is not held, and every `--after` unit has merged or stopped (`status` shows neither `hold <unit>` nor `<unit> ... merges after`).
- The unit is not stopped. The watcher never reports `READY` or `REMIND` for a stopped unit.
- No approved push is outstanding for the unit (`status` does not list `push approved for <unit>`), so a stale head is never merged while the child pushes a newer one.
- In integration-branch mode: no integration sync is in flight (unit PRs), no late unit or ORPHAN PR is still out (the final PR), the PR targets the integration branch (unit PRs) or the base (the final PR), and the final PR is not one the owner merges.

The child need not be idle: it cannot push without a `go`, an outstanding `go` holds the merge, and the merge uses `gh pr merge --match-head-commit <sha>`. In merge-queue mode, for a PR into `<base>`, the merge step is `run.py mq-add` (the head is checked by `expectedHeadOid`), and the PR merges later, when the watcher reports `MERGED`.

## Integration-branch mode

- **Setup.** The base must be the repository's default branch, and the workflows' `pull_request` triggers must not exclude the integration branch; otherwise the manager stops and tells the owner. `init` refuses `--method rebase` with `--integration`: the final PR carries the integration child's base-merge commits, which a rebase merge flattens or refuses. The manager creates `integration/<slug>` on GitHub from the base's head and fetches it, and every child session starts from it. An open planning PR is retargeted to it. If the owner asks for the manager's planning commits (the spec or plan) to start the branch instead of a planning PR, it creates the branch by pushing them (`git push origin <commit>:refs/heads/integration/<slug>`); with feature review off it reviews them first, since nothing else would.
- **The integration child.** One extra child session owns the integration branch. Whenever the base moves, it records the unit PRs merged since its last sync with `branch-review:record`, merges the base, and asks to push like any child. A clean merge is covered by that record; a conflicted one gets a small merge-check review of the resolutions only. Before resolving a conflict it appends `<unit> syncing <sha> <branch>` to `requests.log`, which holds unit merges until its push request, so a unit cannot merge under the work; `wait` reports `STUCK <unit> - syncing` if no request follows within an hour, and a `redo` ends the hold. The manager answers a request that does not descend from the remote integration branch with `redo <sha> behind-integration`, and the child redoes its merge. Its pushes go straight to the integration branch, with no PR; the watcher reports `SYNCED` when one lands, and `run.py synced` then clears its `go`, frees the slot if it holds it, and forgets the `READY` reported for other units' PRs meanwhile, so they are reported `READY` again (`yield`, `merged` and `closed` on the integration unit also clear its `go`); and while one is unanswered or approved but not yet pushed, no unit PR merges (`status` lists `integration sync in flight`). Its requests are served before every other queued request. If a unit merged under its approved merge, it resets to the remote branch and redoes the merge rather than force-pushing. A `yield` of its slot spends its `go`, so unit merges stop waiting on a push that may never come.
- **`branch-review:record`.** A hidden branch-review skill that saves a round marking a commit already on `origin/<branch>` as recorded, without review. It is trusted because each unit PR passed the merge bar on its own branch, and it refuses anything not already pushed. Recorded rounds are listed as recorded in the review summary, never as reviews.
- **The final PR.** Once every other unit is done or stopped (at least one done), `open-ready` opens the final gate (`<unit> final review` or `<unit> final no-review` in `gates.log`). The integration child syncs once more, runs the whole-feature review if the owner asked for it, and opens the final PR into the base. With `owner`, the watcher and `check` report it `FINAL-READY`, never `READY`, and the manager tells the owner instead of merging. After it merges, the manager deletes the integration branch.
- **Late work.** Units, cards and ORPHAN PRs added during the run, and owner-approved fixes, all target the integration branch, before or after the final gate. The final PR waits until they land (`status` lists `final PR #<pr> waits on <units>`), an ORPHAN until the manager records it merged or closed; the integration child brings each late merge under review (feature review on) or records it (off).
- **Wrong base.** A unit PR that does not target the integration branch, or a final PR that does not target the base, is never reported ready; `status` lists it (`<unit> PR #<pr> targets <ref>, not <expected>`) and the manager tells its child to retarget it.
- **If every unit stops,** `status` says so and the manager asks the owner what to do with the integration branch.

In integration mode `status` adds `integration: <branch> into <base> · final merge: … · feature review: …`, and when they apply `integration sync in flight` (with `(resolving a conflicted merge of <base> since HH:MM)` after a `syncing` line; a line no `wait` has read yet counts too, here and in `check`), `final PR #<pr> waits on <units>` and `final PR #<pr> ready: the owner merges it`. Its "needs the manager" list adds `<unit> PR #<pr> targets <ref>, not <expected>: tell its child to retarget it`, `final gate for <unit> may open: run open-ready`, `integration push landed: run synced <unit> <sha>` (the watcher saw the push land but `synced` never ran) and `every unit stopped: ask the owner what to do with <branch>` (not once the integration unit is stopped or done).

## Run folder

Each run keeps its coordination files in the plugin's data folder, `${CLAUDE_PLUGIN_DATA}/<owner>-<repo>/<run>/` (for a marketplace install, `~/.claude/plugins/data/implementation-manager-mbcrawfo-skills/<owner>-<repo>/<run>/`):

```
run.json      # the run's state: units, gates, PRs, the slot and the queue, the watcher's marks; written only by the script
requests.log  # <unit> push <sha> <branch>: appended by children; <unit> syncing <sha> <branch> by the integration child
pushes.log    # <unit> go <sha> | <unit> redo <sha> <reasons>: written only by the script
gates.log     # <unit> open | <unit> stop <reason> | <unit> final review|no-review: written only by the script
items/        # <id>.md: an owner item's body; <id>.answer.md: the owner's answer; written only by the script
notes.md      # the units table, decisions, and what each merged unit left for later ones; written by the manager
```

Children poll `gates.log` and `pushes.log` and append to `requests.log` with `printf`, since the app stops delivering a session's messages after 10 sends without the user typing in it.

### Pruning old runs

Claude Code removes plugin data only on uninstall, so the manager prunes when it starts a run: step 3 runs `run.py prune <run> --days '${user_config.retention_days}'` before `init`. `prune` (in `scripts/prune.py`) looks at the folders beside `<run>`, in `<owner>-<repo>/`, and removes each one that holds `run.json` and in which nothing has changed for more than the retention period. Age comes from the newest `lstat` mtime of the folder and everything under it, not from `run.json`, because children append to `requests.log` while `run.json` sits still. It never follows symlinks, for age or removal: a symlinked folder, and any folder without `run.json`, is listed under `skipped` and left alone. `<run>` itself is never touched, so a manager restarted on an old slug keeps its run; it is matched by file identity (`os.path.samestat`), not by name, because on a case-insensitive filesystem a slug that differs only in case is the same folder. A relative `<run>`, or one whose folder or that folder's parent is the filesystem root or the home directory, is refused with exit 1 and one stderr line before anything is read, so a wrong path never prunes an unrelated directory. It takes no lock, since `<run>` may not exist yet. It prints `{removed, skipped, errors}` as JSON and exits 1 when a folder could not be checked or removed (every check of a folder, `run.json` included, is inside the same `try`, so an unreadable run is an error, not skipped); the rest are still processed. If the repo folder itself cannot be read, it exits 1 with one stderr line and no JSON. Liveness is judged by age alone (no hook reports an archived or deleted manager session); see [TD-0011](../../docs/tech-debt/TD-0011-plugin-data-per-repo-retention.md).

The period is the `retention_days` option (`userConfig` in `plugin.json`, default 30). Claude Code (checked on 2.1.300) fills in `${user_config.retention_days}` only once the user has saved a value; until then the skill text keeps the literal, because the manifest's `default` is not substituted. So `--days` treats an empty value or one starting with `${` as 30, and the skill quotes it in single quotes: inside double quotes the unexpanded literal is a shell "bad substitution" error. The option's `max` (999999999) matches branch-review's, whose prune cannot hold more days. A value that is not a whole number of at least 1 is a usage error (exit 2).

## Watcher events

`run.py wait` blocks until one event, prints it as one line and exits 0, also on error:

| Line | Meaning |
|---|---|
| `REQUEST <unit> <sha> <branch>` | A new request in `requests.log`. Every request is reported at once, whatever the queue, except one the manager already answered (`go`, `redo` or `queue` for that sha) before a wait read it. Malformed lines are skipped and listed by `status`. |
| `PENDING <unit> <sha> <branch>` | The request is still unanswered 15 minutes after its `REQUEST`; reported once per request. |
| `NEXT <unit> <sha>` | The slot is free and this queued request is first in line. |
| `READY <unit> <pr> <sha>` | Open, not draft, mergeable, at least one check and every check passed, no unresolved review thread; confirmed by a second poll 30 s later. Not reported while the unit has an unanswered or queued request, while its PR is in GitHub's merge queue, while it is pushing after a `go`, while it is held or an `--after` unit has neither merged nor stopped, or, in serial mode, while another unit holds the slot. |
| `REMIND <unit> <pr> <sha>` | Still ready and unmerged 30 minutes after `READY`. Not reported while the unit is held or an `--after` unit has neither merged nor stopped. |
| `MERGED <unit> <pr>`, `CLOSED <unit> <pr>` | Only for a PR the watcher saw open and the manager has not recorded. |
| `ORPHAN <unit> <pr>` | A PR opened on a done unit's branch after its last merge; the manager asks the owner whether to merge or close it. |
| `BEHIND <unit> <pr> <sha>` | The slot holder's PR (every open PR in parallel mode) is behind the base and the repository requires up-to-date branches. Never reported for a PR into the base in merge-queue mode: GitHub's merge queue brings it up to date. |
| `DEQUEUED <unit> <pr> <sha7> <reason>` | Merge-queue mode: the PR is open and no longer in GitHub's merge queue, its head is the one that was added, and the manager did not take it out (no `mq-remove` due). Confirmed by a second poll like `READY`. The reason is GitHub's, reduced to `ci-failed`, `ci-timeout`, `conflict`, `manual` or `unknown`. GitHub gives no run URL: the child finds the failing `merge_group` run. |
| `STUCK <unit> <pr> <reasons>` | The slot holder's PR has had failing checks, unresolved threads or a conflict for 20 minutes, with no new request and no `go` waiting to be pushed. |
| `STUCK <unit> - no-push` | The holder got `go` but no new head appeared within 30 minutes (the PR number, when it has one, takes the place of `-`). |
| `STUCK <unit> - syncing` | Integration mode: the integration child announced a conflicted base merge an hour ago and has not asked to push; unit merges wait on it. Reported once per announcement. |
| `STALLED <unit> <pr> head=<sha7><reasons>` | An open PR with nothing changed for the stall period (default 3 hours). Not reported while the unit is held, unless the hold's reason starts with `answer sent:` or `dequeued:` (holds that wait on the child). |
| `ERROR <message>` | `gh` failed 10 PR polls in a row, or the run folder could not be read. |
| `SYNCED <unit> <sha>` | Integration mode: the integration branch's head equals the integration unit's outstanding `go`. The manager runs `run.py synced`. |
| `FINAL-READY <unit> <pr> <sha>` | Integration mode, `final merge: owner`: the final PR is ready, in place of `READY`, and gets no `REMIND`. The owner merges it, never the manager. |

Timings: `requests.log` is checked every 5 s and PRs are polled every 60 s. Each event is reported once, across restarts of `wait`.

## Skill layout and compaction

After a compaction Claude Code re-injects only the first 5,000 tokens of an invoked skill. So `skills/implementation-manager/SKILL.md` is a short core that carries what the manager needs to resume, and the rest is in `skills/implementation-manager/references/*.md`, which the manager reads when a step needs one. The core must stay under 17,500 characters, the proxy for that limit; `tests/test_skill_text.py` fails above it, and checks the core's compact line and resume rule. `${...}` placeholders (such as `${user_config.retention_days}`) live only in the core: Claude Code substitutes them when the skill loads, and they would reach the manager as literal text from a reference file. The same test fails when a reference holds one.

When the manager's context passes 300k tokens and the run is quiet, `run.py status` prints `- context: <N>k, compact due`. The size is the input side of the last assistant message's `usage` in the manager's transcript (`scripts/context.py`). The manager gives the owner the `/compact` line, then runs `run.py compact-asked`, which records the size; the line is due again after a further 150k tokens. The run is quiet when nothing waits on the manager and every unit that is not done and not stopped has a recorded worktree. When the context size is at least 150k below the recorded size (the owner compacted), `status` and `wait --full` clear it, so the next ask needs only 300k again.

## Child briefs from templates

`run.py brief <run> <unit>` writes a child's prompt to `<run>/briefs/<unit>.md` and prints that path. The prompt is rendered by `scripts/brief.py` from `templates/unit-brief.md` (or `integration-brief.md` for the integration unit) and the run state; `--card` renders it before the card is a unit. The manager starts the child with a one-line prompt that points at the file, and never rewrites it. A `{{name}}` in a template is a fragment slot (`gate`, `start`, `subagent_block`, `parts_8_to_10`, `sandbox` and `designed` are files in `templates/fragments/`; `sync_base` is the `SYNC_BASE` constant in `scripts/brief.py`; each is left out when it does not apply) or a run value (`title`, `spec`, `base`, `run_base`, `repo`, `name`, `run`, `integration`, `manager`, `facts`, `extra`). Values go in last, in one pass, so text from the run is never read for placeholders; a template with a malformed `{{…}}` is refused before they go in. With no facts file and no extra text, part 6 reads "None for this unit." so its header never stands alone. The brief is written to a temporary file and renamed into place. Placeholders for the child (`<sha>`, `<branch>`) stay as they are.

`tests/golden/brief-unit.md`, `brief-integration-unit.md` and `brief-integration-child.md` are the expected output for a fixed run; `tests/test_brief.py` compares against them. After you change a template, regenerate them with `IM_REGEN_GOLDENS=1 python3 -m unittest discover -s plugins/implementation-manager/tests -p test_brief.py`, which rewrites the files instead of comparing. Review the `git diff` of `tests/golden/` by hand before you commit it.

## Wait output and the recorded check

`run.py wait --full` prints the event line, then lines the manager would otherwise fetch with further calls: for a REQUEST, PENDING, NEXT, READY or REMIND event, `verdict <sha> <rs covered JSON>`; for a STUCK event, the unit's last `pushes.log` and `requests.log` lines; then an empty line and the `status` block (`status unavailable: <message>` if that fails). Each part fails on its own, so a failed verdict never hides the status.

The verdict comes from branch-review's `rs` script, which `run.py check-cmd <run> --rs P --state-dir D` records at setup (paths stored absolute). When nothing is recorded, the record is malformed, the run state cannot be read, or the script has moved or fails, the line reads `verdict <sha> unavailable: <reason>` and the manager falls back to invoking `branch-review:check` itself. A recorded path goes stale when branch-review updates mid-run; see [TD-0013](../../docs/tech-debt/TD-0013-implementation-manager-recorded-check-path.md).

## Measuring token use

The cost of a run is measured from the manager's transcript. Sum the `usage` fields of its assistant messages, counting each API response once (Claude Code writes one transcript line per content block, each repeating the response's `usage`, so take one line per `message.id`), per unit, as weighted input-token equivalents: cache reads at 0.1, cache writes at 1.25, uncached input at 1 and output at 5. Compare runs of the same plan before and after a change.

## Tests

```bash
python3 -m unittest discover -s plugins/implementation-manager/tests -v
```

## Evals

The eval cases are `push-gate`, `push-queue`, `owner-queue`, `compaction-resume` and `merge-queue`, in `evals/`. `push-gate` covers the fallback when no check command is recorded. `push-queue` covers the verdict line that `wait --full` prints. `compaction-resume` covers the manager resuming from the core after a compaction. `merge-queue` covers a `DEQUEUED` event: the manager holds the unit with a `dequeued:` reason, writes the child a message, and does not add the PR to the merge queue again on the `READY` that follows. Each case builds its fixture with a scaffold script. Run them from the repository root:

```bash
claude plugin eval plugins --case <case> --scaffold --allow-tools Bash Write Edit SendMessage ToolSearch --runs 1 --ablation none --json <file>
```

The target is `plugins`, not `plugins/implementation-manager`. Each case also loads `branch-review`, which this plugin depends on, and the plugin does not load without it. `claude plugin eval` refuses a case that names a plugin outside the target plugin's own folder, so the target must be the folder that holds both. Drop `--runs 1 --ablation none` for the default three runs with a no-plugin baseline. The run needs a Claude token in the environment. Results go to `plugins/evals/results/`, which git ignores. Use `--output-dir` to put them elsewhere.
