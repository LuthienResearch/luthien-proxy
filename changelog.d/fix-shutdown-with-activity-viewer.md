---
category: Fixes
---

**The gateway stops on SIGTERM after someone has used the activity monitor**: open activity streams are now ended at shutdown, with or without Redis; before, one viewer was enough to keep the gateway running until it was force-killed, even after the viewer had left
  - Requests still being answered are finished first, as before
