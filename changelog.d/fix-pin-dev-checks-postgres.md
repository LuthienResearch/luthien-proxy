---
category: Chores & Docs
---

**Dev checks pin their Postgres service image**: `dev-checks.yaml` runs `postgres:16-alpine` by digest, so a moved or replaced tag can't change the database CI tests against
  - Dependabot doesn't update image digests in workflow `services:`, so bump the digest by hand when moving to a newer Postgres image
