---
category: Fixes
---

**History, user-label and debug endpoints answer 422 for a NUL character instead of 500 on Postgres**: the session list filters (`user_id`, `model`, `q`), session ids in the session and export paths, user-label ids and display names, and debug call ids are checked before they reach the database
  - On SQLite a NUL in `q` also answered 500, and a NUL in a user label was stored as is
