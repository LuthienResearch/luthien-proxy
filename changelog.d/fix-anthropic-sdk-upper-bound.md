---
category: Fixes
---

**Fresh local installs use an Anthropic SDK the gateway works with**: a `pip`/`uv pip` install without `uv.lock` (as `luthien onboard` does in local mode) picked up Anthropic SDK 1.x or 2.x, where policy judge calls failed and requests with `temperature`, `top_p` or `top_k` were rejected
  - `anthropic` is held below 1.0, which removed those parameters from the calls the gateway makes
  - Existing local installs get the right version the next time luthien-proxy is reinstalled or upgraded
