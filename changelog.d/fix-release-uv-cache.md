---
category: Chores & Docs
---

**Release workflows no longer use the shared uv cache**: `release.yml` and `release-cli.yml` turn off setup-uv's cache, so a release can't restore dependencies that an earlier, less trusted run put in the GitHub Actions cache
