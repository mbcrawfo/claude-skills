# TD-0018: implementation-manager: runs begun before 0.11.0 on a base with a merge queue

## Problem

A run begun before implementation-manager 0.11.0 stores its push queue mode (`serial` or `parallel`) in `run.json`, and `load` keeps it. If the base branch has a merge queue, the manager merges with `gh pr merge`, which on such a branch enables auto-merge or enqueues the PR. The merge then comes back `OPEN`, not `MERGED`, and the manager files a decision item for it. See [`merge-bar.md`](../../plugins/implementation-manager/skills/implementation-manager/references/merge-bar.md) and the design, [`2026-12-03-implementation-manager-merge-queue-design.md`](../superpowers/specs/2026-12-03-implementation-manager-merge-queue-design.md).

## Why it exists

Migrating a stored run to `merge-queue` mode would need a state migration for runs in unknown states (PRs in flight, slots held). The owner can finish such a run, or start a new one, so it was not worth the code.

## Impact

Low. It affects only a run that started before 0.11.0 and is still open after the update, on a base with a merge queue. Each merge shows as a decision item, and the PR still merges in GitHub's merge queue.

## Proposed fix

Let `run.py set <run> queue merge-queue` migrate a run with no PR in flight, and have `load` print a one-line warning when a stored mode disagrees with the base's merge queue.

## Trigger

A report of decision items for merges on a base with a merge queue, or a long run that spans the update.
