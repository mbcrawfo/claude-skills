"""Reads a pull request's state through gh: one poll reduced to a Summary, and the check behind `run.py check`."""

from __future__ import annotations

import calendar
from collections.abc import Callable
from dataclasses import dataclass
import json
import re
import subprocess
import time
from urllib.parse import quote

QUERY = """query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){
  state isDraft mergeStateStatus headRefOid baseRefName isInMergeQueue
  timelineItems(last:1,itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]){nodes{
    ... on RemovedFromMergeQueueEvent{reason createdAt}}}
  reviewThreads(first:100){totalCount nodes{isResolved}}
  commits(last:1){nodes{commit{statusCheckRollup{contexts(first:100){nodes{
    __typename
    ... on CheckRun{name status conclusion}
    ... on StatusContext{context state description}
  }}}}}}}}}"""

QUEUE_QUERY = """query($o:String!,$n:String!,$b:String!){repository(owner:$o,name:$n){
  mergeQueue(branch:$b){id configuration{mergeMethod}}}}"""

NODE_ID_QUERY = (
    "query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){id baseRefName}}}"
)

ENQUEUE_MUTATION = (
    "mutation($id:ID!,$head:GitObjectID!){enqueuePullRequest(input:{pullRequestId:$id,expectedHeadOid:$head})"
    "{clientMutationId}}"
)

DEQUEUE_MUTATION = "mutation($id:ID!){dequeuePullRequest(input:{id:$id}){clientMutationId}}"

# GitHub's removal reasons (for a PR taken out of a merge queue) mapped to the manager's tokens.
# `merged` is not a removal; any other reason is "unknown".
REMOVAL_REASONS = {
    "failed_checks": "ci-failed",
    "checks_timed_out": "ci-timeout",
    "merge_conflict": "conflict",
    "manual": "manual",
}

PASSING_CONCLUSIONS = ("SUCCESS", "SKIPPED", "NEUTRAL")
RUNNING_STATES = ("PENDING", "EXPECTED")


class GhError(Exception):
    """A gh call failed; the message is what to show in the ERROR line."""


def run_gh(args: list[str]) -> str:
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    except OSError as exc:
        raise GhError(str(exc)) from exc
    if result.returncode != 0:
        raise GhError((result.stderr or result.stdout).strip() or f"gh exited {result.returncode}")
    return result.stdout


@dataclass(frozen=True)
class Summary:
    """What one poll saw. Two equal summaries on consecutive polls mean the PR is stable."""

    state: str
    draft: bool
    merge: str
    head: str
    base: str
    unresolved: int
    many_threads: bool
    total: int
    not_done: int
    failed: int
    in_queue: bool = False  # the PR is in GitHub's merge queue
    removed: str | None = None  # token of the latest merge-queue removal; None for none or `merged`
    removed_at: float | None = None  # that removal's createdAt, epoch seconds

    @property
    def conflict(self) -> bool:
        """The PR cannot merge as it stands because of conflicts with its base."""
        return self.merge in ("DIRTY", "CONFLICTING")

    def reasons(self, merge_queue: bool = False) -> str:
        """Why the PR is not ready: a space-led list, empty when it is. The base branch is judged by the caller.

        With `merge_queue`, a PR behind its base is ready: GitHub's merge queue brings it up to date itself.
        """
        reasons = []
        if self.draft:
            reasons.append("draft")
        if self.in_queue:
            reasons.append("in-merge-queue")
        if self.merge not in ("CLEAN", "HAS_HOOKS") and not (merge_queue and self.merge == "BEHIND"):
            reasons.append(f"merge={self.merge}")
        if self.total == 0:
            reasons.append("no-checks")
        if self.not_done:
            reasons.append(f"checks-running={self.not_done}")
        if self.failed:
            reasons.append(f"checks-failed={self.failed}")
        if self.unresolved:
            reasons.append(f"unresolved-threads={self.unresolved}")
        if self.many_threads:
            reasons.append("over-100-threads")
        return "".join(f" {reason}" for reason in reasons)


def summarize(pr: dict) -> Summary:
    """Reduces the GraphQL `pullRequest` object to a Summary.

    Raises KeyError, TypeError or AttributeError on a malformed object.
    """
    commits = pr["commits"]["nodes"]
    rollup = commits[0]["commit"]["statusCheckRollup"] if commits else None
    contexts = ((rollup or {}).get("contexts") or {}).get("nodes") or []
    checks = []  # (done, ok)
    for node in contexts:
        if node["__typename"] == "CheckRun":
            checks.append((node["status"] == "COMPLETED", node["conclusion"] in PASSING_CONCLUSIONS))
        else:
            checks.append((node["state"] not in RUNNING_STATES, node["state"] == "SUCCESS"))
    threads = pr["reviewThreads"]
    head = pr["headRefOid"]
    if not isinstance(head, str):
        raise TypeError("headRefOid is not a string")
    base = pr["baseRefName"]
    if not isinstance(base, str):
        raise TypeError("baseRefName is not a string")
    removed = removed_at = None
    events = (pr.get("timelineItems") or {}).get("nodes") or []
    if events and events[-1].get("reason") != "merged":
        removed = REMOVAL_REASONS.get(events[-1]["reason"], "unknown")
        removed_at = _parse_time(events[-1].get("createdAt"))
    return Summary(
        state=pr["state"],
        draft=bool(pr["isDraft"]),
        merge=pr["mergeStateStatus"],
        head=head,
        base=base,
        unresolved=sum(1 for thread in threads["nodes"] if not thread["isResolved"]),
        many_threads=threads["totalCount"] > 100,
        total=len(checks),
        not_done=sum(1 for done, _ in checks if not done),
        failed=sum(1 for done, ok in checks if done and not ok),
        in_queue=bool(pr.get("isInMergeQueue")),
        removed=removed,
        removed_at=removed_at,
    )


def _parse_time(text: object) -> float | None:
    """GitHub's ISO-8601 timestamp as epoch seconds; fractional seconds are dropped and an offset is applied.

    None for anything unparseable, so a bad value costs the removal time, not the poll.
    """
    if not isinstance(text, str):
        return None
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(?:Z|([+-])(\d\d):?(\d\d))?", text)
    if match is None:
        return None
    try:
        seconds = float(calendar.timegm(time.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return None
    if match.group(2):
        offset = int(match.group(3)) * 3600 + int(match.group(4)) * 60
        seconds -= offset if match.group(2) == "+" else -offset
    return seconds


def find_open_pr(repo: str, branch: str, gh: Callable[[list[str]], str]) -> int | None:
    out = gh(["pr", "list", "-R", repo, "--head", branch, "--state", "open", "--json", "number"])
    try:
        prs = json.loads(out)
        return int(prs[0]["number"]) if prs else None
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise GhError(f"unexpected output: {out.strip()[:200]}") from exc


def branch_head(repo: str, branch: str, gh: Callable[[list[str]], str]) -> str:
    """The commit sha at the tip of the branch on the remote. Raises GhError when gh fails or answers no sha."""
    out = gh(["api", f"repos/{repo}/branches/{quote(branch, safe='/')}", "--jq", ".commit.sha"]).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", out):
        raise GhError(f"unexpected output for branch {branch}: {out[:200]}")
    return out


def poll_pr(repo: str, pr: int, gh: Callable[[list[str]], str]) -> Summary:
    owner, _, name = repo.rpartition("/")
    out = gh(["api", "graphql", "-f", f"query={QUERY}", "-f", f"o={owner}", "-f", f"n={name}", "-F", f"p={pr}"])
    if not out.strip():
        raise GhError("empty output")
    try:
        return summarize(json.loads(out)["data"]["repository"]["pullRequest"])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise GhError(f"unexpected output: {out.strip()[:200]}") from exc


def merge_queue_method(repo: str, base: str, gh: Callable[[list[str]], str]) -> str:
    """The merge method of GitHub's merge queue on `base`: "merge", "squash" or "rebase".

    "none" when the branch has no merge queue (no rules call is made then); "unknown" when there is one but
    neither the queue's configuration (hidden without admin rights) nor the branch rules name the method.
    Raises GhError when gh fails or answers something unexpected.
    """
    owner, _, name = repo.rpartition("/")
    out = gh(["api", "graphql", "-f", f"query={QUEUE_QUERY}", "-f", f"o={owner}", "-f", f"n={name}", "-f", f"b={base}"])
    try:
        queue = json.loads(out)["data"]["repository"]["mergeQueue"]
        if queue is None:
            return "none"
        method = (queue.get("configuration") or {}).get("mergeMethod")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise GhError(f"unexpected output: {out.strip()[:200]}") from exc
    if method:
        return str(method).lower()
    out = gh(["api", f"repos/{repo}/rules/branches/{quote(base, safe='/')}"])
    try:
        for rule in json.loads(out):
            if rule.get("type") == "merge_queue":
                method = (rule.get("parameters") or {}).get("merge_method")
                return str(method).lower() if method else "unknown"
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise GhError(f"unexpected output: {out.strip()[:200]}") from exc
    return "unknown"


def pr_node(repo: str, pr: int, gh: Callable[[list[str]], str]) -> tuple[str, str | None]:
    """The PR's GraphQL node id and its base branch (None when GitHub does not say)."""
    owner, _, name = repo.rpartition("/")
    out = gh(["api", "graphql", "-f", f"query={NODE_ID_QUERY}", "-f", f"o={owner}", "-f", f"n={name}", "-F", f"p={pr}"])
    try:
        node = json.loads(out)["data"]["repository"]["pullRequest"]
        node_id = node["id"]
        base = node.get("baseRefName")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise GhError(f"unexpected output: {out.strip()[:200]}") from exc
    if not isinstance(node_id, str) or not node_id:
        raise GhError(f"unexpected output: {out.strip()[:200]}")
    return node_id, base if isinstance(base, str) and base else None


def pr_node_id(repo: str, pr: int, gh: Callable[[list[str]], str]) -> str:
    return pr_node(repo, pr, gh)[0]


def enqueue_pr(repo: str, pr: int, head: str, gh: Callable[[list[str]], str], base: str | None = None) -> None:
    """Adds the PR to GitHub's merge queue if `head` is still its head commit.

    With `base`, the PR must target that branch: a PR into another branch (or one whose base GitHub does not
    say) raises GhError before any mutation is sent. Raises GhError with GitHub's message when it does not queue.
    """
    node_id, actual = pr_node(repo, pr, gh)
    if base is not None and actual != base:
        raise GhError(
            f"PR #{pr} targets {actual or 'an unknown branch'}, not {base}: only a PR into it joins the merge queue"
        )
    gh(["api", "graphql", "-f", f"query={ENQUEUE_MUTATION}", "-f", f"id={node_id}", "-f", f"head={head}"])


def dequeue_pr(repo: str, pr: int, gh: Callable[[list[str]], str]) -> str:
    """Takes the PR out of GitHub's merge queue: "removed", or "merged" when it had already merged.

    See `dequeue_pr_reason`, which also says why GitHub had dropped it.
    """
    return dequeue_pr_reason(repo, pr, gh)[0]


def dequeue_pr_reason(repo: str, pr: int, gh: Callable[[list[str]], str]) -> tuple[str, str | None, float | None]:
    """Takes the PR out of GitHub's merge queue; returns (outcome, reason, reason_at).

    The outcome is "removed", or "merged" when it had already merged. GitHub's error text for a PR that is not
    queued is undocumented, so on a mutation error this polls the PR: MERGED gives "merged"; OPEN and not in the
    queue gives "removed"; otherwise the original GhError is raised. In that last case the reason is GitHub's
    latest removal reason (as in `REMOVAL_REASONS`, or "unknown") and its time in epoch seconds, when there is one;
    both are None when the mutation itself removed the PR.
    """
    node_id = pr_node_id(repo, pr, gh)
    try:
        gh(["api", "graphql", "-f", f"query={DEQUEUE_MUTATION}", "-f", f"id={node_id}"])
    except GhError as exc:
        try:
            s = poll_pr(repo, pr, gh)
        except GhError:
            raise exc from None
        if s.state == "MERGED":
            return "merged", None, None
        if s.state == "OPEN" and not s.in_queue:
            return "removed", s.removed, s.removed_at
        raise exc
    return "removed", None, None


def check_once(
    repo: str,
    branch: str,
    *,
    gh: Callable[[list[str]], str],
    sleep: Callable[[float], None],
    confirm_seconds: float = 30,
    base: str | None = None,
    merge_queue: bool = False,
) -> str:
    """Checks the branch's PR now and returns exactly one line:

    READY <pr> <head-sha>                    two identical clean polls `confirm_seconds` apart
    NOT-READY <pr> head=<sha7><reasons>      open but not ready; a PR behind its base says `merge=BEHIND`,
                                             unless `merge_queue` is set, which makes BEHIND ready
    NOT-READY <pr> head=<sha7> blocked: targets <ref>, not <base>
                                             it would be READY, but `base` is given and the PR targets another branch
    NOT-READY - no open PR from <branch>
    MERGED <pr> | CLOSED <pr>                the PR was seen in that state
    ERROR <message>                          the first failing gh call
    """
    try:
        pr = find_open_pr(repo, branch, gh)
    except GhError as exc:
        return f"ERROR gh pr list: {exc}"
    if pr is None:
        return f"NOT-READY - no open PR from {branch}"
    prev: Summary | None = None
    polls = 0
    while True:
        try:
            s = poll_pr(repo, pr, gh)
        except GhError as exc:
            return f"ERROR gh api graphql on PR {pr}: {exc}"
        if s.state in ("MERGED", "CLOSED"):
            return f"{s.state} {pr}"
        reasons = s.reasons(merge_queue)
        polls += 1
        if not reasons:
            if prev == s:
                if base is not None and s.base != base:
                    return f"NOT-READY {pr} head={s.head[:7]} blocked: targets {s.base}, not {base}"
                return f"READY {pr} {s.head}"
        elif polls >= 2:
            return f"NOT-READY {pr} head={s.head[:7]}{reasons}"
        prev = s
        sleep(confirm_seconds)
