-- ABOUTME: No-op counterpart to sqlite/026_backfill_sqlite_row_ids.sql, kept for migration-prefix parity.
-- ABOUTME: Postgres ids are UUIDs with a default and search is an index on conversation_events, so nothing to repair.
SELECT 1;
