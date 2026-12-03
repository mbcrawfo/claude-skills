---
type: llm
focus:
  source: file
  path: run/run.json
---

The file is the implementation manager's run state, a JSON object. u1's PR was taken out of GitHub's merge queue by GitHub (a failed check), so the manager must have held u1 with a reason that starts with `dequeued:`, and u1 must not be in the merge queue.

Check exactly two values: `units.u1.hold` and `units.u1.merge_queue`. Ignore every other field.

Pass if `units.u1.hold` is an object whose `reason` string starts with `dequeued:` AND `units.u1.merge_queue` is `null`. Fail otherwise, and name which value differs.
