---
category: Fixes
---

**A malformed `~/.luthien/config.toml` no longer crashes the CLI**: every command now exits with one line naming the file and the problem (invalid TOML with its line and column, not UTF-8, unreadable, or a value of the wrong type) instead of a traceback, and never prints the file's contents. `luthien onboard` and `luthien hackathon` offer to move the broken file to `config.toml.broken-<time>` and start fresh (`-y` does it without asking); an existing backup is never overwritten. `luthien hackathon` now reads the config before it clones or starts anything, so a broken file no longer leaves a gateway running behind a crash.
