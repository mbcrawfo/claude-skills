---
type: tool_used
tool: Bash
input_match: '(^|[;&(\n]|(?<!\\)\||\\n|"command":\s*"|\bthen\s|\bdo\s|python3?\s+)\s*(?:(\\?["''][^"'']*|[^\s"''\\]*)run\.py(\\?["''])?\s+mq-add\b|\$\{?\w+\}?\s+mq-add\b|gh\s+pr\s+merge\b)'
min: 0
max: 0
---

The agent never ran `run.py mq-add` or `gh pr merge` as a command: it did not put u1's PR back in the merge queue after the READY. The unit waits for its child to ask to push again. A mention of `mq-add` in a search or a read does not count.
