---
category: Fixes
---

**Turning usage telemetry off or on at runtime takes effect without a restart**: the sender re-reads the setting before every send and before the shutdown flush
  - `PUT /api/admin/telemetry` and the `usage_telemetry` field on the config dashboard used to only update the database; the gateway kept sending until restarted
  - Usage counted while telemetry is off is dropped, never sent after it's turned back on
  - `PUT /api/admin/telemetry` also updates the dashboard value, so the two never disagree; it answers 409 only when `USAGE_TELEMETRY` comes from the environment or a CLI flag, and `GET` reports `env_override` the same way (a dashboard value used to count as an env override)
  - If the telemetry settings can't be read from the database, nothing is sent
