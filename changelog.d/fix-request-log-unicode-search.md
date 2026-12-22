---
category: Fixes
---

**Request-log body search finds non-ASCII text on SQLite**: searching `/request-logs` for text like `München`, `日本` or an emoji returned nothing on SQLite, because bodies are stored with those characters escaped; the search term is now escaped the same way, so logs already recorded are found too
