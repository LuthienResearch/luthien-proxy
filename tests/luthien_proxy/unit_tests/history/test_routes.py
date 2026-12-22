"""Tests for history route handlers.

These tests focus on the HTTP layer - ensuring routes properly:
- Handle dependency injection
- Convert service exceptions to appropriate HTTP status codes
- Return correct response models
"""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from luthien_proxy.auth import verify_admin_token
from luthien_proxy.dependencies import get_db_pool
from luthien_proxy.history.models import (
    ConversationMessage,
    ConversationTurn,
    MessageType,
    SessionDetail,
    SessionListResponse,
    SessionSearchParams,
    SessionSummary,
)
from luthien_proxy.history.routes import (
    api_router,
    export_session,
    export_session_jsonl_endpoint,
    get_session,
    list_sessions,
)
from luthien_proxy.utils.constants import SQL_BIGINT_MAX
from luthien_proxy.utils.db import DatabasePool
from luthien_proxy.utils.migration_check import check_migrations

AUTH_TOKEN = "test-admin-key"


class TestListSessionsRoute:
    """Test list_sessions route handler."""

    @pytest.mark.asyncio
    async def test_successful_list_sessions(self):
        """Test successful session list returns response."""
        mock_db_pool = MagicMock()
        expected_response = SessionListResponse(
            sessions=[
                SessionSummary(
                    session_id="session-1",
                    first_timestamp="2025-01-15T10:00:00",
                    last_timestamp="2025-01-15T11:00:00",
                    turn_count=3,
                    total_events=10,
                    policy_interventions=1,
                    models_used=["gpt-4"],
                ),
            ],
            total=100,
            offset=0,
            has_more=True,
        )

        with patch(
            "luthien_proxy.history.routes.fetch_session_list",
            new_callable=AsyncMock,
            return_value=expected_response,
        ) as mock_fetch:
            result = await list_sessions(
                _=AUTH_TOKEN,
                db_pool=mock_db_pool,
                limit=50,
                offset=0,
                user_id=None,
                model=None,
                from_time=None,
                to_time=None,
                q=None,
                policy_intervention=False,
            )

            assert isinstance(result, SessionListResponse)
            assert result.total == 100
            assert result.offset == 0
            assert result.has_more is True
            assert len(result.sessions) == 1
            assert result.sessions[0].session_id == "session-1"
            mock_fetch.assert_called_once_with(50, mock_db_pool, 0, user_id=None, search=SessionSearchParams())

    @pytest.mark.asyncio
    async def test_list_sessions_custom_limit(self):
        """Test session list respects limit parameter."""
        mock_db_pool = MagicMock()

        with patch(
            "luthien_proxy.history.routes.fetch_session_list",
            new_callable=AsyncMock,
            return_value=SessionListResponse(sessions=[], total=0),
        ) as mock_fetch:
            await list_sessions(
                _=AUTH_TOKEN,
                db_pool=mock_db_pool,
                limit=100,
                offset=0,
                user_id=None,
                model=None,
                from_time=None,
                to_time=None,
                q=None,
                policy_intervention=False,
            )
            mock_fetch.assert_called_once_with(100, mock_db_pool, 0, user_id=None, search=SessionSearchParams())

    @pytest.mark.asyncio
    async def test_list_sessions_with_offset(self):
        """Test session list respects offset parameter for pagination."""
        mock_db_pool = MagicMock()
        expected_response = SessionListResponse(
            sessions=[],
            total=100,
            offset=50,
            has_more=True,
        )

        with patch(
            "luthien_proxy.history.routes.fetch_session_list",
            new_callable=AsyncMock,
            return_value=expected_response,
        ) as mock_fetch:
            result = await list_sessions(
                _=AUTH_TOKEN,
                db_pool=mock_db_pool,
                limit=50,
                offset=50,
                user_id=None,
                model=None,
                from_time=None,
                to_time=None,
                q=None,
                policy_intervention=False,
            )

            assert result.offset == 50
            assert result.has_more is True
            mock_fetch.assert_called_once_with(50, mock_db_pool, 50, user_id=None, search=SessionSearchParams())

    @pytest.mark.asyncio
    async def test_list_sessions_forwards_search_filters(self):
        """Search query params are assembled into SessionSearchParams and forwarded."""
        from datetime import datetime

        mock_db_pool = MagicMock()
        with patch(
            "luthien_proxy.history.routes.fetch_session_list",
            new_callable=AsyncMock,
            return_value=SessionListResponse(sessions=[], total=0),
        ) as mock_fetch:
            await list_sessions(
                _=AUTH_TOKEN,
                db_pool=mock_db_pool,
                limit=50,
                offset=0,
                user_id="sami",
                model="claude-opus-4-6",
                from_time=datetime(2026, 4, 1),
                to_time=datetime(2026, 4, 12),
                q="error",
                policy_intervention=True,
            )
            mock_fetch.assert_called_once_with(
                50,
                mock_db_pool,
                0,
                user_id="sami",
                search=SessionSearchParams(
                    model="claude-opus-4-6",
                    from_time=datetime(2026, 4, 1),
                    to_time=datetime(2026, 4, 12),
                    q="error",
                    policy_intervention=True,
                ),
            )

    @pytest.mark.asyncio
    async def test_list_sessions_empty(self):
        """Test empty session list returns empty response."""
        mock_db_pool = MagicMock()

        with patch(
            "luthien_proxy.history.routes.fetch_session_list",
            new_callable=AsyncMock,
            return_value=SessionListResponse(sessions=[], total=0),
        ):
            result = await list_sessions(
                _=AUTH_TOKEN,
                db_pool=mock_db_pool,
                limit=50,
                offset=0,
                user_id=None,
                model=None,
                from_time=None,
                to_time=None,
                q=None,
                policy_intervention=False,
            )

            assert result.total == 0
            assert result.sessions == []
            assert result.has_more is False


class TestGetSessionRoute:
    """Test get_session route handler."""

    @pytest.mark.asyncio
    async def test_successful_get_session(self):
        """Test successful session detail returns response."""
        mock_db_pool = MagicMock()
        expected_detail = SessionDetail(
            session_id="test-session",
            first_timestamp="2025-01-15T10:00:00",
            last_timestamp="2025-01-15T11:00:00",
            turns=[
                ConversationTurn(
                    call_id="call-1",
                    timestamp="2025-01-15T10:00:00",
                    model="gpt-4",
                    request_messages=[ConversationMessage(message_type=MessageType.USER, content="Hello")],
                    response_messages=[ConversationMessage(message_type=MessageType.ASSISTANT, content="Hi!")],
                    annotations=[],
                    had_policy_intervention=False,
                )
            ],
            total_policy_interventions=0,
            models_used=["gpt-4"],
        )

        with patch(
            "luthien_proxy.history.routes.fetch_session_detail",
            new_callable=AsyncMock,
            return_value=expected_detail,
        ) as mock_fetch:
            result = await get_session(session_id="test-session", _=AUTH_TOKEN, db_pool=mock_db_pool)

            assert isinstance(result, SessionDetail)
            assert result.session_id == "test-session"
            assert len(result.turns) == 1
            mock_fetch.assert_called_once_with("test-session", mock_db_pool)

    @pytest.mark.asyncio
    async def test_get_session_not_found(self):
        """Test 404 returned for non-existent session."""
        mock_db_pool = MagicMock()

        with patch(
            "luthien_proxy.history.routes.fetch_session_detail",
            new_callable=AsyncMock,
            side_effect=ValueError("No events found for session_id: nonexistent"),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_session(session_id="nonexistent", _=AUTH_TOKEN, db_pool=mock_db_pool)

            assert exc_info.value.status_code == 404
            assert exc_info.value.detail == "Session not found."


class TestExportSessionRoute:
    """Test export_session route handler."""

    @pytest.mark.asyncio
    async def test_successful_export(self):
        """Test successful export returns markdown."""
        mock_db_pool = MagicMock()
        session_detail = SessionDetail(
            session_id="test-session",
            first_timestamp="2025-01-15T10:00:00",
            last_timestamp="2025-01-15T11:00:00",
            turns=[
                ConversationTurn(
                    call_id="call-1",
                    timestamp="2025-01-15T10:00:00",
                    model="gpt-4",
                    request_messages=[ConversationMessage(message_type=MessageType.USER, content="Hello")],
                    response_messages=[ConversationMessage(message_type=MessageType.ASSISTANT, content="Hi!")],
                    annotations=[],
                    had_policy_intervention=False,
                )
            ],
            total_policy_interventions=0,
            models_used=["gpt-4"],
        )

        with patch(
            "luthien_proxy.history.routes.fetch_session_detail",
            new_callable=AsyncMock,
            return_value=session_detail,
        ):
            result = await export_session(session_id="test-session", _=AUTH_TOKEN, db_pool=mock_db_pool)

            assert result.media_type == "text/markdown"
            assert "# Conversation History: test-session" in result.body.decode()
            assert "Content-Disposition" in result.headers
            assert 'filename="conversation_test-session.md"' in result.headers["Content-Disposition"]

    @pytest.mark.asyncio
    async def test_export_not_found(self):
        """Test 404 returned for non-existent session export."""
        mock_db_pool = MagicMock()

        with patch(
            "luthien_proxy.history.routes.fetch_session_detail",
            new_callable=AsyncMock,
            side_effect=ValueError("No events found for session_id: nonexistent"),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await export_session(session_id="nonexistent", _=AUTH_TOKEN, db_pool=mock_db_pool)

            assert exc_info.value.status_code == 404
            assert exc_info.value.detail == "Session not found."

    @pytest.mark.asyncio
    async def test_export_filename_sanitization(self):
        """Test that session IDs with special characters are sanitized in filename."""
        mock_db_pool = MagicMock()
        session_detail = SessionDetail(
            session_id="test<script>alert(1)</script>",
            first_timestamp="2025-01-15T10:00:00",
            last_timestamp="2025-01-15T11:00:00",
            turns=[],
            total_policy_interventions=0,
            models_used=[],
        )

        with patch(
            "luthien_proxy.history.routes.fetch_session_detail",
            new_callable=AsyncMock,
            return_value=session_detail,
        ):
            result = await export_session(
                session_id="test<script>alert(1)</script>",
                _=AUTH_TOKEN,
                db_pool=mock_db_pool,
            )

            # Filename should have special chars replaced with underscores
            disposition = result.headers["Content-Disposition"]
            assert "<" not in disposition
            assert ">" not in disposition
            assert "(" not in disposition
            assert ")" not in disposition


def _empty_session(session_id: str) -> SessionDetail:
    return SessionDetail(
        session_id=session_id,
        first_timestamp="2025-01-15T10:00:00",
        last_timestamp="2025-01-15T11:00:00",
        turns=[],
        total_policy_interventions=0,
        models_used=[],
    )


async def _export(endpoint, session_id: str):
    with patch(
        "luthien_proxy.history.routes.fetch_session_detail",
        new_callable=AsyncMock,
        return_value=_empty_session(session_id),
    ):
        return await endpoint(session_id=session_id, _=AUTH_TOKEN, db_pool=MagicMock())


class TestExportFilenameEncoding:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "extension"), [(export_session, "md"), (export_session_jsonl_endpoint, "jsonl")]
    )
    async def test_non_latin1_letters_get_an_ascii_name_and_an_rfc5987_name(self, endpoint, extension):
        result = await _export(endpoint, "sess-日本")

        assert result.headers["Content-Disposition"] == (
            f'attachment; filename="conversation_sess-__.{extension}"; '
            f"filename*=UTF-8''conversation_sess-%E6%97%A5%E6%9C%AC.{extension}"
        )
        result.headers["Content-Disposition"].encode("latin-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("session_id", "ascii_name", "encoded_name"),
        [
            ("sess-é", "conversation_sess-_.md", "conversation_sess-%C3%A9.md"),
            ("Иван_01", "conversation______01.md", "conversation_%D0%98%D0%B2%D0%B0%D0%BD_01.md"),
        ],
    )
    async def test_other_non_ascii_letters(self, session_id, ascii_name, encoded_name):
        result = await _export(export_session, session_id)
        assert result.headers["Content-Disposition"] == (
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}"
        )

    @pytest.mark.asyncio
    async def test_ascii_ids_have_no_filename_star(self):
        result = await _export(export_session, "abc-123_X")
        assert result.headers["Content-Disposition"] == 'attachment; filename="conversation_abc-123_X.md"'

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "session_id",
        ['日本"; filename="evil.exe', "日本\r\nSet-Cookie: x=1", "日本;\\../..%2F", "<script>日本</script>"],
    )
    async def test_quotes_separators_and_control_characters_never_reach_the_header(self, session_id):
        result = await _export(export_session, session_id)
        disposition = result.headers["Content-Disposition"]
        filename_part, _, encoded_part = disposition.partition("; filename*=UTF-8''")
        assert filename_part.count('"') == 2
        assert all(c not in disposition for c in "\r\n\\<>")
        assert all(c.isalnum() or c in "%_.-" for c in encoded_part)


class TestUserLabelRoutes:
    """User label endpoints, exercised against a real in-memory SQLite pool."""

    @pytest.fixture
    async def pool(self):
        from luthien_proxy.utils.db import DatabasePool
        from luthien_proxy.utils.migration_check import check_migrations

        p = DatabasePool("sqlite://:memory:")
        await check_migrations(p)
        return p

    @pytest.mark.asyncio
    async def test_set_then_list_then_delete(self, pool):
        from luthien_proxy.history.routes import (
            UserLabelRequest,
            delete_user_label,
            list_user_labels,
            set_user_label,
        )

        set_result = await set_user_label(
            user_id="alice", body=UserLabelRequest(display_name="Alice"), _=AUTH_TOKEN, db_pool=pool
        )
        assert set_result == {"user_id": "alice", "display_name": "Alice"}

        listed = await list_user_labels(_=AUTH_TOKEN, db_pool=pool)
        assert listed == {"labels": {"alice": "Alice"}}

        deleted = await delete_user_label(user_id="alice", _=AUTH_TOKEN, db_pool=pool)
        assert deleted == {"deleted": True}
        assert await list_user_labels(_=AUTH_TOKEN, db_pool=pool) == {"labels": {}}

    @pytest.mark.asyncio
    async def test_set_blank_returns_400(self, pool):
        from luthien_proxy.history.routes import UserLabelRequest, set_user_label

        with pytest.raises(HTTPException) as exc:
            await set_user_label(user_id="alice", body=UserLabelRequest(display_name="   "), _=AUTH_TOKEN, db_pool=pool)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_list_users(self, pool):
        from datetime import UTC, datetime

        from luthien_proxy.history.routes import list_users
        from luthien_proxy.observability.session_summary import update_session_summary

        async with pool.connection() as conn:
            await update_session_summary(
                conn,
                session_id="s1",
                event_type="transaction.request_recorded",
                data={"final_model": "m", "final_request": {"messages": [{"role": "user", "content": "hi"}]}},
                user_id="bob",
                timestamp=datetime.now(UTC),
            )
        result = await list_users(_=AUTH_TOKEN, db_pool=pool, limit=500, offset=0)
        assert result == {"users": ["bob"], "labels": {}}


class TestListOffsetBounds:
    """Offsets past what SQL integers hold are rejected; the largest one still queries cleanly."""

    @pytest.fixture
    async def client(self):
        pool = DatabasePool("sqlite://:memory:")
        await check_migrations(pool)
        app = FastAPI()
        app.include_router(api_router)
        app.dependency_overrides[verify_admin_token] = lambda: AUTH_TOKEN
        app.dependency_overrides[get_db_pool] = lambda: pool
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client
        await pool.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/api/history/sessions", "/api/history/users"])
    @pytest.mark.parametrize("offset", [str(SQL_BIGINT_MAX + 1), "99999999999999999999"])
    async def test_offset_past_sql_integers_is_rejected(self, client, path, offset):
        response = await client.get(path, params={"offset": offset})

        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("path", "key"), [("/api/history/sessions", "sessions"), ("/api/history/users", "users")])
    async def test_largest_offset_returns_an_empty_page(self, client, path, key):
        response = await client.get(path, params={"offset": str(SQL_BIGINT_MAX)})

        assert response.status_code == 200
        assert response.json()[key] == []


class TestUnstorableCharactersRejected:
    """Text the database can't store is refused with 422 before it reaches a query."""

    @pytest.fixture
    async def client(self):
        pool = DatabasePool("sqlite://:memory:")
        await check_migrations(pool)
        app = FastAPI()
        app.include_router(api_router)
        app.dependency_overrides[verify_admin_token] = lambda: AUTH_TOKEN
        app.dependency_overrides[get_db_pool] = lambda: pool
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client
        await pool.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("param", ["user_id", "model", "q"])
    async def test_session_list_filter_with_nul(self, client, param):
        response = await client.get("/api/history/sessions", params={param: "a\x00b"})

        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/history/sessions/a%00b"),
            ("GET", "/api/history/sessions/a%00b/export"),
            ("GET", "/api/history/sessions/a%00b/export/jsonl"),
            ("DELETE", "/api/history/user-labels/a%00b"),
        ],
    )
    async def test_id_in_path_with_nul(self, client, method, path):
        response = await client.request(method, path)

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_user_label_user_id_with_nul(self, client):
        response = await client.put("/api/history/user-labels/a%00b", json={"display_name": "Alice"})

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_user_label_display_name_with_nul(self, client):
        response = await client.put("/api/history/user-labels/alice", json={"display_name": "Al\x00ice"})

        assert response.status_code == 422
        assert (await client.get("/api/history/user-labels")).json() == {"labels": {}}

    @pytest.mark.asyncio
    async def test_user_label_with_non_ascii_display_name_is_stored(self, client):
        response = await client.put("/api/history/user-labels/zoë", json={"display_name": "Zoë 😀"})

        assert response.status_code == 200
        assert (await client.get("/api/history/user-labels")).json() == {"labels": {"zoë": "Zoë 😀"}}
