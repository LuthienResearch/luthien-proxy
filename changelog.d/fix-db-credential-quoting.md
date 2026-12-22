---
category: Fixes
---

**Docker images handle database credentials with special characters**: the gateway image's migrations now read `DATABASE_URL` the same way the gateway does (percent-decoded user, password and database, IPv6 hosts, and the `sslmode`/`sslrootcert`/`sslcert`/`sslkey`/`sslcrl`/TLS-version parameters), so a password like `p%40ss` or a `?sslmode=verify-full` URL no longer breaks the migration step. The standalone image creates its role and database with quoted psql variables and percent-encodes them into its `DATABASE_URL`, so `POSTGRES_PASSWORD`, `POSTGRES_USER` and `POSTGRES_DB` values with `$`, quotes or other special characters work, and the password is no longer passed on a command line.
