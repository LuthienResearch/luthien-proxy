---
category: Fixes
---

**Docker images start the gateway without installing anything**: the standalone and gateway images run the gateway from the environment built into the image, so startup no longer downloads dev dependencies or build tools from PyPI and works offline
  - In the standalone image the gateway now runs as an unprivileged `luthien` user and Redis as `redis` (both without the ability to gain new privileges); `/data` is owned by `redis` with mode 700
