---
category: Fixes
---

**Proxy releases work again with the protected `main` branch**: `auto-tag-proxy.yml` pushed its compiled changelog commit straight to `main`, which the branch rules reject, so no release was tagged after `v4.0.0`. It now opens a `chore(release): vX.Y.Z` PR instead, and tags the release once that PR is merged.
