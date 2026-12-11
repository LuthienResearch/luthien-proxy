---
category: Chores & Docs
---

**The Claude workflow skips @claude mentions from outside the project**: `claude.yml` now only starts when whoever wrote the comment, review or issue is an owner, member or collaborator of the repository, so outsiders' mentions no longer start a job that holds the Claude token; the action's own write-access check still applies on top
