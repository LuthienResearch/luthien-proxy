---
category: Fixes
---

**Credential validation cache stays bounded without Redis**: every unknown key a caller presented added an entry to the in-process validation cache, and expired entries were only removed when the same key came back, so random keys grew memory without limit
  - The in-process cache now holds at most 10,000 entries; when full it drops expired entries first, then the least recently used
  - Concurrent checks of the same new key share one `count_tokens` call instead of one call each
