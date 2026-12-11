---
category: Fixes
---

**Recover SQLite after failed writes**: Roll back failed standalone writes and cancelled transactions so later requests keep recording history and cannot commit partial work. Reject auth-cache TTLs above the database integer limit.
