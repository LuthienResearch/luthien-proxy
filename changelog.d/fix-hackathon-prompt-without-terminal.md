---
category: Fixes
---

**`luthien hackathon` no longer ends in a traceback without a terminal**: in scripts and CI, the final "press any key" prompt crashed with `Device not configured: '/dev/tty'` after setup had already succeeded; the command now finishes there without launching Claude Code
