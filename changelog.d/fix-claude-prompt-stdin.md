---
category: Fixes
---

**Claude Code judge handles large prompts**: `ClaudeCodeProvider` sends the prompt to `claude -p` on stdin and the system prompt through `--system-prompt-file`, instead of as command-line arguments
  - Linux limits one argument to 128 KiB, so judging a large tool call (e.g. writing a big file) could fail to start
  - Characters that can't be encoded as UTF-8 (lone surrogates) are replaced instead of failing the judge call
