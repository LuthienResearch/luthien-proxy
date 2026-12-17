---
category: Fixes
---

**Migrations stop waiting for a database they can't reach**: `run-migrations.sh` gives up after 60 seconds (at once for invalid connection settings such as an unknown `sslmode`) and exits 1 with the real connection error, e.g. a refused port, an unknown host or `server does not support SSL`, instead of printing "Waiting for database..." forever
