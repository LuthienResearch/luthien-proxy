---
category: Fixes
---

**SimpleLLM stops tool-judge calls when a stream ends early**: the pipeline now calls `on_anthropic_streaming_policy_complete` however a streaming response ends (completion, upstream error, cancellation), and SimpleLLM uses it to cancel tool judges that were still running
  - Before, judge calls (including retries and `claude -p` subprocesses) kept running with nobody waiting for the result; judges billed to the user's credentials were charged for them
  - A failing cleanup hook is logged and doesn't change the response
