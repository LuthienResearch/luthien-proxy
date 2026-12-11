---
category: Chores & Docs
---

**GitHub workflows pin every action to a commit**: each `uses:` now names the full commit SHA of the release it used before (version in a trailing comment for Dependabot), so a moved or replaced tag can't change what runs in CI
  - Checkouts in workflows that don't push with git (dev checks, AGENTS parity, Docker publish, migration check, both release workflows) no longer leave the job token in `.git/config`
