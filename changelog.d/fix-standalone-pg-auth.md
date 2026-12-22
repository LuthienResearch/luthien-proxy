---
category: Fixes
---

**Standalone image's PostgreSQL checks passwords**: connections over 127.0.0.1/::1 now use `scram-sha-256` and socket connections use `peer`, instead of initdb's default `trust`. Existing data volumes get their `trust` lines switched on the next start, and the role's password is set to `POSTGRES_PASSWORD` on every start, so a volume created with a different password keeps working.
