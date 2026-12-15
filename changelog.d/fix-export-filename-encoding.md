---
category: Fixes
---

**History export works for session ids with non-Latin-1 letters**: `/api/history/sessions/{id}/export` and `/export/jsonl` returned 500 for ids like `sess-日本` because the download filename went into the header as-is. The header now has an ASCII `filename` (other letters become `_`) plus an RFC 5987 `filename*` carrying the real name, which browsers use.
