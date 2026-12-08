---
category: Fixes
---

**Validation errors from custom validators answer 422 again instead of 500**: outside `/v1`, a request rejected by a validator that raises `ValueError` (e.g. an inference provider `config` over 64 KiB) crashed while building the 422 body, and `POST /api/admin/policy/set` crashed instead of returning the policy's validation errors
  - `policy/set` validation errors no longer echo the submitted config back, which also kept deeply nested configs from returning a 500
