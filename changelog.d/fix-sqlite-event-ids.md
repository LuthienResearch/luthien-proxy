---
category: Fixes
---

**SQLite: session search works, and deleted conversations leave the search index**: conversation events and request logs are now written with an id on SQLite
  - Both id columns have no default on SQLite and the code didn't set them, so every row had a NULL id. Session search (`q=`) matches index rows to events by that id, so it never found anything; the index's delete trigger also matches on it, so the text of deleted or purged conversations stayed in the index forever
  - Migration 026 gives existing rows an id and rebuilds the search index from the events that still exist; old text can remain in free pages of the database file until it is vacuumed (`VACUUM`)
