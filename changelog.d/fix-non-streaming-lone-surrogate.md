---
category: Fixes
---

**Non-streaming replies with a lone surrogate answer 200 instead of 500**: when the upstream reply contains half of a UTF-16 pair sent as a JSON escape (e.g. `"\ud800"`), non-streaming `/v1/messages` now returns the reply with the surrogate kept as a JSON escape, as streaming already did
  - Non-ASCII characters in non-streaming replies are now sent as `\uXXXX` escapes, matching the streaming path; the decoded JSON is unchanged
