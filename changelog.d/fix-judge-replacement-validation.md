---
category: Fixes
---

**SimpleLLM judge replacements are validated before they reach the client**: a `replace` reply is now treated as a failed judge call (retried, then `on_error` applies) when a block isn't a JSON object, its type isn't `text` or `tool_use`, its `text` isn't a string, its tool `name` isn't a non-empty string, or its tool `input` isn't a JSON object. Before, such replies went on the wire as non-string text or string tool input (which breaks the next turn), or silently removed the judged block.
