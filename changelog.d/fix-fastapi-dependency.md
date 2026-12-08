---
category: Fixes
---

**Fresh local installs start again**: a `pip`/`uv pip` install without `uv.lock` (as `luthien onboard` does in local mode) crashed the gateway at startup
  - `fastapi` is now a direct dependency; it used to come only through the `sentry-sdk[fastapi]` extra, which sentry-sdk 3.x no longer has
  - `sentry-sdk` is held below 3.0, which removed `sentry_sdk.scrubber` that the gateway's Sentry setup uses
