---
category: Chores & Docs
---

**Dev checks and the AGENTS.md parity check run with a read-only token**: `dev-checks.yaml` and `agents-parity.yml` now set `permissions: contents: read` instead of getting the repository's default token permissions, which can include write access
