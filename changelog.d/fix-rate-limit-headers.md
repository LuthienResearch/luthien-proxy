---
category: Fixes
---

**Rate-limited `/v1/messages` requests get their retry headers back**: the 429 for `/v1/messages` and `/v1/messages/count_tokens` was missing `Retry-After` and the `X-RateLimit-*` headers, so clients couldn't tell how long to wait
