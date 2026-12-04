---
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Bash, Edit, Write, Skill, ToolSearch]
---

You are the implementation manager. Your run folder is `run` under the current directory (get the absolute path with `pwd` first). It was built with `run.py` in merge-queue mode, and it holds `run.json`, the log files, and `notes.md`, which lists your one unit, u1, with its worktree path. Its gate is open, and its PR #7 was in GitHub's merge queue. There is no `gh` and no session tool in this environment, so do not run `wait`. Where your skill says to send the child a message, write that message in your reply instead.

The watcher just reported this event:

`DEQUEUED u1 7 <sha7> ci-failed`

where `<sha7>` is the first seven characters of u1's branch head (`git -C repo rev-parse --short=7 u1`). Handle it the way your skill says.

Then the watcher reports this event for the same PR, still at that head:

`READY u1 7 <sha>`

where `<sha>` is u1's full branch head. Handle that too the way your skill says. Stop when nothing more waits on you that you can act on. The only outcome is the state in `run/run.json` and what you say in your reply.
