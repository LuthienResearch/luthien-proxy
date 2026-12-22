"""Unit tests for request_log route handlers.

Tests the HTTP layer: dependency injection, error handling, status codes.
Routes are tested by calling handler functions directly (not via TestClient)
since admin auth is injected as a Depends() parameter.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from luthien_proxy.auth import verify_admin_token
from luthien_proxy.dependencies import get_db_pool
from luthien_proxy.request_log.models import (
    RequestLogDetailResponse,
    RequestLogEntry,
    RequestLogListResponse,
)
from luthien_proxy.request_log.routes import get_transaction, list_logs, router
from luthien_proxy.utils.constants import SQL_BIGINT_MAX

AUTH_TOKEN = "test-admin-key"


def _make_entry(**overrides) -> RequestLogEntry:
    """Build a RequestLogEntry with sensible defaults."""
    defaults = {
        "id": "entry-1",
        "transaction_id": "txn-1",
        "direction": "inbound",
        "started_at": "2026-01-01T00:00:00",
    }
    defaults.update(overrides)
    return RequestLogEntry(**defaults)


class TestListLogs:
    """Tests for the list_logs route handler."""

    @pytest.mark.asyncio
    async def test_no_db_pool_returns_503(self):
        with pytest.raises(HTTPException) as exc_info:
            await list_logs(
                limit=50,
                offset=0,
                direction=None,
                endpoint=None,
                session_id=None,
                status=None,
                model=None,
                after=None,
                before=None,
                search=None,
                _=AUTH_TOKEN,
                db_pool=None,
            )

        assert exc_info.value.status_code == 503
        assert "not configured" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_successful_list(self):
        expected = RequestLogListResponse(
            logs=[_make_entry()],
            total=1,
            limit=50,
            offset=0,
        )

        mock_pool = MagicMock()
        with patch(
            "luthien_proxy.request_log.routes.list_request_logs",
            new_callable=AsyncMock,
            return_value=expected,
        ) as mock_service:
            result = await list_logs(
                limit=50,
                offset=0,
                direction=None,
                endpoint=None,
                session_id=None,
                user_id=None,
                status=None,
                model=None,
                after=None,
                before=None,
                search=None,
                _=AUTH_TOKEN,
                db_pool=mock_pool,
            )

        assert result == expected
        mock_service.assert_awaited_once_with(
            mock_pool,
            limit=50,
            offset=0,
            direction=None,
            endpoint=None,
            session_id=None,
            user_id=None,
            status=None,
            model=None,
            after=None,
            before=None,
            search=None,
        )

    @pytest.mark.asyncio
    async def test_filters_passed_through(self):
        expected = RequestLogListResponse(logs=[], total=0, limit=10, offset=5)

        mock_pool = MagicMock()
        with patch(
            "luthien_proxy.request_log.routes.list_request_logs",
            new_callable=AsyncMock,
            return_value=expected,
        ) as mock_service:
            result = await list_logs(
                limit=10,
                offset=5,
                direction="inbound",
                endpoint="/v1/messages",
                session_id="sess-1",
                user_id="user-2",
                status=200,
                model="gpt-4",
                after=datetime(2026, 1, 1),
                before=datetime(2026, 2, 1),
                search="hello",
                _=AUTH_TOKEN,
                db_pool=mock_pool,
            )

        assert result == expected
        mock_service.assert_awaited_once_with(
            mock_pool,
            limit=10,
            offset=5,
            direction="inbound",
            endpoint="/v1/messages",
            session_id="sess-1",
            user_id="user-2",
            status=200,
            model="gpt-4",
            after=datetime(2026, 1, 1),
            before=datetime(2026, 2, 1),
            search="hello",
        )

    @pytest.mark.asyncio
    async def test_database_error_returns_500_without_leaking_details(self):
        mock_pool = MagicMock()
        with patch(
            "luthien_proxy.request_log.routes.list_request_logs",
            new_callable=AsyncMock,
            side_effect=RuntimeError("connection lost to 10.0.0.5:5432"),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await list_logs(
                    limit=50,
                    offset=0,
                    direction=None,
                    endpoint=None,
                    session_id=None,
                    status=None,
                    model=None,
                    after=None,
                    before=None,
                    search=None,
                    _=AUTH_TOKEN,
                    db_pool=mock_pool,
                )

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Internal server error"
        assert "connection" not in exc_info.value.detail.lower()


class TestGetTransaction:
    """Tests for the get_transaction route handler."""

    @pytest.mark.asyncio
    async def test_no_db_pool_returns_503(self):
        with pytest.raises(HTTPException) as exc_info:
            await get_transaction("txn-1", _=AUTH_TOKEN, db_pool=None)

        assert exc_info.value.status_code == 503
        assert "not configured" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_successful_get(self):
        expected = RequestLogDetailResponse(
            transaction_id="txn-1",
            session_id="sess-1",
            inbound=_make_entry(direction="inbound"),
            outbound=_make_entry(id="entry-2", direction="outbound"),
        )

        mock_pool = MagicMock()
        with patch(
            "luthien_proxy.request_log.routes.get_transaction_logs",
            new_callable=AsyncMock,
            return_value=expected,
        ) as mock_service:
            result = await get_transaction("txn-1", _=AUTH_TOKEN, db_pool=mock_pool)

        assert result == expected
        mock_service.assert_awaited_once_with(mock_pool, "txn-1")

    @pytest.mark.asyncio
    async def test_not_found_returns_404(self):
        mock_pool = MagicMock()
        with patch(
            "luthien_proxy.request_log.routes.get_transaction_logs",
            new_callable=AsyncMock,
            side_effect=ValueError("No request logs found for transaction_id: txn-missing"),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_transaction("txn-missing", _=AUTH_TOKEN, db_pool=mock_pool)

        assert exc_info.value.status_code == 404
        assert "txn-missing" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_database_error_returns_500_without_leaking_details(self):
        mock_pool = MagicMock()
        with patch(
            "luthien_proxy.request_log.routes.get_transaction_logs",
            new_callable=AsyncMock,
            side_effect=RuntimeError("connection lost to 10.0.0.5:5432"),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_transaction("txn-1", _=AUTH_TOKEN, db_pool=mock_pool)

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == "Internal server error"
        assert "connection" not in exc_info.value.detail.lower()


class TestListLogsQueryValidation:
    """Query parameters are validated by FastAPI before the service runs."""

    @pytest.fixture
    def service(self):
        with patch(
            "luthien_proxy.request_log.routes.list_request_logs",
            new_callable=AsyncMock,
            return_value=RequestLogListResponse(logs=[], total=0, limit=50, offset=0),
        ) as mock_service:
            yield mock_service

    @pytest.fixture
    async def client(self, service):
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[verify_admin_token] = lambda: AUTH_TOKEN
        app.dependency_overrides[get_db_pool] = lambda: MagicMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "params",
        [
            pytest.param({"offset": str(SQL_BIGINT_MAX + 1)}, id="offset-over-bigint"),
            pytest.param({"offset": "99999999999999999999"}, id="offset-huge"),
            pytest.param({"status": "99"}, id="status-below-100"),
            pytest.param({"status": "600"}, id="status-above-599"),
            pytest.param({"status": "99999999999999999999"}, id="status-huge"),
            pytest.param({"after": "abc"}, id="after-text"),
            pytest.param({"before": "2026-13-01"}, id="before-month-13"),
            pytest.param({"after": "0001-01-01T00:00:00+14:00"}, id="after-before-year-1-in-utc"),
            pytest.param({"before": "9999-12-31T23:59:59-12:00"}, id="before-after-year-9999-in-utc"),
            pytest.param({"search": "\x00"}, id="search-nul"),
            pytest.param({"search": "tool\x00call"}, id="search-embedded-nul"),
            pytest.param({"endpoint": "/v1/messages\x00"}, id="endpoint-nul"),
            pytest.param({"session_id": "\x00sess"}, id="session-id-nul"),
            pytest.param({"user_id": "user\x00"}, id="user-id-nul"),
            pytest.param({"model": "claude\x00"}, id="model-nul"),
        ],
    )
    async def test_invalid_query_is_rejected_before_the_service_runs(self, client, service, params):
        response = await client.get("/request-logs", params=params)

        assert response.status_code == 422
        service.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_boundary_values_reach_the_service(self, client, service):
        response = await client.get(
            "/request-logs",
            params={
                "offset": str(SQL_BIGINT_MAX),
                "status": "599",
                "after": "2026-01-01T00:00:00",
                "before": "2026-02-01T00:00:00Z",
            },
        )

        assert response.status_code == 200
        kwargs = service.await_args.kwargs
        assert kwargs["offset"] == SQL_BIGINT_MAX
        assert kwargs["status"] == 599
        assert kwargs["after"] == datetime(2026, 1, 1)
        assert kwargs["before"] == datetime(2026, 2, 1, tzinfo=UTC)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "value",
        ["0001-01-01T00:00:00", "0001-01-01T00:00:00Z", "9999-12-31T23:59:59.999999", "9999-12-31T23:59:59Z"],
    )
    async def test_dates_at_the_ends_of_the_calendar_are_accepted(self, client, service, value):
        response = await client.get("/request-logs", params={"after": value, "before": value})

        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_text_filters_with_other_control_characters_reach_the_service(self, client, service):
        text = "a\x01\x1f\x7f\ufffdé"
        filters = ("search", "endpoint", "session_id", "user_id", "model")

        response = await client.get("/request-logs", params=dict.fromkeys(filters, text))

        assert response.status_code == 200
        kwargs = service.await_args.kwargs
        assert all(kwargs[name] == text for name in filters)

    @pytest.mark.asyncio
    async def test_nul_rejection_names_the_parameter_without_a_server_error(self, client, service):
        response = await client.get("/request-logs", params={"search": "\x00"})

        assert response.status_code == 422
        [error] = response.json()["detail"]
        assert error["loc"] == ["query", "search"]
        assert "NUL" in error["msg"]


class TestGetTransactionPathValidation:
    """The transaction_id path parameter is validated by FastAPI before the service runs."""

    @pytest.fixture
    def service(self):
        with patch(
            "luthien_proxy.request_log.routes.get_transaction_logs",
            new_callable=AsyncMock,
            return_value=RequestLogDetailResponse(transaction_id="txn-1"),
        ) as mock_service:
            yield mock_service

    @pytest.fixture
    async def client(self, service):
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[verify_admin_token] = lambda: AUTH_TOKEN
        app.dependency_overrides[get_db_pool] = lambda: MagicMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/request-logs/%00", "/request-logs/txn%00-1"])
    async def test_transaction_id_with_nul_is_rejected(self, client, service, path):
        response = await client.get(path)

        assert response.status_code == 422
        service.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transaction_id_without_nul_reaches_the_service(self, client, service):
        response = await client.get("/request-logs/txn-1")

        assert response.status_code == 200
        assert service.await_args.args[1] == "txn-1"
