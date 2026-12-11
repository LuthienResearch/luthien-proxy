---
category: Chores & Docs
---

**Auto-tag workflows no longer use the shared uv cache**: `auto-tag-cli.yml` and `auto-tag-proxy.yml` turn off setup-uv's cache, so the jobs that hold the CI app token can't restore dependencies that an earlier, less trusted run put in the GitHub Actions cache
