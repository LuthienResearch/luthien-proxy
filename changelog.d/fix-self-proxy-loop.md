---
category: Fixes
---

**The gateway no longer forwards requests to itself without end**: with `ANTHROPIC_BASE_URL` (or a policy's `api_base`) pointing back at the gateway, one request used to turn into hundreds of nested requests until connections ran out
  - The gateway refuses to start when `ANTHROPIC_BASE_URL` is a loopback or all-interfaces address on its own port, and says how to fix it
  - Each upstream call carries a per-process id in `x-luthien-gateway-id`; a request that comes back with this gateway's own id is answered with 508 Loop Detected
