---
category: Fixes
---

**Dependencies with known vulnerabilities upgraded**: `uv.lock` (used by the Docker images and CI) and the CLI's lock now resolve to versions with no known advisories
  - Runtime: aiohttp 3.14.5, starlette 1.10.0 (with fastapi 0.165.0), python-multipart 0.0.34, cryptography 50.0.2, urllib3 2.8.0, anyio 4.16.0, idna 3.20, requests 2.34.2, protobuf 6.33.6, python-dotenv 1.2.4, opentelemetry 1.45.2
  - Only releases published at least a week before locking were picked
  - Lower bounds in `pyproject.toml` raised to fixed versions (aiohttp, cryptography, python-multipart, opentelemetry-api, fastapi) and `starlette` declared directly, so an install without the lock can't pick a vulnerable version
  - Starlette 1.x ignores an invalid `Host` header and uses the server address instead
