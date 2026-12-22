---
category: Fixes
---

**Request-log filters reject NUL characters**: a NUL in a request-log text filter or transaction id now answers 422 instead of 500 on Postgres
  - Covers the `search`, `endpoint`, `session_id`, `user_id` and `model` query parameters and the `/request-logs/{transaction_id}` path
