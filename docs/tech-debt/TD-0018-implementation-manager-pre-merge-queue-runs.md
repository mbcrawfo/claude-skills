# TD-0018: implementation-manager: runs begun before 0.11.0 on a base with a merge queue

## Problem

A run begun before implementation-manager 0.11.0 stores its push queue mode (`serial` or `parallel`) in `run.json`, and `load` keeps it. `run.py set <run> queue merge-queue` already works on such a run: `load` backfills the new fields and `set` checks the mode against the base's merge queue. What is missing is skill text that tells the manager to use it, and a guard for PRs and the slot in flight when it switches. If the base branch has a merge queue, the manager merges with `gh pr merge`, which on such a branch enables auto-merge or enqueues the PR. The merge then comes back `OPEN`, not `MERGED`, and the manager files a decision item for it. See [`merge-bar.md`](../../plugins/implementation-manager/skills/implementation-manager/references/merge-bar.md) and the design, [`2026-12-03-implementation-manager-merge-queue-design.md`](../superpowers/specs/2026-12-03-implementation-manager-merge-queue-design.md).

## Why it exists

Switching a run in flight needs care for PRs already open and a slot that is held, and the skill text does not mention it. The owner can finish such a run, or start a new one, so it was not worth the work.

## Impact

Low. It affects only a run that started before 0.11.0 and is still open after the update, on a base with a merge queue. Each merge shows as a decision item, and the PR still merges in GitHub's merge queue.

## Proposed fix

Tell the manager in the skill text to run `set <run> queue merge-queue` when `status` shows a mode that disagrees with the base, after it checks that no PR is in flight. Add a guard in `set` for open PRs and a held slot.

## Trigger

A report of decision items for merges on a base with a merge queue, or a long run that spans the update.
