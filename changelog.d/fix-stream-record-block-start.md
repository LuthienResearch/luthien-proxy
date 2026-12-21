---
category: Fixes
---

**Recorded streaming responses keep content sent in a block's start event**: text, thinking and signature, and tool input that an upstream puts in `content_block_start` now appear in history, as they already did for the client and for non-streaming replies
  - Tool input from the start event is replaced by `input_json_delta` data when that arrives
