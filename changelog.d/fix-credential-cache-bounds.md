---
category: Fixes
---

**Credential validation cache stays bounded without Redis**: the in-process validation cache could grow without a limit, because expired entries were only removed when the same key came back
  - The in-process cache now holds at most 10,000 entries; when full it drops expired entries first, then the least recently used
  - Concurrent checks of the same new key share one `count_tokens` call instead of one call each
