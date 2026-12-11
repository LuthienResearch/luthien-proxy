"""Verify history recording recovers after a failed write on the shared SQLite connection."""

import sqlite3

import pytest

from luthien_proxy.observability.emitter import EventEmitter
from luthien_proxy.utils.db import DatabasePool
from luthien_proxy.utils.migration_check import check_migrations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("value,error", [(1, sqlite3.IntegrityError), (2**64, OverflowError)])
async def test_history_events_persist_after_failed_standalone_write(value, error):
    db = DatabasePool("sqlite://:memory:")
    try:
        await check_migrations(db)
        pool = await db.get_pool()
        await pool.execute("CREATE TABLE write_failure (id INTEGER PRIMARY KEY)")
        await pool.execute("INSERT INTO write_failure VALUES (1)")
        with pytest.raises(error):
            await pool.execute("INSERT INTO write_failure VALUES ($1)", value)

        emitter = EventEmitter(db_pool=db, stdout_enabled=False)
        dropped_before = EventEmitter.dropped_db_writes
        for call_id in ("recovered-call-1", "recovered-call-2"):
            await emitter.emit(
                call_id,
                "transaction.request_recorded",
                {
                    "session_id": "recovered-session",
                    "final_model": "test-model",
                    "final_request": {
                        "max_tokens": 100,
                        "messages": [{"role": "user", "content": "Record this request."}],
                    },
                },
            )

        events = await pool.fetch("SELECT call_id FROM conversation_events ORDER BY call_id")
        assert [event["call_id"] for event in events] == ["recovered-call-1", "recovered-call-2"]
        summary = await pool.fetchrow("SELECT session_id, call_count FROM session_summaries")
        assert summary is not None
        assert summary["session_id"] == "recovered-session"
        assert summary["call_count"] == 2
        assert EventEmitter.dropped_db_writes == dropped_before
    finally:
        await db.close()
