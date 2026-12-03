# TD-0019: implementation-manager: merge queue known gaps

## Problem

Three gaps remain in merge-queue mode (design: [`2026-12-03-implementation-manager-merge-queue-design.md`](../superpowers/specs/2026-12-03-implementation-manager-merge-queue-design.md)):

- If the rollback of `run.py mq-add` fails after a late refusal, the PR stays in GitHub's merge queue and the run does not record it. Only the refusal message says so (the PR is still in GitHub's merge queue and must be removed by hand), and the manager must tell the owner. `status` and the watcher cannot show it. See `mq-add` in [`run.py`](../../plugins/implementation-manager/scripts/run.py).
- Whether a push to a queued PR removes it from GitHub's merge queue is unconfirmed. The design does not depend on it: `go` makes the PR due for removal, so the manager takes it out before the child pushes.
- A hold whose reason starts with `dequeued:` gets no `STALLED`, unlike an `answer sent:` hold, although it waits on the child. The watcher checks only the `answer sent:` prefix ([`watcher.py`](../../plugins/implementation-manager/scripts/watcher.py)).

## Why it exists

The first gap needs a second failure on top of a refusal, and a retry loop would hide it. The second needs a throwaway repository with a merge queue to test. The third is a small difference that the design allowed.

## Impact

Low. The first gap can let a PR merge that the manager meant to keep out, but only after two `gh` failures, and the message names it. The others only cost a missed reminder or a safe extra removal.

## Proposed fix

Record a failed rollback in `run.json` so `status` lists it under "needs the manager" until the owner removes the PR. Test the push case on a throwaway repository. Let the watcher treat `dequeued:` like `answer sent:`.

## Trigger

A PR found in GitHub's merge queue that the run does not list, or a unit held `dequeued:` that nobody notices.
