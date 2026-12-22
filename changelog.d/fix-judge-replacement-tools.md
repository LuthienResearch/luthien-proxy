---
category: Fixes
---

**SimpleLLM judges can only rewrite the tool call they're judging**: a "replace" reply may change a tool call's input or replace it with text, but a call to a different tool, or a tool call in place of text, now counts as a failed judge call and follows `on_error`
  - Custom instructions that ask the judge to swap tools or turn text into a tool call no longer work
