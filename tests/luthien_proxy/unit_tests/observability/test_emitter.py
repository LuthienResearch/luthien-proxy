"""Tests for event emitter and safe serialization."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
from opentelemetry.sdk.trace import TracerProvider
from pydantic import BaseModel

from luthien_proxy.observability.emitter import (
    EventEmitter,
    NullEventEmitter,
    _safe_serialize,
)


def _add_transaction_cm(mock_conn: AsyncMock) -> AsyncMock:
    """Give a mocked connection a working ``transaction()`` async CM.

    ``_write_db`` now wraps its writes in ``async with conn.transaction():``; a
    bare AsyncMock returns a non-context-manager, so mock-based tests must opt in
    to a real no-op CM. Returns the same mock for chaining.
    """

    @asynccontextmanager
    async def _txn() -> Any:
        yield

    mock_conn.transaction = _txn
    return mock_conn


class TestSafeSerialize:
    """Tests for _safe_serialize function."""

    def test_primitives_pass_through(self) -> None:
        """Primitive JSON types should pass through unchanged."""
        assert _safe_serialize(None) is None
        assert _safe_serialize(True) is True
        assert _safe_serialize(False) is False
        assert _safe_serialize(42) == 42
        assert _safe_serialize(3.14) == 3.14
        assert _safe_serialize("hello") == "hello"

    def test_datetime_converted_to_iso(self) -> None:
        """Datetime objects should be converted to ISO format strings."""
        dt = datetime(2024, 1, 15, 10, 30, 0, tzinfo=UTC)
        result = _safe_serialize(dt)
        assert result == "2024-01-15T10:30:00+00:00"

    def test_bytes_converted_to_base64(self) -> None:
        """Bytes should be converted to base64 with prefix."""
        data = b"hello world"
        result = _safe_serialize(data)
        assert result == "b64:aGVsbG8gd29ybGQ="

    def test_dict_recursively_serialized(self) -> None:
        """Dicts should be recursively serialized."""
        data = {
            "string": "value",
            "number": 42,
            "nested": {"datetime": datetime(2024, 1, 15, tzinfo=UTC)},
        }
        result = _safe_serialize(data)
        assert result == {
            "string": "value",
            "number": 42,
            "nested": {"datetime": "2024-01-15T00:00:00+00:00"},
        }

    def test_dict_non_string_keys_converted(self) -> None:
        """Non-string dict keys should be converted to strings."""
        data = {1: "one", 2: "two"}
        result = _safe_serialize(data)
        assert result == {"1": "one", "2": "two"}

    def test_list_recursively_serialized(self) -> None:
        """Lists should be recursively serialized."""
        data = [1, "two", datetime(2024, 1, 15, tzinfo=UTC)]
        result = _safe_serialize(data)
        assert result == [1, "two", "2024-01-15T00:00:00+00:00"]

    def test_tuple_converted_to_list(self) -> None:
        """Tuples should be converted to lists."""
        data = (1, 2, 3)
        result = _safe_serialize(data)
        assert result == [1, 2, 3]

    def test_set_converted_to_sorted_list(self) -> None:
        """Sets should be converted to sorted lists."""
        data = {"c", "a", "b"}
        result = _safe_serialize(data)
        assert result == ["a", "b", "c"]

    def test_pydantic_model_serialized(self) -> None:
        """Pydantic models should be serialized via model_dump."""

        class SampleModel(BaseModel):
            name: str
            value: int

        model = SampleModel(name="test", value=42)
        result = _safe_serialize(model)
        assert result == {"name": "test", "value": 42}

    def test_object_with_dict_serialized(self) -> None:
        """Objects with __dict__ should be serialized via their dict."""

        class CustomObject:
            def __init__(self) -> None:
                self.field1 = "value1"
                self.field2 = 123

        obj = CustomObject()
        result = _safe_serialize(obj)
        assert result == {"field1": "value1", "field2": 123}

    def test_unserializable_converted_to_string(self) -> None:
        """Unserializable objects should fall back to string representation."""

        class Unserializable:
            def __str__(self) -> str:
                return "<Unserializable object>"

            # Remove __dict__ to test the fallback
            __slots__ = ()

        obj = Unserializable()
        result = _safe_serialize(obj)
        assert result == "<Unserializable object>"

    def test_result_is_json_serializable(self) -> None:
        """The output should always be JSON-serializable."""
        complex_data: dict[str, Any] = {
            "datetime": datetime(2024, 1, 15, tzinfo=UTC),
            "bytes": b"binary data",
            "set": {1, 2, 3},
            "nested": {
                "tuple": (1, 2),
                "list": [datetime(2024, 1, 1, tzinfo=UTC)],
            },
        }
        result = _safe_serialize(complex_data)
        # This should not raise
        json_str = json.dumps(result)
        assert isinstance(json_str, str)

    def test_nul_characters_are_sanitized_for_jsonb(self) -> None:
        """NUL characters must not survive the shared JSON-safe serialization path."""
        result = _safe_serialize({"content": "before\x00after"})

        assert result == {
            "content": "before�after",
            "_sanitized": {"nul_replaced": 1},
        }


class TestNullEventEmitter:
    """Tests for NullEventEmitter."""

    def test_record_is_noop(self) -> None:
        """record() should silently discard events."""
        emitter = NullEventEmitter()
        # Should not raise
        emitter.record("tx-123", "test.event", {"key": "value"})


class TestEventEmitter:
    """Tests for EventEmitter."""

    @pytest.mark.asyncio
    async def test_emit_serializes_data(self) -> None:
        """emit() should serialize data before passing to sinks."""
        emitter = EventEmitter(stdout_enabled=False)

        # Patch _write_stdout to capture what's passed
        with patch.object(emitter, "_write_stdout", new_callable=AsyncMock) as mock:
            emitter._stdout_enabled = True
            await emitter.emit(
                "tx-123",
                "test.event",
                {"datetime": datetime(2024, 1, 15, tzinfo=UTC)},
            )

            mock.assert_called_once()
            call_args = mock.call_args
            data = call_args[0][2]  # Third positional arg is data
            assert data == {"datetime": "2024-01-15T00:00:00+00:00"}

    @pytest.mark.asyncio
    async def test_emit_handles_non_serializable_data(self) -> None:
        """emit() should handle non-JSON-serializable data gracefully."""
        emitter = EventEmitter(stdout_enabled=False)

        class CustomClass:
            __slots__ = ()

            def __str__(self) -> str:
                return "<CustomClass>"

        with patch.object(emitter, "_write_stdout", new_callable=AsyncMock) as mock:
            emitter._stdout_enabled = True
            await emitter.emit(
                "tx-123",
                "test.event",
                {"custom": CustomClass()},
            )

            mock.assert_called_once()
            data = mock.call_args[0][2]
            assert data == {"custom": "<CustomClass>"}

    @pytest.mark.asyncio
    async def test_record_creates_background_task(self) -> None:
        """record() should create a background task for emit()."""
        emitter = EventEmitter(stdout_enabled=False)

        with patch.object(emitter, "emit", new_callable=AsyncMock) as mock_emit:
            emitter.record("tx-123", "test.event", {"key": "value"})

            # Give the background task a chance to run
            await asyncio.sleep(0)

            mock_emit.assert_called_once_with("tx-123", "test.event", {"key": "value"})

    @pytest.mark.asyncio
    async def test_emit_writes_to_db_sink(self) -> None:
        """emit() should write events to the database when db_pool is provided.

        Regression test: TYPE_CHECKING imports previously caused NameError in
        _write_db because cast(DatabasePool, ...) evaluated DatabasePool at
        runtime, but it was only imported under TYPE_CHECKING.
        """
        mock_conn = _add_transaction_cm(AsyncMock())

        @asynccontextmanager
        async def fake_connection():
            yield mock_conn

        mock_pool = AsyncMock()
        mock_pool.connection = fake_connection

        emitter = EventEmitter(db_pool=mock_pool, stdout_enabled=False)
        await emitter.emit("tx-123", "test.event", {"key": "value"})

        # DB sink should have been called (INSERT into conversation_calls + events)
        assert mock_conn.execute.call_count == 2

    @pytest.mark.asyncio
    async def test_emit_writes_to_event_publisher_sink(self) -> None:
        """emit() should publish events when event_publisher is provided."""
        mock_publisher = AsyncMock()

        emitter = EventEmitter(event_publisher=mock_publisher, stdout_enabled=False)
        await emitter.emit("tx-123", "test.event", {"key": "value"})

        mock_publisher.publish_event.assert_called_once_with(
            call_id="tx-123",
            event_type="test.event",
            data={"key": "value"},
        )

    @pytest.mark.asyncio
    async def test_write_db_increments_dropped_counter_on_db_error(self) -> None:
        """_write_db() increments dropped_db_writes on asyncpg errors."""
        mock_conn = _add_transaction_cm(AsyncMock())
        mock_conn.execute = AsyncMock(side_effect=asyncpg.PostgresError("connection lost"))

        @asynccontextmanager
        async def fake_connection():
            yield mock_conn

        mock_pool = AsyncMock()
        mock_pool.connection = fake_connection

        emitter = EventEmitter(db_pool=mock_pool, stdout_enabled=False)

        before = EventEmitter.dropped_db_writes
        with patch("luthien_proxy.observability.emitter.logger") as mock_logger:
            await emitter.emit("tx-123", "test.event", {"session_id": "sess-123"})

        log_args = mock_logger.warning.call_args[0]
        assert "call_id=%s, session_id=%s, event_type=%s" in log_args[0]
        assert log_args[1:4] == ("tx-123", "sess-123", "test.event")
        assert EventEmitter.dropped_db_writes == before + 1

    @pytest.mark.asyncio
    async def test_write_db_increments_dropped_counter_on_os_error(self) -> None:
        """_write_db() increments dropped_db_writes on OSError."""
        mock_conn = _add_transaction_cm(AsyncMock())
        mock_conn.execute = AsyncMock(side_effect=OSError("connection refused"))

        @asynccontextmanager
        async def fake_connection():
            yield mock_conn

        mock_pool = AsyncMock()
        mock_pool.connection = fake_connection

        emitter = EventEmitter(db_pool=mock_pool, stdout_enabled=False)

        before = EventEmitter.dropped_db_writes
        await emitter.emit("tx-123", "test.event", {"key": "value"})
        assert EventEmitter.dropped_db_writes == before + 1

    @pytest.mark.asyncio
    async def test_write_db_does_not_catch_unrelated_exceptions(self) -> None:
        """_write_db() propagates non-DB exceptions."""
        mock_conn = _add_transaction_cm(AsyncMock())
        mock_conn.execute = AsyncMock(side_effect=ValueError("unexpected"))

        @asynccontextmanager
        async def fake_connection():
            yield mock_conn

        mock_pool = AsyncMock()
        mock_pool.connection = fake_connection

        emitter = EventEmitter(db_pool=mock_pool, stdout_enabled=False)

        # asyncio.gather with return_exceptions=True wraps exceptions,
        # so we check that the ValueError is returned (not swallowed)
        results = await asyncio.gather(
            emitter._write_db("tx-123", "test.event", {"key": "value"}, datetime.now(UTC)),
            return_exceptions=True,
        )
        assert any(isinstance(r, ValueError) for r in results)


class TestWriteDbAtomicity:
    """The three _write_db statements must commit (or roll back) as one unit."""

    @pytest.fixture
    async def pool(self):
        from luthien_proxy.utils.db import DatabasePool
        from luthien_proxy.utils.migration_check import check_migrations

        p = DatabasePool("sqlite://:memory:")
        await check_migrations(p)
        try:
            yield p
        finally:
            await p.close()

    @pytest.mark.asyncio
    async def test_summary_failure_rolls_back_event_insert(self, pool) -> None:
        """If update_session_summary raises, the conversation_events row it would
        have accompanied must NOT remain committed — the whole write rolls back."""
        emitter = EventEmitter(db_pool=pool, stdout_enabled=False)
        data = {"session_id": "sess-1", "user_id": "u1", "payload": "x"}

        boom = RuntimeError("summary update blew up")
        with patch(
            "luthien_proxy.observability.emitter.update_session_summary",
            new_callable=AsyncMock,
            side_effect=boom,
        ):
            with pytest.raises(RuntimeError):
                await emitter._write_db("tx-1", "transaction.request_recorded", data, datetime.now(UTC))

        # The event insert (and the call upsert) must have been rolled back.
        async with pool.connection() as conn:
            events = await conn.fetch("SELECT * FROM conversation_events WHERE call_id = $1", "tx-1")
            calls = await conn.fetch("SELECT * FROM conversation_calls WHERE call_id = $1", "tx-1")
            summaries = await conn.fetch("SELECT * FROM session_summaries WHERE session_id = $1", "sess-1")
        assert events == []
        assert calls == []
        assert summaries == []

    @pytest.mark.asyncio
    async def test_happy_path_commits_all_three(self, pool) -> None:
        """When nothing fails, the event row and the summary row are both present."""
        emitter = EventEmitter(db_pool=pool, stdout_enabled=False)
        data = {
            "session_id": "sess-2",
            "user_id": "u2",
            "final_model": "claude-x",
            "final_request": {"messages": [{"role": "user", "content": "hi"}]},
        }
        await emitter._write_db("tx-2", "transaction.request_recorded", data, datetime.now(UTC))

        async with pool.connection() as conn:
            events = await conn.fetch("SELECT * FROM conversation_events WHERE call_id = $1", "tx-2")
            summaries = await conn.fetch("SELECT * FROM session_summaries WHERE session_id = $1", "sess-2")
        assert len(events) == 1
        assert len(summaries) == 1
        assert summaries[0]["event_count"] == 1

    @pytest.mark.asyncio
    async def test_writes_nul_payload_to_sqlite(self, pool) -> None:
        """A JSONB-bound event with NUL content stays queryable in SQLite storage."""
        emitter = EventEmitter(db_pool=pool, stdout_enabled=False)
        data = {
            "session_id": "sess-4",
            "tool\x00output": {"content": "before\x00after"},
        }

        await emitter._write_db("tx-4", "transaction.request_recorded", data, datetime.now(UTC))

        async with pool.connection() as conn:
            event = await conn.fetchrow("SELECT payload FROM conversation_events WHERE call_id = $1", "tx-4")
        assert event is not None
        payload_json = event["payload"]
        assert isinstance(payload_json, str)
        assert json.loads(payload_json) == {
            "session_id": "sess-4",
            "tool�output": {"content": "before�after"},
            "_sanitized": {"nul_replaced": 2},
        }

    @pytest.mark.asyncio
    async def test_sqlite_write_error_increments_dropped_counter(self, pool) -> None:
        """A SQLite-path failure must tick dropped_db_writes, not vanish.

        Regression guard: the _write_db except clause caught only asyncpg/OSError;
        a sqlite3.Error from the (new, SQL-heavy) session_summaries update would
        otherwise escape _write_db and be silently absorbed by emit()'s
        gather(return_exceptions=True), leaving the counter flat."""
        import sqlite3

        emitter = EventEmitter(db_pool=pool, stdout_enabled=False)
        data = {"session_id": "sess-3", "user_id": "u3", "payload": "x"}

        with patch(
            "luthien_proxy.observability.emitter.update_session_summary",
            new_callable=AsyncMock,
            side_effect=sqlite3.OperationalError("disk I/O error"),
        ):
            before = EventEmitter.dropped_db_writes
            # emit() is fire-and-forget; it must swallow the DB error, not raise.
            await emitter.emit("tx-3", "transaction.request_recorded", data)
            assert EventEmitter.dropped_db_writes == before + 1

        # And the failed write rolled back — no orphaned event row.
        async with pool.connection() as conn:
            events = await conn.fetch("SELECT * FROM conversation_events WHERE call_id = $1", "tx-3")
        assert events == []


class TestSpanEventAttributes:
    """The span event carries only what OTel attributes can hold (the sinks get everything).

    Spreading the whole JSON payload into ``add_event`` made the SDK log
    ``Invalid type dict|NoneType for attribute ...`` for every nested or None field of every
    event (~16.5k lines/day in production) and drop the field from the event anyway.
    Exercised through ``emit`` on a real SDK span, per this suite's convention.
    """

    @staticmethod
    async def _event_attributes_for(payload: dict[str, Any]) -> tuple[Any, list[str]]:
        """Emit ``payload`` inside a real SDK span; return (the span's one event, warnings)."""
        tracer = TracerProvider().get_tracer(__name__)
        emitter = EventEmitter(stdout_enabled=False)
        attribute_logger = logging.getLogger("opentelemetry.attributes")
        records: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = _Capture()
        attribute_logger.addHandler(handler)
        try:
            with tracer.start_as_current_span("test") as span:
                await emitter.emit("tx-123", "policy.request", payload)
        finally:
            attribute_logger.removeHandler(handler)
        events = list(getattr(span, "events", []))
        assert len(events) == 1
        return events[0], [r.getMessage() for r in records if "Invalid type" in r.getMessage()]

    @pytest.mark.asyncio
    async def test_emit_adds_a_clean_span_event(self) -> None:
        """No attribute warning, and the event holds exactly the scalar subset."""
        event, warnings = await self._event_attributes_for(
            {
                "user_id": None,
                "session_id": "sess-9",
                "original_request": {"model": "x", "messages": []},
                "chunks": 17,
                "flagged": True,
                "tags": ["a", "b"],
                "empty": [],
            }
        )
        assert warnings == []
        assert event.name == "policy.request"
        assert dict(event.attributes or {}) == {
            "transaction_id": "tx-123",
            "session_id": "sess-9",
            "chunks": 17,
            "flagged": True,
            "tags": ("a", "b"),
            "empty": (),
        }

    @pytest.mark.asyncio
    async def test_mixed_type_lists_are_left_to_the_sinks(self) -> None:
        """A bool/int mix is not a homogeneous OTel sequence; it is omitted, not warned about."""
        event, warnings = await self._event_attributes_for({"mixed": [True, 1], "rev": [1, True]})
        assert warnings == []
        assert dict(event.attributes or {}) == {"transaction_id": "tx-123"}

    @pytest.mark.asyncio
    async def test_none_inside_a_homogeneous_list_passes_as_the_sdk_allows(self) -> None:
        """The SDK skips None elements for typing and keeps them; so does the filter."""
        event, warnings = await self._event_attributes_for({"tags": ["a", None, "b"], "gaps": [None, None]})
        assert warnings == []
        assert dict(event.attributes or {}) == {
            "transaction_id": "tx-123",
            "tags": ("a", None, "b"),
            "gaps": (None, None),
        }


class TestEventIdsOnSqlite:
    """Events written on SQLite get an id, so the search index row can be removed with the event."""

    @pytest.fixture
    async def sqlite_pool(self):
        from luthien_proxy.utils.db import DatabasePool
        from luthien_proxy.utils.migration_check import check_migrations

        pool = DatabasePool("sqlite://:memory:")
        await check_migrations(pool)
        try:
            yield pool
        finally:
            await pool.close()

    async def _write_request(self, pool, call_id: str, text: str) -> None:
        payload = {
            "session_id": f"session-{call_id}",
            "final_request": {"messages": [{"role": "user", "content": text}]},
        }
        await EventEmitter(db_pool=pool, stdout_enabled=False)._write_db(
            call_id, "transaction.request_recorded", payload, datetime.now(UTC)
        )

    @pytest.mark.asyncio
    async def test_event_gets_a_uuid_and_its_search_row_points_at_it(self, sqlite_pool):
        import uuid

        await self._write_request(sqlite_pool, "c1", "findable words")

        async with sqlite_pool.connection() as conn:
            event_id = await conn.fetchval("SELECT id FROM conversation_events")
            search_event_id = await conn.fetchval("SELECT event_id FROM conversation_events_fts")
        assert uuid.UUID(str(event_id))
        assert search_event_id == event_id

    @pytest.mark.asyncio
    async def test_deleting_the_conversation_removes_its_text_from_search(self, sqlite_pool):
        await self._write_request(sqlite_pool, "gone", "deletedsecret words")
        await self._write_request(sqlite_pool, "kept", "keptsecret words")

        async with sqlite_pool.connection() as conn:
            await conn.execute("DELETE FROM conversation_calls WHERE call_id = $1", "gone")
            deleted_hits = await conn.fetch(
                "SELECT session_id FROM conversation_events_fts WHERE conversation_events_fts MATCH 'deletedsecret'"
            )
            kept_hits = await conn.fetch(
                "SELECT session_id FROM conversation_events_fts WHERE conversation_events_fts MATCH 'keptsecret'"
            )
        assert deleted_hits == []
        assert [row["session_id"] for row in kept_hits] == ["session-kept"]
