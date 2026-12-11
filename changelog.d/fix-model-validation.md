---
category: Fixes
---

**Reject a non-string model with 400**: `/v1/messages` now answers 400 `invalid_request_error` when `model` isn't a non-empty string, instead of a 500 (or a streamed error event) for a list or object and forwarding numbers, booleans, null or an empty string upstream
