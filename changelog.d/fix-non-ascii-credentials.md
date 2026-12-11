---
category: Fixes
---

**Non-ASCII credentials and headers no longer cause a 500**: A non-ASCII API key, bearer token, admin key or login password is now treated as a wrong credential (401/403/login error) instead of crashing the comparison, and `/v1` routes answer 400 for non-ASCII `anthropic-beta`, `anthropic-version` or `content-type` values they would otherwise fail to forward
