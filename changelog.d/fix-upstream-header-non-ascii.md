---
category: Fixes
---

**`UPSTREAM_HEADERS` no longer fails requests with a non-ASCII session id**: a `${session_id}` (or `${env.X}` value) with letters outside ASCII, e.g. `sess-é`, made non-streaming requests return 500 and streaming ones an error event; such characters are now sent UTF-8 percent-encoded (`sess-%C3%A9`)
