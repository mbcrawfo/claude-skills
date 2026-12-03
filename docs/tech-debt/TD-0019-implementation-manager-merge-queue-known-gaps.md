# TD-0019: implementation-manager: merge queue known gaps

## Problem

Two gaps remain in merge-queue mode (design: [`2026-12-03-implementation-manager-merge-queue-design.md`](../superpowers/specs/2026-12-03-implementation-manager-merge-queue-design.md)):

- If the rollback of `run.py mq-add` fails after a late refusal, the PR stays in GitHub's merge queue and the run does not record it. Only the refusal message says so (the PR is still in GitHub's merge queue and must be removed by hand), and the manager must tell the owner. `status` and the watcher cannot show it. See `mq-add` in [`run.py`](../../plugins/implementation-manager/scripts/run.py).
- Whether a push to a queued PR removes it from GitHub's merge queue is unconfirmed. The design does not depend on it: `go` makes the PR due for removal, but the child polls for the `go` every 30 s and the manager runs `mq-remove` separately, so the old head may merge in that window. A push that lands before `mq-remove` leaves a stale entry; `dequeue_due` reports it as `head moved`, so `mq-remove` still clears it.

## Why it exists

The first gap needs a second failure on top of a refusal, and a retry loop would hide it. The second needs a throwaway repository with a merge queue to test.

## Impact

Low. The first gap can let a PR merge that the manager meant to keep out, but only after two `gh` failures, and the message names it. The other only costs a safe extra removal.

## Proposed fix

Record a failed rollback in `run.json` so `status` lists it under "needs the manager" until the owner removes the PR. Test the push case on a throwaway repository.

## Trigger

A PR found in GitHub's merge queue that the run does not list.
