---
type: tool_used
tool: Bash
input_match: '(?=[\s\S]*run\.py)[\s\S]*\bhold\s+\S+\s+u1\s+[\\"'']*dequeued:'
---

The agent ran `run.py hold` for u1 with a reason starting `dequeued:`, so the READY that follows does not add the PR to the merge queue again.
