---
category: Fixes
---

**Non-streaming requests work with upstreams that use their own message ids**: when `ANTHROPIC_BASE_URL` points at an Anthropic-compatible API whose message ids don't start with `msg_`, non-streaming `/v1/messages` replies no longer fail with a 500
