---
category: Fixes
---

**Request logs keep requests with NUL characters or lone surrogates in their text fields**: these characters in the model, URL, endpoint, error, session or user id are stored as `�` instead of making the database drop the call's request-log rows
