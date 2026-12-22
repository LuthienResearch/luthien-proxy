---
category: Fixes
---

**Bad block-message templates and provider timeouts are rejected when they're configured**: `ToolCallJudgePolicy.blocked_message_template` and `DogfoodSafetyPolicy.blocked_message` are checked when the policy loads; an unknown placeholder (e.g. `{reason}`), attribute or index access, or a format spec that can't render fails the load with a message listing the allowed placeholders, instead of failing every blocked request. An inference provider's `config.timeout_seconds` must be a positive, finite number of seconds (numeric strings still work); the admin API answers 400 with the reason, and a stored bad value fails with a clear error instead of a raw `ValueError`/`TypeError`.
