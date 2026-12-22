---
category: Fixes
---

**Gateway image starts without `GATEWAY_PORT` or `PORT`**: a plain `docker run` of the gateway image exited at startup because the port became an empty string; it now listens on 8000, like the standalone image
