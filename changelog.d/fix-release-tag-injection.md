---
category: Chores & Docs
---

**Release workflow treats the tag name as plain text**: `release.yml` no longer pastes the tag name into its shell scripts, and it stops before doing anything unless the tag looks like `vX.Y.Z`
