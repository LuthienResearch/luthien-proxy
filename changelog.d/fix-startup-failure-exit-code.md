---
category: Fixes
---

**Gateway exits with status 3 when startup fails**: a startup error such as a policy config that fails to load, migrations that are behind or an invalid `UPSTREAM_HEADERS` used to stop the gateway with status 0, so Docker restart policies and other supervisors treated it as a clean stop
  - 3 is the code uvicorn itself uses for a failed startup
