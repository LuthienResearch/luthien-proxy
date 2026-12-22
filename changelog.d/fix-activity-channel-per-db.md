---
category: Fixes
---

**The activity monitor's Redis channel is scoped per Redis database**: activity events go to `luthien:activity:<db>`, where `<db>` is the database number in `REDIS_URL` (0 when none is given), so gateways that share a Redis server but use different databases each see only their own activity
  - Tools that subscribe to `luthien:activity` directly need the new channel name
