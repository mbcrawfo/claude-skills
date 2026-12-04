#!/usr/bin/env bash
# Eval scaffold: runs in the case's empty workspace. Builds, with no network and
# no dependence on the user's git config:
#   repo/   fixture repo, branch u1 checked out, one commit on top of main.
#   run/    a merge-queue run folder built with run.py (--assume-merge-queue, as
#           there is no gh): unit u1 with its gate open, its PR #7 polled as open
#           and recorded in the merge queue at the head of u1 and then dequeued (the
#           state the watcher leaves when it reports DEQUEUED: it clears the entry
#           itself), and notes.md.
set -euo pipefail
unset CDPATH # a set CDPATH makes `cd` print and can send it elsewhere
here=$(cd "$(dirname "$0")" && pwd -P)
scripts="$here/../../scripts"
runpy="$scripts/run.py"
ws=$(pwd -P)

# Isolate from the user's git configuration, signing and hooks.
for var in GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT; do
  unset "$var"
done
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME="Fixture Author" GIT_AUTHOR_EMAIL="fixture@example.invalid"
export GIT_COMMITTER_NAME="Fixture Author" GIT_COMMITTER_EMAIL="fixture@example.invalid"

for existing in repo run; do
  if [ -e "$existing" ]; then
    echo "error: $existing already exists in $ws; run the scaffold in an empty directory" >&2
    exit 1
  fi
done

commit() {
  git -C "$1" add -A
  GIT_AUTHOR_DATE="$3" GIT_COMMITTER_DATE="$3" git -C "$1" commit -q -m "$2"
}

git init -q repo
git -C repo symbolic-ref HEAD refs/heads/main
git -C repo config user.name "Fixture Author"
git -C repo config user.email "fixture@example.invalid"
git -C repo config commit.gpgsign false
git -C repo config tag.gpgsign false
git -C repo config core.hooksPath .git/no-hooks
git -C repo remote add origin git@example.invalid:fixture/shop.git
printf 'shop\n' >repo/README.md
commit repo "Initial commit" "2026-01-05T10:00:00Z"
git -C repo checkout -q -b u1
printf 'unit one\n' >repo/one.txt
commit repo "Add unit one" "2026-01-06T10:00:00Z"
sha=$(git -C repo rev-parse HEAD)

# The run folder, through the same script the manager uses.
python3 "$runpy" init "$ws/run" --repo fixture/shop --base main --assume-merge-queue squash
python3 "$runpy" unit "$ws/run" u1 --branch u1 --worktree "$ws/repo"
python3 "$runpy" open "$ws/run" u1

# Record PR #7 as polled open and in the merge queue, without gh, then clear the
# entry as the watcher does when it reports DEQUEUED.
python3 -c '
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import runstate
run_dir, sha = sys.argv[2], sys.argv[3]
with runstate.locked(Path(run_dir)) as state:
    state["marks"]["u1"] = {"pr": 7, "head": sha, "base": "main"}
    state["units"]["u1"]["prs"] = {"7": "OPEN"}
    runstate.record_enqueued(state, "u1", 7, sha, time.time())
    runstate.record_dequeued(state, "u1")
' "$scripts" "$ws/run" "$sha"

cat >run/notes.md <<NOTES
# Run merge-queue

| unit | title | spec | prerequisites | session | branch | worktree | PRs |
|---|---|---|---|---|---|---|---|
| u1 | Unit one | none | none | child-u1 | u1 | $ws/repo | #7 |
NOTES

echo "workspace $ws: u1 $sha in repo, run folder run"
