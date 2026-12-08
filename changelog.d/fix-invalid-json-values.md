---
category: Fixes
---

**`/v1/messages` answers 400 instead of 500 for JSON it can't forward**: `NaN`, `Infinity`, numbers too large for a float (e.g. `1e999`), integers longer than 4300 digits, lone surrogates (e.g. `"\ud800"`) and bodies that aren't valid UTF-8 now get `400 Invalid JSON in request body`
  - Streaming requests with these values used to answer 200 with an error event and non-streaming ones 500; nothing was sent upstream in either case
  - The warning log names the problem without echoing the request body
