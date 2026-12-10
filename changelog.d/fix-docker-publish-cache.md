---
category: Chores & Docs
---

**Published Docker images are built without the shared build cache**: in `docker-publish.yml`, builds that push images (main and release tags) no longer import layers from the GitHub Actions cache, so a cache entry written by an earlier, less trusted run can't end up in a published image
  - Main builds still write the cache, so pull request builds (which don't push) stay fast; release tag builds don't touch it at all
