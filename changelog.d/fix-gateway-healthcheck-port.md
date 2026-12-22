---
category: Fixes
---

**Docker health checks follow `PORT`**: a gateway or standalone container started with only `PORT` set served on that port but its Docker health check kept probing 8000, so it was marked unhealthy
  - The `Dockerfile.gateway` and `Dockerfile.standalone` health checks now use `GATEWAY_PORT`, then `PORT`, then 8000, the same order as their startup scripts
