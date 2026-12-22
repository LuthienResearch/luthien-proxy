---
category: Fixes
---

**Session ids with control characters are kept in history**: a NUL or a lone surrogate in the session id (from `metadata.user_id` or `x-session-id`) or in a JWT `sub` could stop the call's history rows from being written
  - Session ids are now cleaned like user ids: ASCII control characters, DEL and lone surrogates are removed, surrounding whitespace is trimmed and the value is capped at 256 characters; an id with nothing left falls back to `x-session-id` or no session
