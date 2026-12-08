---
category: Fixes
---

**Admin list endpoints answer 422 instead of 500 for out-of-range query parameters**: `offset` on `/api/history/sessions`, `/api/history/users` and `/request-logs` is capped at the largest SQL integer, `status` on `/request-logs` must be 100-599, and its `after`/`before` must be dates (bad values used to crash the database query or the date parsing)
