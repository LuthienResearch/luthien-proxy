---
category: Fixes
---

**Gateway finishes shutting down while a client has stopped reading its stream**: SIGTERM no longer waits forever for open responses
  - Open responses get up to `GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS` (default 1 second) to finish, then they're cut off and the gateway's own shutdown work, such as sending the remaining webhooks, still runs
  - Raise it when your supervisor allows a longer stop timeout, so long model replies in progress at shutdown get to finish
