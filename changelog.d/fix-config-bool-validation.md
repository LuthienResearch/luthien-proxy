---
category: Fixes
---

**On/off config settings reject values that aren't true or false**: the admin config API now answers 422 for a JSON number, object or list sent to a boolean setting instead of quietly storing `false` (or `true` for most numbers); `true`/`false` and the strings true/false/yes/no/1/0 still work
