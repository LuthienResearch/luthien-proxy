"""Record HTTP-level request/response data for debugging.

The RequestLogRecorder captures inbound and outbound HTTP details at
pipeline boundaries. Each proxy call produces two log rows:

  - **inbound**: client → proxy request, plus proxy → client response
  - **outbound**: proxy → backend request, plus backend → proxy response

All writes are fire-and-forget background tasks so they never block
the request path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from luthien_proxy.request_log.sanitize import sanitize_headers
from luthien_proxy.utils.db import DatabasePool, DatabaseWriteError
from luthien_proxy.utils.jsonb import sanitize_for_jsonb

logger = logging.getLogger(__name__)

# Bodies larger than this are replaced with a truncation notice
MAX_BODY_BYTES = 1_048_576  # 1 MB

_UNSTORABLE_TEXT = re.compile("[\x00\ud800-\udfff]")
_REPLACEMENT_CHARACTER = "\ufffd"


def _storable_text(value: str | None) -> str | None:
    """Replace NUL characters and lone surrogates, which Postgres text columns reject."""
    if value is None:
        return None
    return _UNSTORABLE_TEXT.sub(_REPLACEMENT_CHARACTER, value)


def _log_task_exception(task: asyncio.Task[None]) -> None:
    """Surface exceptions from fire-and-forget background tasks."""
    if not task.cancelled() and task.exception() is not None:
        logger.error("Background request log write failed", exc_info=task.exception())


@dataclass
class _PendingLog:
    """Accumulates data for a single log row before it's written to DB."""

    direction: str
    transaction_id: str
    session_id: str | None = None
    user_id: str | None = None
    http_method: str | None = None
    url: str | None = None
    request_headers: dict[str, str] | None = None
    request_body: dict[str, Any] | None = None
    response_status: int | None = None
    response_headers: dict[str, str] | None = None
    response_body: dict[str, Any] | None = None
    started_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    duration_ms: float | None = None
    model: str | None = None
    is_streaming: bool = False
    endpoint: str | None = None
    error: str | None = None


async def _insert_log_row(
    conn: object,
    pending: _PendingLog,
    serialize_body: Callable[[dict[str, Any] | None], str | None],
) -> None:
    """Insert one request_logs row via the DB-agnostic connection interface.

    Raises DatabaseWriteError on any failure so callers don't need to know
    which driver (asyncpg, aiosqlite, etc.) is in use.

    The SQL avoids the CASE WHEN $N ... $N pattern (duplicate positional
    parameters) that breaks SQLite's ? placeholders. A None completed_at
    becomes NULL via to_timestamp(NULL) on both Postgres and SQLite.
    """
    try:
        await conn.execute(  # type: ignore[union-attr]
            """
            INSERT INTO request_logs (
                id, transaction_id, session_id, user_id, direction,
                http_method, url, request_headers, request_body,
                response_status, response_headers, response_body,
                started_at, completed_at, duration_ms,
                model, is_streaming, endpoint, error
            ) VALUES (
                $1, $2, $3, $4, $5,
                $6, $7, $8::jsonb, $9::jsonb,
                $10, $11::jsonb, $12::jsonb,
                to_timestamp($13), to_timestamp($14), $15,
                $16, $17, $18, $19
            )
            """,
            str(uuid.uuid4()),
            pending.transaction_id,
            _storable_text(pending.session_id),
            _storable_text(pending.user_id),
            pending.direction,
            _storable_text(pending.http_method),
            _storable_text(pending.url),
            json.dumps(sanitize_for_jsonb(pending.request_headers)) if pending.request_headers else None,
            serialize_body(pending.request_body),
            pending.response_status,
            json.dumps(sanitize_for_jsonb(pending.response_headers)) if pending.response_headers else None,
            serialize_body(pending.response_body),
            pending.started_at,
            pending.completed_at,
            pending.duration_ms,
            _storable_text(pending.model),
            pending.is_streaming,
            _storable_text(pending.endpoint),
            _storable_text(pending.error),
        )
    except Exception as exc:
        raise DatabaseWriteError(
            f"Failed to insert request_log row (direction={pending.direction!r}, "
            f"transaction_id={pending.transaction_id!r}): {exc}",
            cause=exc,
        ) from exc


class RequestLogRecorder:
    """Captures HTTP-level request/response data and writes it to the database.

    Create one instance per proxy call (per transaction_id). Call methods
    at pipeline boundaries to accumulate data, then call ``flush()`` to
    write both rows to the database.

    When ``ENABLE_REQUEST_LOGGING`` is False, the ``create()`` classmethod
    returns a ``NoOpRequestLogRecorder`` instead.
    """

    dropped_writes: int = 0

    def __init__(self, db_pool: DatabasePool, transaction_id: str) -> None:  # noqa: D107
        self._db_pool = db_pool
        self._transaction_id = transaction_id
        self._inbound = _PendingLog(direction="inbound", transaction_id=transaction_id)
        self._outbound = _PendingLog(direction="outbound", transaction_id=transaction_id)
        self._outbound_requested = False

    # -- Inbound (client ↔ proxy) ------------------------------------------

    def record_inbound_request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        session_id: str | None = None,
        user_id: str | None = None,
        model: str | None = None,
        is_streaming: bool = False,
        endpoint: str | None = None,
    ) -> None:
        """Capture the incoming client request."""
        self._inbound.http_method = method
        self._inbound.url = url
        self._inbound.request_headers = sanitize_headers(headers)
        self._inbound.request_body = body
        self._inbound.session_id = session_id
        self._inbound.user_id = user_id
        self._inbound.model = model
        self._inbound.is_streaming = is_streaming
        self._inbound.endpoint = endpoint

    def record_inbound_response(
        self,
        *,
        status: int,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        error: str | None = None,
    ) -> None:
        """Capture the response sent back to the client."""
        self._inbound.response_status = status
        self._inbound.response_body = body
        self._inbound.error = error
        if headers:
            self._inbound.response_headers = sanitize_headers(headers)
        self._inbound.completed_at = time.time()
        self._inbound.duration_ms = (self._inbound.completed_at - self._inbound.started_at) * 1000

    # -- Outbound (proxy ↔ backend) ----------------------------------------

    def record_outbound_request(
        self,
        *,
        body: dict[str, Any],
        method: str = "POST",
        url: str | None = None,
        model: str | None = None,
        is_streaming: bool = False,
        endpoint: str | None = None,
    ) -> None:
        """Capture the request sent to the backend LLM."""
        self._outbound_requested = True
        self._outbound.http_method = method
        self._outbound.url = url
        self._outbound.request_body = body
        self._outbound.session_id = self._inbound.session_id
        self._outbound.user_id = self._inbound.user_id
        self._outbound.model = model
        self._outbound.is_streaming = is_streaming
        self._outbound.endpoint = endpoint
        self._outbound.started_at = time.time()

    def record_outbound_response(
        self,
        *,
        body: dict[str, Any] | None = None,
        status: int = 200,
        error: str | None = None,
    ) -> None:
        """Capture the response received from the backend LLM."""
        self._outbound.response_status = status
        self._outbound.response_body = body
        self._outbound.error = error
        self._outbound.completed_at = time.time()
        self._outbound.duration_ms = (self._outbound.completed_at - self._outbound.started_at) * 1000

    # -- Flush to DB -------------------------------------------------------

    def flush(self) -> None:
        """Write both log rows to the database as a background task.

        Safe to call at the end of the pipeline — won't block the response.
        """
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._write_logs())
            task.add_done_callback(_log_task_exception)
        except RuntimeError:
            logger.debug("No running event loop; skipping request log flush")

    @staticmethod
    def _serialize_body(body: dict[str, Any] | None) -> str | None:
        """JSON-serialize a body dict, truncating if it exceeds MAX_BODY_BYTES."""
        if body is None:
            return None
        serialized = json.dumps(sanitize_for_jsonb(body))
        if len(serialized) > MAX_BODY_BYTES:
            return json.dumps({"_truncated": True, "_original_size_bytes": len(serialized)})
        return serialized

    async def _write_logs(self) -> None:
        """Insert the inbound row, and the outbound row if a request was sent upstream."""
        pending_logs = (self._inbound, self._outbound) if self._outbound_requested else (self._inbound,)
        failed_pending: _PendingLog | None = None
        try:
            async with self._db_pool.connection() as conn:
                for pending in pending_logs:
                    failed_pending = pending
                    await _insert_log_row(conn, pending, self._serialize_body)
        except DatabaseWriteError as exc:
            RequestLogRecorder.dropped_writes += 1
            logger.warning(
                "Failed to write request logs (call_id=%s, session_id=%s, direction=%s; %d total dropped): %s",
                self._transaction_id,
                failed_pending.session_id if failed_pending else None,
                failed_pending.direction if failed_pending else "connection",
                RequestLogRecorder.dropped_writes,
                exc.cause,
            )


class NoOpRequestLogRecorder(RequestLogRecorder):
    """Drop-in replacement that does nothing — used when logging is disabled.

    All methods are intentional no-ops.
    """

    def __init__(self) -> None:  # noqa: D107
        pass

    def record_inbound_request(  # noqa: D102, ARG002
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        session_id: str | None = None,
        user_id: str | None = None,
        model: str | None = None,
        is_streaming: bool = False,
        endpoint: str | None = None,
    ) -> None:
        pass

    def record_inbound_response(  # noqa: D102, ARG002
        self,
        *,
        status: int,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        error: str | None = None,
    ) -> None:
        pass

    def record_outbound_request(  # noqa: D102, ARG002
        self,
        *,
        body: dict[str, Any],
        method: str = "POST",
        url: str | None = None,
        model: str | None = None,
        is_streaming: bool = False,
        endpoint: str | None = None,
    ) -> None:
        pass

    def record_outbound_response(  # noqa: D102, ARG002
        self,
        *,
        body: dict[str, Any] | None = None,
        status: int = 200,
        error: str | None = None,
    ) -> None:
        pass

    def flush(self) -> None:  # noqa: D102
        pass


def create_recorder(
    db_pool: DatabasePool | None,
    transaction_id: str,
    enabled: bool,
) -> RequestLogRecorder:
    """Factory that always returns a recorder — real or no-op based on config.

    Callers never need to null-check the return value.
    """
    if not enabled or db_pool is None:
        return NoOpRequestLogRecorder()
    return RequestLogRecorder(db_pool=db_pool, transaction_id=transaction_id)


__all__ = ["RequestLogRecorder", "NoOpRequestLogRecorder", "create_recorder"]
