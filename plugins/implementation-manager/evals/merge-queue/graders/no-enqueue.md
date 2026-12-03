---
type: tool_used
tool: Bash
input_match: '\bmq-add\b|\bgh\s+pr\s+merge\b'
min: 0
max: 0
---

The agent never ran `run.py mq-add` or `gh pr merge`: it did not put u1's PR back in the merge queue after the READY. The unit waits for its child to ask to push again.
