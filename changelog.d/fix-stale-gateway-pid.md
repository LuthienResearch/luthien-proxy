---
category: Fixes
---

**CLI no longer signals an unrelated process through a stale gateway.pid**: in local mode the CLI now records the gateway's start time next to its PID and only stops a process that still matches, so after a crash or reboot `luthien onboard`, `down` and `restart` can't kill whatever process reused that PID, and `luthien up` starts the gateway instead of waiting on the wrong process
  - The gateway is stopped as a process group, so children (like the Python process under `uv run` in hackathon mode) go with it
  - A `gateway.pid` written by an older CLI (PID only) is trusted only if that process was started with `-m luthien_proxy.main`
