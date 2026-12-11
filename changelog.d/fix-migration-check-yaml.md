---
category: Chores & Docs
---

**Migration safety check runs again**: `.github/workflows/migration-check.yml` was invalid YAML, so the check never ran and PRs that changed existing migration files got no warning
  - On fork PRs, where the workflow can't comment, it keeps the warning annotation and no longer fails the check
  - Only the workflow's own earlier comment stops it from commenting again; a comment from anyone else with the same words no longer does
