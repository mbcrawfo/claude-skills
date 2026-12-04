"""Scripted gh and clock fakes shared by the implementation-manager tests."""

from __future__ import annotations

import json

HEAD_A = "a" * 40
HEAD_B = "b" * 40


def check_run(status="COMPLETED", conclusion="SUCCESS", name="build"):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}


def status_context(state="SUCCESS", context="ci/legacy"):
    return {"__typename": "StatusContext", "context": context, "state": state, "description": ""}


def make_pr(
    *,
    state="OPEN",
    draft=False,
    merge="CLEAN",
    head=HEAD_A,
    base="main",
    checks=None,
    threads=(),
    total_threads=None,
    in_queue=False,
    removed=None,
):
    """A GraphQL `pullRequest` object into `base`; a green CheckRun by default.

    `removed` is a `(reason, created_at)` pair for the last merge-queue removal event, `created_at` an
    ISO-8601 string like GitHub's `createdAt`.
    """
    contexts = [check_run()] if checks is None else checks
    return {
        "state": state,
        "isDraft": draft,
        "mergeStateStatus": merge,
        "headRefOid": head,
        "baseRefName": base,
        "isInMergeQueue": in_queue,
        "timelineItems": {"nodes": [] if removed is None else [{"reason": removed[0], "createdAt": removed[1]}]},
        "reviewThreads": {
            "totalCount": len(threads) if total_threads is None else total_threads,
            "nodes": [{"isResolved": resolved} for resolved in threads],
        },
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": contexts}}}}]},
    }


def graphql(pr):
    return json.dumps({"data": {"repository": {"pullRequest": pr}}})


class FakeGh:
    """Answers `gh pr list` and `gh api graphql` from scripted queues.

    An item is a str (returned), a dict (a pullRequest, wrapped and dumped) or an exception (raised).
    The last `pr list` answer repeats; running out of graphql answers fails the test.

    For several PRs, `pr_list` may be a dict from branch to answers and `polls` a dict from PR number to
    answers. In a dict, each queue's last answer repeats.

    `branches` maps a branch name to a queue of answers for `gh api repos/<repo>/branches/<branch>` (the last
    repeats); an unlisted branch fails the test.

    `queues` answers the `mergeQueue` detection query (a dict like `{"configuration": {"mergeMethod": "SQUASH"}}`,
    or None for no queue); `rules` answers `gh api repos/<repo>/rules/branches/<base>` (a list of rules); `mutations`
    maps "node_id", "enqueue" and "dequeue" to queues of answers (a node id str, or a pullRequest dict with "id" and
    "baseRefName"; mutations answer any non-error item with an empty result). Each queue's last answer
    repeats; an unscripted node id is "PR_node".
    """

    def __init__(self, pr_list, polls=(), branches=None, queues=(), rules=(), mutations=None):
        self.pr_list = {k: list(v) for k, v in pr_list.items()} if isinstance(pr_list, dict) else list(pr_list)
        self.polls = {k: list(v) for k, v in polls.items()} if isinstance(polls, dict) else list(polls)
        self.branches = {k: list(v) for k, v in (branches or {}).items()}
        self.queues = list(queues)
        self.rules = list(rules)
        self.mutations = {k: list(v) for k, v in (mutations or {}).items()}
        self.calls = []

    @staticmethod
    def _next(queue):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def _graphql_query(self, args):
        return next((arg[6:] for arg in args if arg.startswith("query=")), "")

    def __call__(self, args):
        self.calls.append(list(args))
        query = self._graphql_query(args) if args[:2] == ["api", "graphql"] else ""
        if args[0] == "api" and "/rules/branches/" in args[1]:
            if not self.rules:
                raise AssertionError(f"unexpected rules call {args}")
            item = self._next(self.rules)
            if isinstance(item, Exception):
                raise item
            return json.dumps(item)
        if "mergeQueue(branch" in query:
            if not self.queues:
                raise AssertionError("unexpected mergeQueue call")
            item = self._next(self.queues)
            if isinstance(item, Exception):
                raise item
            return json.dumps({"data": {"repository": {"mergeQueue": item}}})
        if "enqueuePullRequest" in query or "dequeuePullRequest" in query or "pullRequest(number:$p){id" in query:
            kind = (
                "enqueue"
                if "enqueuePullRequest" in query
                else "dequeue"
                if "dequeuePullRequest" in query
                else "node_id"
            )
            queue = self.mutations.get(kind) or (["PR_node"] if kind == "node_id" else None)
            if queue is None:
                raise AssertionError(f"unexpected {kind} call")
            item = self._next(queue)
            if isinstance(item, Exception):
                raise item
            if kind == "node_id":
                node = item if isinstance(item, dict) else {"id": item, "baseRefName": "b"}
                return json.dumps({"data": {"repository": {"pullRequest": node}}})
            return json.dumps({"data": {kind: {}}})
        if args[0] == "api" and args[1].startswith("repos/"):
            branch = args[1].split("/branches/", 1)[1]
            if branch not in self.branches:
                raise AssertionError(f"unexpected branch-head call {args}")
            queue = self.branches[branch]
            item = queue.pop(0) if len(queue) > 1 else queue[0]
        elif args[:2] == ["pr", "list"]:
            queue = self.pr_list
            if isinstance(queue, dict):
                queue = queue[args[args.index("--head") + 1]]
            item = queue.pop(0) if len(queue) > 1 else queue[0]
        elif args[:2] == ["api", "graphql"] and isinstance(self.polls, dict):
            queue = self.polls[int(next(arg[2:] for arg in args if arg.startswith("p=")))]
            item = queue.pop(0) if len(queue) > 1 else queue[0]
        elif args[:2] == ["api", "graphql"]:
            if not self.polls:
                raise AssertionError("unexpected extra graphql call")
            item = self.polls.pop(0)
        else:
            raise AssertionError(f"unexpected gh call {args}")
        if isinstance(item, Exception):
            raise item
        return graphql(item) if isinstance(item, dict) else item

    def count(self, kind):
        return sum(1 for call in self.calls if call[:2] == kind)

    def mutation_calls(self, name):
        """The graphql calls that run the named mutation (`enqueuePullRequest` or `dequeuePullRequest`)."""
        return [call for call in self.calls if any(arg.startswith("query=") and name in arg for arg in call)]

    def branch_calls(self):
        """The branch-head calls made so far."""
        return [call for call in self.calls if call[0] == "api" and call[1].startswith("repos/")]


PR7 = json.dumps([{"number": 7}])
PR8 = json.dumps([{"number": 8}])
NO_PR = "[]"


class FakeClock:
    def __init__(self):
        self.t = 1_000_000.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds
