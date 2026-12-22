---
category: Fixes
---

**Text-modifying policies no longer stream overlapping content blocks**: when a policy built on `TextModifierPolicy` appends text (e.g. `OnboardingPolicy`, `HackathonOnboardingPolicy`), the held-back text block is now always closed before the next block starts. Before, a second text block, a server tool (web search), or a thinking block could start while the first text block was still open. The appended text goes on the last text block, or on the text block right before the first non-text block. The streaming protocol validator now also reports a block that starts while another one is still open (`single_open_block`).
