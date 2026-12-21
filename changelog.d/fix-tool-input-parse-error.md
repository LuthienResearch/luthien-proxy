---
category: Fixes
---

**Non-streaming requests answer 502 instead of 500 when the backend sends a response that can't be parsed**: for example tool input containing half of an emoji pair (a lone surrogate escape), which the Anthropic SDK rejects; the error names the backend as the cause
