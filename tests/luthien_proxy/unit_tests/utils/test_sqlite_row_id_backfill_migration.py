"""Tests for SQLite migration 026: backfill NULL row ids and rebuild the search index."""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

import pytest

from luthien_proxy.utils.db import DatabasePool
from luthien_proxy.utils.migration_check import _apply_sqlite_migrations, _find_sqlite_migrations_dir

MIGRATION_026 = "026_backfill_sqlite_row_ids.sql"


@pytest.fixture
async def legacy_pool(tmp_path: Path):
    """A SQLite database migrated up to 025 and filled the way old code wrote it (NULL ids)."""
    bundled = _find_sqlite_migrations_dir()
    assert bundled is not None
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for sql_file in sorted(bundled.glob("*.sql")):
        if sql_file.name != MIGRATION_026:
            shutil.copy(sql_file, migrations)

    pool = DatabasePool(f"sqlite:///{tmp_path / 'legacy.db'}")
    await _apply_sqlite_migrations(pool, migrations)
    async with pool.connection() as conn:
        for call_id, text in (("kept", "keptsecret words"), ("gone", "deletedsecret words")):
            await conn.execute(
                "INSERT INTO conversation_calls (call_id, session_id) VALUES ($1, $2)", call_id, f"s-{call_id}"
            )
            payload = {"final_request": {"messages": [{"role": "user", "content": text}]}}
            await conn.execute(
                "INSERT INTO conversation_events (call_id, event_type, payload, session_id)"
                " VALUES ($1, 'transaction.request_recorded', $2, $3)",
                call_id,
                json.dumps(payload),
                f"s-{call_id}",
            )
        await conn.execute("DELETE FROM conversation_calls WHERE call_id = 'gone'")
        await conn.execute(
            "INSERT INTO request_logs (transaction_id, direction, started_at) VALUES ('t1', 'inbound', '2026-01-01')"
        )
    shutil.copy(bundled / MIGRATION_026, migrations)
    try:
        yield pool, migrations
    finally:
        await pool.close()


async def _search(pool: DatabasePool, term: str) -> list[str]:
    async with pool.connection() as conn:
        rows = await conn.fetch(
            "SELECT session_id FROM conversation_events_fts WHERE conversation_events_fts MATCH $1", term
        )
    return [row["session_id"] for row in rows]


class TestRowIdBackfillMigration:
    @pytest.mark.asyncio
    async def test_legacy_database_has_the_bug(self, legacy_pool):
        """Control: before 026, the deleted conversation's text is still searchable."""
        pool, _ = legacy_pool

        assert await _search(pool, "deletedsecret") == ["s-gone"]

    @pytest.mark.asyncio
    async def test_backfills_event_and_request_log_ids(self, legacy_pool):
        pool, migrations = legacy_pool

        await _apply_sqlite_migrations(pool, migrations)

        async with pool.connection() as conn:
            event_ids = [row["id"] for row in await conn.fetch("SELECT id FROM conversation_events")]
            log_ids = [row["id"] for row in await conn.fetch("SELECT id FROM request_logs")]
        assert len(event_ids) == 1 and len(log_ids) == 1
        assert all(uuid.UUID(i).version == 4 for i in event_ids + log_ids)

    @pytest.mark.asyncio
    async def test_rebuilds_search_from_live_events_only(self, legacy_pool):
        pool, migrations = legacy_pool

        await _apply_sqlite_migrations(pool, migrations)

        assert await _search(pool, "deletedsecret") == []
        assert await _search(pool, "keptsecret") == ["s-kept"]
        async with pool.connection() as conn:
            linked = await conn.fetchval(
                "SELECT COUNT(*) FROM conversation_events_fts f JOIN conversation_events e ON e.id = f.event_id"
            )
            total = await conn.fetchval("SELECT COUNT(*) FROM conversation_events_fts")
            content_rows = await conn.fetch("SELECT * FROM conversation_events_fts_content")
            index_blocks = [row["block"] for row in await conn.fetch("SELECT block FROM conversation_events_fts_data")]
        assert linked == total == 1
        assert not any("deletedsecret" in str(dict(row)) for row in content_rows)
        assert not any(isinstance(block, bytes) and b"deletedsecret" in block for block in index_blocks)

    @pytest.mark.asyncio
    async def test_deleting_a_backfilled_event_now_removes_its_search_row(self, legacy_pool):
        pool, migrations = legacy_pool
        await _apply_sqlite_migrations(pool, migrations)

        async with pool.connection() as conn:
            await conn.execute("DELETE FROM conversation_calls WHERE call_id = 'kept'")

        assert await _search(pool, "keptsecret") == []

    @pytest.mark.asyncio
    async def test_running_the_script_again_changes_nothing(self, legacy_pool):
        """The runner re-runs a file that failed midway, so every step must be safe to repeat."""
        pool, migrations = legacy_pool
        await _apply_sqlite_migrations(pool, migrations)
        async with pool.connection() as conn:
            before = [dict(r) for r in await conn.fetch("SELECT id, call_id FROM conversation_events")]

            await conn.executescript((migrations / MIGRATION_026).read_text())

            after = [dict(r) for r in await conn.fetch("SELECT id, call_id FROM conversation_events")]
        assert after == before
        assert await _search(pool, "keptsecret") == ["s-kept"]
