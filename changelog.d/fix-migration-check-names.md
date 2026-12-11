---
category: Chores & Docs
---

**Migration safety check handles unusual file names**: modified or renamed migration files whose names contain spaces, non-ASCII or special characters are now reported instead of skipped
  - Existing migrations that are deleted, replaced by a symlink or renamed out of `migrations/` are reported too; a file renamed into `migrations/` counts as a new migration
  - File names are shown with anything outside letters, digits, `.`, `_`, `/`, `-` and space replaced by `?`, so a name can't break the bot comment or mention anyone
  - The check fails if `git diff` fails instead of passing without looking
