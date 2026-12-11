---
category: Chores & Docs
---

**Tests run Starlette's TestClient on httpx2**: `httpx2` added to the dev dependencies, as Starlette 1.x asks for its TestClient (using it with `httpx` is deprecated), and Starlette deprecation warnings now fail the test run
