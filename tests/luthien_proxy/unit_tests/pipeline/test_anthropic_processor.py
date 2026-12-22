"""Unit tests for the Anthropic-native pipeline processor module."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from anthropic import APIConnectionError as AnthropicConnectionError
from anthropic import APIStatusError as AnthropicStatusError
from anthropic._models import construct_type
from anthropic.lib.streaming import MessageStreamEvent
from anthropic.types import (
    InputJSONDelta,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    RawContentBlockStopEvent,
    RawMessageDeltaEvent,
    RawMessageStartEvent,
    RawMessageStopEvent,
    RawMessageStreamEvent,
    SignatureDelta,
    TextDelta,
    ThinkingDelta,
)
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.responses import StreamingResponse as FastAPIStreamingResponse
from httpx import Request as HttpxRequest
from httpx import Response as HttpxResponse
from starlette.requests import Request as StarletteRequest
from tests.constants import DEFAULT_TEST_MODEL
from tests.luthien_proxy.fixtures.policy_context import make_policy_context

from luthien_proxy.exceptions import BackendAPIError
from luthien_proxy.llm.anthropic_client import AnthropicUpstreamResponseError, AnthropicUpstreamTransportError
from luthien_proxy.llm.types.anthropic import AnthropicRequest, AnthropicResponse, build_usage
from luthien_proxy.pipeline.anthropic_processor import (
    _AnthropicPolicyIO,
    _build_error_event,
    _format_sse_event,
    _handle_anthropic_error,
    _passthrough_fallback_allowed,
    _process_request,
    _reconstruct_response_from_stream_events,
    _run_policy_hooks,
    process_anthropic_request,
)
from luthien_proxy.policies.dogfood_safety_policy import DogfoodSafetyPolicy
from luthien_proxy.policies.multi_serial_policy import MultiSerialPolicy
from luthien_proxy.policies.noop_policy import NoOpPolicy
from luthien_proxy.policies.string_replacement_policy import StringReplacementPolicy
from luthien_proxy.policy_core.anthropic_execution_interface import (
    AnthropicPolicyEmission,
)
from luthien_proxy.policy_core.anthropic_hook_policy import AnthropicHookPolicy
from luthien_proxy.policy_core.base_policy import BasePolicy
from luthien_proxy.policy_core.policy_context import PolicyContext


class TestFormatSSEEvent:
    """Tests for _format_sse_event helper function."""

    def test_formats_message_start_event(self):
        """Test formatting a message_start event."""
        event = RawMessageStartEvent(
            type="message_start",
            message={
                "id": "msg_123",
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": DEFAULT_TEST_MODEL,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 0},
            },
        )
        result = _format_sse_event(event)

        assert result.startswith("event: message_start\n")
        assert "data: " in result
        assert result.endswith("\n\n")
        assert '"type": "message_start"' in result

    def test_formats_content_block_delta_event(self):
        """Test formatting a content_block_delta event."""
        event = RawContentBlockDeltaEvent(
            type="content_block_delta",
            index=0,
            delta=TextDelta(type="text_delta", text="Hello"),
        )
        result = _format_sse_event(event)

        assert result.startswith("event: content_block_delta\n")
        assert '"text": "Hello"' in result
        assert result.endswith("\n\n")

    def test_formats_message_stop_event(self):
        """Test formatting a message_stop event."""
        event = RawMessageStopEvent(type="message_stop")
        result = _format_sse_event(event)

        assert result == 'event: message_stop\ndata: {"type": "message_stop"}\n\n'

    def test_handles_unknown_event_type(self):
        """Test handling event with missing type."""
        event = {"some_field": "value"}  # No type field
        result = _format_sse_event(event)  # type: ignore[arg-type]

        assert result.startswith("event: unknown\n")

    def test_content_block_stop_has_only_wire_fields(self):
        """RawContentBlockStopEvent only has wire-protocol fields (type, index)."""
        event = RawContentBlockStopEvent(type="content_block_stop", index=2)
        result = _format_sse_event(event)

        data = json.loads(result.split("data: ", 1)[1].strip())
        assert set(data.keys()) == {"type", "index"}
        assert data["type"] == "content_block_stop"
        assert data["index"] == 2

    def test_message_stop_has_only_wire_fields(self):
        """RawMessageStopEvent only has wire-protocol fields (type)."""
        event = RawMessageStopEvent(type="message_stop")
        result = _format_sse_event(event)

        data = json.loads(result.split("data: ", 1)[1].strip())
        assert set(data.keys()) == {"type"}
        assert data["type"] == "message_stop"

    def test_passes_through_unknown_wire_fields(self):
        """Raw wire events may include fields the SDK hasn't modeled yet.
        The proxy should pass them through transparently via model_dump()."""
        event = RawContentBlockDeltaEvent.model_validate(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "hi"},
                "new_api_field": 42,
            }
        )
        result = _format_sse_event(event)

        data = json.loads(result.split("data: ", 1)[1].strip())
        assert data["new_api_field"] == 42
        assert data["type"] == "content_block_delta"

    def test_serializes_container_expires_at_datetime(self):
        """message_start events carry message.container.expires_at as a datetime
        when the response used the code-execution tool. model_dump() in python
        mode leaves it as a datetime object, which json.dumps rejects — killing
        live streams mid-flight with TypeError('Object of type datetime is not
        JSON serializable'). Every emitted value must be JSON-serializable."""
        event = RawMessageStartEvent.model_validate(
            {
                "type": "message_start",
                "message": {
                    "id": "msg_123",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 0},
                    "container": {"id": "container_abc", "expires_at": "2026-08-12T11:14:56Z"},
                },
            }
        )
        result = _format_sse_event(event)

        data = json.loads(result.split("data: ", 1)[1].strip())
        expires_at = data["message"]["container"]["expires_at"]
        assert isinstance(expires_at, str)
        assert expires_at.startswith("2026-08-12T11:14:56")


_BODY_MARKER = "body-marker-7f3a"


def _body_with(field: bytes) -> bytes:
    return (
        b'{"model":"claude-test","max_tokens":10,"messages":[{"role":"user","content":"'
        + _BODY_MARKER.encode()
        + b'"}],'
        + field
        + b"}"
    )


def _starlette_request(raw: bytes) -> StarletteRequest:
    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/messages",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
    }
    return StarletteRequest(scope, receive)


class TestProcessRequest:
    """Tests for _process_request helper function."""

    @pytest.fixture
    def mock_request(self):
        """Create a mock FastAPI request."""
        request = MagicMock()
        request.headers = {}
        request.method = "POST"
        request.url = MagicMock()
        request.url.path = "/v1/messages"
        return request

    @pytest.fixture
    def mock_emitter(self):
        """Create a mock event emitter."""
        return MagicMock()

    @pytest.fixture
    def mock_span(self):
        """Create a mock OpenTelemetry span."""
        span = MagicMock()
        span.set_attribute = MagicMock()
        span.add_event = MagicMock()
        return span

    @pytest.mark.asyncio
    async def test_valid_anthropic_request_parsing(self, mock_request, mock_emitter, mock_span):
        """Test parsing a valid Anthropic format request."""
        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
            "stream": False,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            anthropic_request, raw_http_request, session_id, _user_id = await _process_request(
                request=mock_request,
                call_id="test-call-id",
                emitter=mock_emitter,
            )

        assert anthropic_request["model"] == DEFAULT_TEST_MODEL
        assert anthropic_request["max_tokens"] == 1024
        assert anthropic_request.get("stream") is False
        assert raw_http_request.body == anthropic_body
        assert raw_http_request.method == "POST"
        assert raw_http_request.path == "/v1/messages"
        assert session_id is None
        mock_emitter.record.assert_called()

    @pytest.mark.asyncio
    async def test_extracts_session_id_from_metadata(self, mock_request, mock_emitter, mock_span):
        """Test extracting session ID from metadata.user_id field."""
        # Session ID pattern expects hex UUID format: _session_<hex-uuid>
        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
            "metadata": {"user_id": "user_abc123_account__session_a1b2c3d4-e5f6-7890-abcd-ef1234567890"},
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            _anthropic_request, _raw_http_request, session_id, _user_id = await _process_request(
                request=mock_request,
                call_id="test-call-id",
                emitter=mock_emitter,
            )

        assert session_id == "a1b2c3d4-e5f6-7890-abcd-ef1234567890"

    @pytest.mark.asyncio
    async def test_extracts_session_id_from_header_fallback(self, mock_request, mock_emitter, mock_span):
        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)
        mock_request.headers = {"x-session-id": "oauth-session-abc123"}

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            _anthropic_request, _raw_http_request, session_id, _user_id = await _process_request(
                request=mock_request,
                call_id="test-call-id",
                emitter=mock_emitter,
            )

        assert session_id == "oauth-session-abc123"

    @staticmethod
    def _make_jwt(sub: str) -> str:
        import base64
        import json

        payload_bytes = json.dumps({"sub": sub}).encode()
        payload = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=").decode()
        return f"eyJhbGciOiJSUzI1NiJ9.{payload}.fakesig"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "headers,trust,expected",
        [
            # Header-only path: trusted header set, no Bearer.
            ({"x-luthien-user-id": "alice"}, True, "alice"),
            # JWT-only path: only the Bearer Authorization is set.
            ({"authorization": "Bearer JWT_PLACEHOLDER"}, True, "bob"),
            ({"authorization": "Bearer JWT_PLACEHOLDER"}, False, "bob"),
            # Both present + header trusted: header WINS (load-bearing precedence).
            ({"x-luthien-user-id": "alice", "authorization": "Bearer JWT_PLACEHOLDER"}, True, "alice"),
            # Both present but header NOT trusted: header is ignored, JWT wins.
            ({"x-luthien-user-id": "alice", "authorization": "Bearer JWT_PLACEHOLDER"}, False, "bob"),
            # Header trusted but blank, JWT present: header drops to None, JWT wins.
            ({"x-luthien-user-id": "", "authorization": "Bearer JWT_PLACEHOLDER"}, True, "bob"),
            # Neither: None.
            ({}, True, None),
            ({}, False, None),
        ],
    )
    async def test_user_id_extraction_precedence(self, mock_request, mock_emitter, mock_span, headers, trust, expected):
        """Header (when trusted) wins over JWT sub. Untrusted header drops to JWT."""
        if "authorization" in headers and headers["authorization"] == "Bearer JWT_PLACEHOLDER":
            headers = {**headers, "authorization": f"Bearer {self._make_jwt('bob')}"}

        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 16,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)
        mock_request.headers = headers

        with (
            patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer,
            patch("luthien_proxy.pipeline.anthropic_processor.get_settings") as mock_get_settings,
        ):
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)
            mock_get_settings.return_value.trust_user_id_header = trust

            _request, _raw, _session, user_id = await _process_request(
                request=mock_request,
                call_id="test-call-id",
                emitter=mock_emitter,
            )

        assert user_id == expected

    @pytest.mark.asyncio
    async def test_request_size_limit_exceeded(self, mock_request, mock_emitter, mock_span):
        """Test that oversized requests raise HTTPException."""
        mock_request.headers = {"content-length": "999999999"}
        mock_request.json = AsyncMock(return_value={})

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(HTTPException) as exc_info:
                await _process_request(
                    request=mock_request,
                    call_id="test-call-id",
                    emitter=mock_emitter,
                )

        assert exc_info.value.status_code == 413
        assert "payload too large" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_malformed_json_returns_400(self, mock_request, mock_emitter, mock_span, caplog):
        """Test that malformed JSON in request body returns 400 error."""
        mock_request.json = AsyncMock(side_effect=json.JSONDecodeError("Expecting value", "", 0))

        with (
            patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer,
            caplog.at_level(logging.WARNING, logger="luthien_proxy.pipeline.anthropic_processor"),
        ):
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(HTTPException) as exc_info:
                await _process_request(
                    request=mock_request,
                    call_id="test-call-id",
                    emitter=mock_emitter,
                )

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Invalid JSON in request body"
        # A client sending malformed JSON is not a proxy defect — must not be
        # error-level, or Sentry's logging integration captures it (LUTHIEN-7/9).
        malformed_json_records = [r for r in caplog.records if "Malformed JSON" in r.message]
        assert malformed_json_records, f"expected a log record; got {[r.message for r in caplog.records]}"
        assert all(r.levelno == logging.WARNING for r in malformed_json_records)

    async def _process(self, request, emitter, span):
        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)
            return await _process_request(request=request, call_id="test-call-id", emitter=emitter)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param(_body_with(b'"temperature":NaN'), id="nan"),
            pytest.param(_body_with(b'"temperature":Infinity'), id="infinity"),
            pytest.param(_body_with(b'"temperature":-Infinity'), id="minus-infinity"),
            pytest.param(_body_with(b'"max_tokens":1e999'), id="number-out-of-range"),
            pytest.param(_body_with(b'"metadata":{"deep":[{"x":-1e999}]}'), id="nested-number-out-of-range"),
            pytest.param(_body_with(b'"system":"a\\ud800b"'), id="lone-high-surrogate"),
            pytest.param(_body_with(b'"system":"a\\udc00b"'), id="lone-low-surrogate"),
            pytest.param(_body_with(b'"system":"\\udc00\\ud800"'), id="reversed-surrogate-pair"),
            pytest.param(_body_with(b'"metadata":{"\\ud800":"x"}'), id="lone-surrogate-in-key"),
            pytest.param(_body_with(b'"system":"\xed\xa0\x80"'), id="surrogate-encoded-as-utf8-bytes"),
            pytest.param(_body_with(b'"system":"\xff\xfe"'), id="invalid-utf8"),
            pytest.param(_body_with(b'"max_tokens":' + b"9" * 5000), id="integer-too-long"),
        ],
    )
    async def test_json_the_upstream_cannot_carry_returns_400(self, raw, mock_emitter, mock_span, caplog):
        with caplog.at_level(logging.WARNING, logger="luthien_proxy.pipeline.anthropic_processor"):
            with pytest.raises(HTTPException) as exc_info:
                await self._process(_starlette_request(raw), mock_emitter, mock_span)

        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Invalid JSON in request body"
        mock_emitter.record.assert_not_called()
        records = [r for r in caplog.records if "Malformed JSON" in r.message]
        assert records and all(r.levelno == logging.WARNING for r in records)
        assert not any(_BODY_MARKER in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("raw", "system"),
        [
            pytest.param(_body_with(b'"system":"\\ud83d\\ude00"'), "\U0001f600", id="escaped-surrogate-pair"),
            pytest.param(_body_with('"system":"\U0001f600 é"'.encode()), "\U0001f600 é", id="utf8-emoji"),
            pytest.param(_body_with(b'"system":"x"').decode().encode("utf-16"), "x", id="utf16-body"),
            pytest.param(b"\xef\xbb\xbf" + _body_with(b'"system":"x"'), "x", id="utf8-bom"),
        ],
    )
    async def test_valid_unicode_is_accepted(self, raw, system, mock_emitter, mock_span):
        anthropic_request, _raw_http_request, _session_id, _user_id = await self._process(
            _starlette_request(raw), mock_emitter, mock_span
        )

        assert anthropic_request["system"] == system

    @pytest.mark.asyncio
    async def test_large_finite_numbers_are_accepted(self, mock_emitter, mock_span):
        raw = _body_with(b'"temperature":0.5,"metadata":{"big":' + b"9" * 4000 + b',"tiny":1e-300,"large":1e300}')

        anthropic_request, _raw_http_request, _session_id, _user_id = await self._process(
            _starlette_request(raw), mock_emitter, mock_span
        )

        assert anthropic_request["temperature"] == 0.5

    @pytest.mark.asyncio
    async def test_missing_model_returns_400(self, mock_request, mock_emitter, mock_span):
        """Test that missing model field returns 400 error."""
        invalid_body = {
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
        }
        mock_request.json = AsyncMock(return_value=invalid_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(HTTPException) as exc_info:
                await _process_request(
                    request=mock_request,
                    call_id="test-call-id",
                    emitter=mock_emitter,
                )

        assert exc_info.value.status_code == 400
        assert "model" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", [["a"], {"name": "a"}, 5, 1.5, True, None, ""])
    async def test_model_that_is_not_a_non_empty_string_returns_400(self, mock_request, mock_emitter, mock_span, model):
        mock_request.json = AsyncMock(
            return_value={"model": model, "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 1024}
        )

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(HTTPException) as exc_info:
                await _process_request(
                    request=mock_request,
                    call_id="test-call-id",
                    emitter=mock_emitter,
                )

        assert exc_info.value.status_code == 400
        assert "model" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_missing_messages_returns_400(self, mock_request, mock_emitter, mock_span):
        """Test that missing messages field returns 400 error."""
        invalid_body = {
            "model": DEFAULT_TEST_MODEL,
            "max_tokens": 1024,
        }
        mock_request.json = AsyncMock(return_value=invalid_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(HTTPException) as exc_info:
                await _process_request(
                    request=mock_request,
                    call_id="test-call-id",
                    emitter=mock_emitter,
                )

        assert exc_info.value.status_code == 400
        assert "messages" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_missing_max_tokens_returns_400(self, mock_request, mock_emitter, mock_span):
        """Test that missing max_tokens raises a 400 error."""
        body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
        }
        mock_request.json = AsyncMock(return_value=body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(HTTPException) as exc_info:
                await _process_request(
                    request=mock_request,
                    call_id="test-call-id",
                    emitter=mock_emitter,
                )

        assert exc_info.value.status_code == 400
        assert "max_tokens" in exc_info.value.detail


class TestAnthropicRequestFlow:
    """Tests for non-streaming and streaming flow via process_anthropic_request."""

    @pytest.fixture
    def mock_request(self):
        request = MagicMock()
        request.headers = {}
        request.method = "POST"
        request.url = MagicMock()
        request.url.path = "/v1/messages"
        return request

    @pytest.fixture
    def mock_anthropic_response(self) -> AnthropicResponse:
        return AnthropicResponse(
            id="msg_test123",
            type="message",
            role="assistant",
            content=[{"type": "text", "text": "Hello there!"}],
            model=DEFAULT_TEST_MODEL,
            stop_reason="end_turn",
            stop_sequence=None,
            usage={"input_tokens": 10, "output_tokens": 5},
        )

    @pytest.fixture
    def mock_anthropic_client(self, mock_anthropic_response):
        client = MagicMock()
        client.complete = AsyncMock(return_value=mock_anthropic_response)
        return client

    @pytest.fixture
    def mock_policy(self):
        return NoOpPolicy()

    @pytest.fixture
    def mock_emitter(self):
        return MagicMock()

    @pytest.mark.asyncio
    async def test_non_streaming_returns_json_response(
        self, mock_request, mock_anthropic_client, mock_policy, mock_emitter
    ):
        anthropic_body: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 1024,
            "stream": False,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            response = await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        assert isinstance(response, JSONResponse)
        assert response.headers.get("x-call-id")
        mock_anthropic_client.complete.assert_called_once_with(anthropic_body, extra_headers=None)

    @pytest.mark.parametrize(
        "upstream_text",
        ["broken \ud83d emoji", "trailing low \udfff", "\ud800", "emoji 😀 and ü stay intact"],
    )
    @pytest.mark.asyncio
    async def test_non_streaming_reply_keeps_lone_surrogates_as_json_escapes(
        self, upstream_text, mock_request, mock_anthropic_response, mock_anthropic_client, mock_policy, mock_emitter
    ):
        mock_anthropic_response["content"] = [{"type": "text", "text": upstream_text}]
        mock_anthropic_client.complete = AsyncMock(return_value=mock_anthropic_response)
        mock_request.json = AsyncMock(
            return_value={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 1024,
                "stream": False,
            }
        )

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=MagicMock())
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            response = await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        assert isinstance(response, JSONResponse)
        decoded_body = bytes(response.body).decode("utf-8")
        assert json.loads(decoded_body)["content"][0]["text"] == upstream_text

    @pytest.mark.asyncio
    async def test_emits_client_response_event(self, mock_request, mock_anthropic_client, mock_policy, mock_emitter):
        anthropic_body: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 1024,
            "stream": False,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        event_types = [call[0][1] for call in mock_emitter.record.call_args_list]
        assert "pipeline.client_response" in event_types

    @pytest.mark.asyncio
    async def test_emits_transaction_response_recorded_event(
        self, mock_request, mock_anthropic_client, mock_policy, mock_emitter
    ):
        anthropic_body: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 1024,
            "stream": False,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        event_types = [call[0][1] for call in mock_emitter.record.call_args_list]
        assert "transaction.non_streaming_response_recorded" in event_types

        for call in mock_emitter.record.call_args_list:
            if call[0][1] == "transaction.non_streaming_response_recorded":
                payload = call[0][2]
                assert "original_response" in payload
                assert "final_response" in payload
                assert payload["final_response"]["role"] == "assistant"
                break

    @pytest.mark.asyncio
    async def test_streaming_returns_streaming_response(
        self, mock_request, mock_anthropic_client, mock_policy, mock_emitter
    ):
        anthropic_body: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 1024,
            "stream": True,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        async def mock_stream(request, extra_headers=None):
            yield RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_123",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": "claude-3-5-sonnet-20241022",
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            )
            yield RawMessageStopEvent(type="message_stop")

        mock_anthropic_client.stream = mock_stream

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            response = await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        assert isinstance(response, FastAPIStreamingResponse)
        assert response.media_type == "text/event-stream"
        assert response.headers.get("cache-control") == "no-cache"
        assert response.headers.get("x-call-id")


class TestProcessAnthropicRequest:
    """Integration tests for the main process_anthropic_request function."""

    @pytest.fixture
    def mock_request(self):
        """Create a mock FastAPI request."""
        request = MagicMock()
        request.headers = {}
        request.method = "POST"
        request.url = MagicMock()
        request.url.path = "/v1/messages"
        return request

    @pytest.fixture
    def mock_policy(self):
        """Create an Anthropic policy implementing AnthropicExecutionInterface."""
        return NoOpPolicy()

    @pytest.fixture
    def mock_anthropic_client(self):
        """Create a mock AnthropicClient."""
        response = AnthropicResponse(
            id="msg_test123",
            type="message",
            role="assistant",
            content=[{"type": "text", "text": "Hello!"}],
            model=DEFAULT_TEST_MODEL,
            stop_reason="end_turn",
            stop_sequence=None,
            usage={"input_tokens": 10, "output_tokens": 5},
        )
        client = MagicMock()
        client.complete = AsyncMock(return_value=response)
        return client

    @pytest.fixture
    def mock_emitter(self):
        """Create a mock event emitter."""
        return MagicMock()

    @pytest.mark.asyncio
    async def test_non_streaming_request_end_to_end(
        self, mock_request, mock_policy, mock_anthropic_client, mock_emitter
    ):
        """Test processing a non-streaming Anthropic request end-to-end."""
        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
            "stream": False,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            response = await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        assert isinstance(response, JSONResponse)
        mock_anthropic_client.complete.assert_called_once()

    @pytest.mark.asyncio
    async def test_emits_transaction_request_recorded(
        self, mock_request, mock_policy, mock_anthropic_client, mock_emitter
    ):
        """Anthropic pipeline should emit transaction.request_recorded for history viewer."""
        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
            "stream": False,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        # Verify transaction.request_recorded was emitted
        event_types = [call[0][1] for call in mock_emitter.record.call_args_list]
        assert "transaction.request_recorded" in event_types

        # Verify payload structure
        for call in mock_emitter.record.call_args_list:
            if call[0][1] == "transaction.request_recorded":
                payload = call[0][2]
                assert payload["final_model"] == DEFAULT_TEST_MODEL
                assert "original_request" in payload
                assert "final_request" in payload
                assert payload["final_request"]["messages"][0]["content"] == "Hello"
                break

    @pytest.mark.asyncio
    async def test_streaming_request_returns_streaming_response(self, mock_request, mock_policy, mock_emitter):
        """Test streaming request returns StreamingResponse."""
        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
            "stream": True,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        # Create streaming client
        async def mock_stream(request, extra_headers=None):
            yield RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_123",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": "claude-3-5-sonnet-20241022",
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            )
            yield RawMessageStopEvent(type="message_stop")

        mock_streaming_client = MagicMock()
        mock_streaming_client.stream = mock_stream

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            response = await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_streaming_client,
                emitter=mock_emitter,
            )

        assert isinstance(response, FastAPIStreamingResponse)

    @pytest.mark.asyncio
    async def test_request_too_large_raises_413(self, mock_request, mock_policy, mock_anthropic_client, mock_emitter):
        """Test oversized request returns 413 error."""
        mock_request.headers = {"content-length": "999999999"}
        mock_request.json = AsyncMock(return_value={})

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            with pytest.raises(HTTPException) as exc_info:
                await process_anthropic_request(
                    request=mock_request,
                    policy=mock_policy,
                    anthropic_client=mock_anthropic_client,
                    emitter=mock_emitter,
                )

        assert exc_info.value.status_code == 413

    @pytest.mark.asyncio
    async def test_span_attributes_set_correctly(self, mock_request, mock_policy, mock_anthropic_client, mock_emitter):
        """Test that span attributes are set correctly."""
        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
            "stream": False,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        # Check that span attributes were set
        set_attribute_calls = [call[0] for call in mock_span.set_attribute.call_args_list]
        attribute_names = [call[0] for call in set_attribute_calls]

        assert "luthien.transaction_id" in attribute_names
        assert "luthien.client_format" in attribute_names
        assert "luthien.endpoint" in attribute_names
        assert "luthien.model" in attribute_names
        assert "luthien.stream" in attribute_names

    @pytest.mark.asyncio
    async def test_client_format_is_anthropic_native(
        self, mock_request, mock_policy, mock_anthropic_client, mock_emitter
    ):
        """Test that client_format span attribute is 'anthropic_native'."""
        anthropic_body = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
            "stream": False,
        }
        mock_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            await process_anthropic_request(
                request=mock_request,
                policy=mock_policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        mock_span.set_attribute.assert_any_call("luthien.client_format", "anthropic_native")
        mock_span.set_attribute.assert_any_call("luthien.endpoint", "/v1/messages")


class TestBuildErrorEvent:
    """Tests for _build_error_event helper function."""

    def test_builds_api_status_error_event(self):
        """Test building error event from AnthropicStatusError."""
        mock_request = HttpxRequest("POST", "https://api.anthropic.com/v1/messages")
        mock_response = HttpxResponse(429, request=mock_request)
        error = AnthropicStatusError(
            message="Rate limit exceeded",
            response=mock_response,
            body=None,
        )

        event = _build_error_event(error, "test-call-id")

        assert event.get("type") == "error"
        assert event.get("error", {}).get("type") == "rate_limit_error"
        assert "Rate limit exceeded" in event.get("error", {}).get("message", "")

    def test_builds_connection_error_event(self):
        """Test building error event from AnthropicConnectionError."""
        mock_request = HttpxRequest("POST", "https://api.anthropic.com/v1/messages")
        error = AnthropicConnectionError(request=mock_request)

        event = _build_error_event(error, "test-call-id")

        assert event.get("type") == "error"
        assert event.get("error", {}).get("type") == "api_connection_error"
        assert event.get("error", {}).get("message") == "An error occurred while connecting to the API."

    def test_builds_transport_error_event_and_logs_at_warning(self, caplog):
        """AnthropicUpstreamTransportError — raised by AnthropicClient when the
        actual upstream connection drops mid-stream — is the backend's network,
        not a proxy defect (LUTHIEN-A/B/G) — must log at warning, not error."""
        error = AnthropicUpstreamTransportError(
            "peer closed connection without sending complete message body (incomplete chunked read)"
        )

        with caplog.at_level(logging.WARNING, logger="luthien_proxy.pipeline.anthropic_processor"):
            event = _build_error_event(error, "test-call-id")

        assert event.get("type") == "error"
        assert event.get("error", {}).get("type") == "api_connection_error"
        assert event.get("error", {}).get("message") == "An error occurred while connecting to the API."
        transport_records = [r for r in caplog.records if "Mid-stream transport error" in r.message]
        assert transport_records, f"expected a log record; got {[r.message for r in caplog.records]}"
        assert all(r.levelno == logging.WARNING for r in transport_records)

    def test_builds_generic_error_event_for_policy_origin_transport_error(self, caplog):
        """A raw httpx.TransportError NOT raised by AnthropicClient (e.g. from a
        policy's own outbound HTTP call) is not AnthropicUpstreamTransportError,
        so it must stay on the generic error-level path — the upstream-network
        carve-out must not swallow a policy/gateway bug (review finding
        on PR #814)."""
        mock_request = HttpxRequest("POST", "https://example.com/judge")
        error = httpx.RemoteProtocolError("peer closed connection", request=mock_request)

        with caplog.at_level(logging.ERROR, logger="luthien_proxy.pipeline.anthropic_processor"):
            event = _build_error_event(error, "test-call-id")

        assert event.get("error", {}).get("type") == "api_error"
        error_records = [r for r in caplog.records if "Mid-stream error" in r.message]
        assert error_records, f"expected a log record; got {[r.message for r in caplog.records]}"
        assert all(r.levelno == logging.ERROR for r in error_records)

    def test_builds_generic_error_event(self):
        """Generic exceptions produce a sanitized error event — internal details are not forwarded."""
        error = RuntimeError("Something went wrong")

        event = _build_error_event(error, "test-call-id")

        assert event.get("type") == "error"
        assert event.get("error", {}).get("type") == "api_error"
        assert event.get("error", {}).get("message") == "An internal error occurred while processing the request."

    def test_builds_generic_error_event_logs_at_error(self, caplog):
        """A genuine proxy bug mid-stream must still be error-level and visible —
        the httpx.TransportError carve-out must not swallow real defects."""
        error = RuntimeError("Something went wrong")

        with caplog.at_level(logging.ERROR, logger="luthien_proxy.pipeline.anthropic_processor"):
            _build_error_event(error, "test-call-id")

        error_records = [r for r in caplog.records if "Mid-stream error" in r.message]
        assert error_records, f"expected a log record; got {[r.message for r in caplog.records]}"
        assert all(r.levelno == logging.ERROR for r in error_records)


class TestMidStreamErrorHandling:
    """Tests for mid-stream error handling in streaming responses."""

    @pytest.fixture
    def mock_policy(self):
        """Create a mock Anthropic policy."""
        return NoOpPolicy()

    @pytest.mark.asyncio
    async def test_mid_stream_api_error_emits_error_event(self, mock_policy):
        """Test that API errors mid-stream emit an error event instead of raising."""
        anthropic_body: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 1024,
            "stream": True,
        }

        mock_request = HttpxRequest("POST", "https://api.anthropic.com/v1/messages")
        mock_response = HttpxResponse(500, request=mock_request)
        api_error = AnthropicStatusError(
            message="Internal server error",
            response=mock_response,
            body=None,
        )

        async def failing_stream(req, extra_headers=None):
            yield RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_123",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": "claude-3-5-sonnet-20241022",
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            )
            raise api_error

        mock_client = MagicMock()
        mock_client.stream = failing_stream

        mock_fastapi_request = MagicMock()
        mock_fastapi_request.headers = {}
        mock_fastapi_request.method = "POST"
        mock_fastapi_request.url = MagicMock()
        mock_fastapi_request.url.path = "/v1/messages"
        mock_fastapi_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            response = await process_anthropic_request(
                request=mock_fastapi_request,
                policy=mock_policy,
                anthropic_client=mock_client,
                emitter=MagicMock(),
            )

            # Collect all events from the stream
            events = []
            async for chunk in response.body_iterator:
                events.append(chunk)

        # Verify we got the initial event plus an error event
        assert len(events) >= 2  # message_start, error
        last_event = events[-1]
        assert "event: error" in last_event
        assert '"type": "api_error"' in last_event
        assert "Internal server error" in last_event

    @pytest.mark.asyncio
    async def test_mid_stream_connection_error_emits_error_event(self, mock_policy):
        """Test that connection errors mid-stream emit an error event."""
        anthropic_body: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 1024,
            "stream": True,
        }

        mock_request = HttpxRequest("POST", "https://api.anthropic.com/v1/messages")
        connection_error = AnthropicConnectionError(request=mock_request)

        async def failing_stream(req, extra_headers=None):
            yield RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_123",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": "claude-3-5-sonnet-20241022",
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            )
            raise connection_error

        mock_client = MagicMock()
        mock_client.stream = failing_stream

        mock_fastapi_request = MagicMock()
        mock_fastapi_request.headers = {}
        mock_fastapi_request.method = "POST"
        mock_fastapi_request.url = MagicMock()
        mock_fastapi_request.url.path = "/v1/messages"
        mock_fastapi_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            response = await process_anthropic_request(
                request=mock_fastapi_request,
                policy=mock_policy,
                anthropic_client=mock_client,
                emitter=MagicMock(),
            )

            events = []
            async for chunk in response.body_iterator:
                events.append(chunk)

        last_event = events[-1]
        assert "event: error" in last_event
        assert '"type": "api_connection_error"' in last_event


class TestEmptyStreamErrorEvent:
    """Tests that empty streams yield an error event instead of silent HTTP 200."""

    @pytest.fixture
    def mock_policy(self):
        return _EmptyStreamPolicy()

    @pytest.mark.asyncio
    async def test_empty_stream_yields_error_event(self, mock_policy):
        """When a policy emits zero streaming events, the client gets an error event."""
        anthropic_body: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 1024,
            "stream": True,
        }

        async def empty_stream(req, extra_headers=None):
            # Yield nothing — simulates a backend that returns no events
            return
            yield  # make this an async generator

        mock_client = MagicMock()
        mock_client.stream = empty_stream

        mock_fastapi_request = MagicMock()
        mock_fastapi_request.headers = {}
        mock_fastapi_request.method = "POST"
        mock_fastapi_request.url = MagicMock()
        mock_fastapi_request.url.path = "/v1/messages"
        mock_fastapi_request.json = AsyncMock(return_value=anthropic_body)

        with patch("luthien_proxy.pipeline.anthropic_processor.tracer") as mock_tracer:
            mock_span = MagicMock()
            mock_tracer.start_as_current_span.return_value.__enter__ = MagicMock(return_value=mock_span)
            mock_tracer.start_as_current_span.return_value.__exit__ = MagicMock(return_value=False)

            response = await process_anthropic_request(
                request=mock_fastapi_request,
                policy=mock_policy,
                anthropic_client=mock_client,
                emitter=MagicMock(),
            )

            events = []
            async for chunk in response.body_iterator:
                events.append(chunk)

        # Should have at least one event: the error event
        assert len(events) >= 1
        last_event = events[-1]
        assert "event: error" in last_event
        assert '"type": "api_error"' in last_event
        assert "policy evaluation unavailable" in last_event


class TestHandleAnthropicError:
    """Tests for _handle_anthropic_error error classification.

    Regression test: Previously raised HTTPException with nested JSON detail
    and generic 'api_error' type for all errors, making auth failures unclear.
    Now raises BackendAPIError with proper error types.
    """

    def test_auth_error_raises_backend_api_error(self):
        """401 AuthenticationError should raise BackendAPIError with authentication_error type."""
        mock_response = HttpxResponse(
            status_code=401,
            request=HttpxRequest("POST", "https://api.anthropic.com/v1/messages"),
            json={"error": {"type": "authentication_error", "message": "Invalid API Key"}},
        )
        exc = AnthropicStatusError(
            message="Invalid API Key",
            response=mock_response,
            body={"error": {"type": "authentication_error", "message": "Invalid API Key"}},
        )

        with pytest.raises(BackendAPIError) as exc_info:
            _handle_anthropic_error(exc, "test-call")

        assert exc_info.value.status_code == 401
        assert exc_info.value.error_type == "authentication_error"
        assert "Invalid API Key" in exc_info.value.message

    def test_rate_limit_error_raises_backend_api_error(self):
        """429 RateLimitError should raise BackendAPIError with rate_limit_error type."""
        mock_response = HttpxResponse(
            status_code=429,
            request=HttpxRequest("POST", "https://api.anthropic.com/v1/messages"),
            json={"error": {"type": "rate_limit_error", "message": "Rate limited"}},
        )
        exc = AnthropicStatusError(
            message="Rate limited",
            response=mock_response,
            body={"error": {"type": "rate_limit_error", "message": "Rate limited"}},
        )

        with pytest.raises(BackendAPIError) as exc_info:
            _handle_anthropic_error(exc, "test-call")

        assert exc_info.value.status_code == 429
        assert exc_info.value.error_type == "rate_limit_error"

    def test_connection_error_raises_backend_api_error(self):
        """Connection errors should raise BackendAPIError with 502."""
        exc = AnthropicConnectionError(request=HttpxRequest("POST", "https://api.anthropic.com/v1/messages"))

        with pytest.raises(BackendAPIError) as exc_info:
            _handle_anthropic_error(exc, "test-call")

        assert exc_info.value.status_code == 502
        assert exc_info.value.error_type == "api_connection_error"

    def test_upstream_transport_error_raises_backend_api_error(self):
        """AnthropicUpstreamTransportError (raised by AnthropicClient when the
        actual upstream connection drops) should raise BackendAPIError with 502
        — previously this exception type wasn't classified at all in the
        non-streaming path and propagated as an unclassified 500
        (review finding on PR #814)."""
        exc = AnthropicUpstreamTransportError("peer closed connection")

        with pytest.raises(BackendAPIError) as exc_info:
            _handle_anthropic_error(exc, "test-call")

        assert exc_info.value.status_code == 502
        assert exc_info.value.error_type == "api_connection_error"

    def test_upstream_response_error_raises_backend_api_error(self):
        """A response the SDK couldn't assemble (e.g. tool input with a lone surrogate escape)
        is the backend's fault: 502, not an unclassified 500."""
        exc = AnthropicUpstreamResponseError("lone leading surrogate in hex escape at line 1 column 14")

        with pytest.raises(BackendAPIError) as exc_info:
            _handle_anthropic_error(exc, "test-call")

        assert exc_info.value.status_code == 502
        assert exc_info.value.error_type == "api_error"
        assert "surrogate" not in exc_info.value.message


class _InvalidStreamCompletePolicy:
    """Hook-based policy whose on_anthropic_stream_complete emits a full response dict (invalid for streaming)."""

    async def on_anthropic_request(self, request: AnthropicRequest, context: PolicyContext) -> AnthropicRequest:
        return request

    async def on_anthropic_response(self, response: AnthropicResponse, context: PolicyContext) -> AnthropicResponse:
        return response

    async def on_anthropic_stream_event(
        self, event: MessageStreamEvent, context: PolicyContext
    ) -> list[MessageStreamEvent]:
        return [event]

    async def on_anthropic_stream_complete(self, context: PolicyContext) -> list[AnthropicPolicyEmission]:
        return [
            {
                "id": "msg_invalid_streaming_emission",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "invalid streaming emission"}],
                "model": "claude-haiku-4-5",
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
        ]


class _EmptyStreamPolicy:
    """Hook-based policy that suppresses all streaming events (emits nothing)."""

    async def on_anthropic_request(self, request: AnthropicRequest, context: PolicyContext) -> AnthropicRequest:
        return request

    async def on_anthropic_response(self, response: AnthropicResponse, context: PolicyContext) -> AnthropicResponse:
        return response

    async def on_anthropic_stream_event(
        self, event: MessageStreamEvent, context: PolicyContext
    ) -> list[MessageStreamEvent]:
        return []  # suppress all events

    async def on_anthropic_stream_complete(self, context: PolicyContext) -> list[AnthropicPolicyEmission]:
        return []


class _GenericErrorPolicy:
    """Hook-based policy that raises a generic (non-Anthropic) exception in on_anthropic_request."""

    async def on_anthropic_request(self, request: AnthropicRequest, context: PolicyContext) -> AnthropicRequest:
        raise RuntimeError("policy logic failed unexpectedly")

    async def on_anthropic_response(self, response: AnthropicResponse, context: PolicyContext) -> AnthropicResponse:
        return response

    async def on_anthropic_stream_event(
        self, event: MessageStreamEvent, context: PolicyContext
    ) -> list[MessageStreamEvent]:
        return [event]

    async def on_anthropic_stream_complete(self, context: PolicyContext) -> list[AnthropicPolicyEmission]:
        return []


class TestExecutionPolicyRuntime:
    """Tests for execution-oriented Anthropic policy runtime."""

    @pytest.fixture
    def mock_request(self):
        request = MagicMock()
        request.headers = {}
        request.method = "POST"
        request.url = MagicMock()
        request.url.path = "/v1/messages"
        request.json = AsyncMock(
            return_value={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 64,
                "stream": False,
            }
        )
        return request

    @pytest.fixture
    def mock_emitter(self):
        return MagicMock()

    @pytest.fixture
    def mock_anthropic_client(self):
        client = MagicMock()
        client.complete = AsyncMock()
        client.stream = MagicMock()
        return client

    @pytest.mark.asyncio
    async def test_non_streaming_policy_can_proxy_backend_complete(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
    ):
        """Execution policy can call io.complete() and emit backend response."""
        backend_response: AnthropicResponse = {
            "id": "msg_backend_complete",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Backend complete response"}],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        mock_anthropic_client.complete = AsyncMock(return_value=backend_response)
        policy = NoOpPolicy()

        response = await process_anthropic_request(
            request=mock_request,
            policy=policy,
            anthropic_client=mock_anthropic_client,
            emitter=mock_emitter,
        )

        assert isinstance(response, JSONResponse)
        payload = response.body.decode()
        assert "msg_backend_complete" in payload
        assert "Backend complete response" in payload
        mock_anthropic_client.complete.assert_awaited_once()
        mock_anthropic_client.stream.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response_id", ["chatcmpl-123", "3f2b8c1e-0000-4000-8000-000000000000", ""])
    async def test_non_streaming_response_keeps_an_upstream_id_without_msg_prefix(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
        response_id,
    ):
        """Anthropic-compatible upstreams may use their own message ids."""
        mock_anthropic_client.complete = AsyncMock(
            return_value={
                "id": response_id,
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "Backend complete response"}],
                "model": DEFAULT_TEST_MODEL,
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        )

        response = await process_anthropic_request(
            request=mock_request,
            policy=NoOpPolicy(),
            anthropic_client=mock_anthropic_client,
            emitter=mock_emitter,
        )

        assert response.status_code == 200
        payload = json.loads(response.body)
        assert payload["id"] == response_id
        assert payload["content"] == [{"type": "text", "text": "Backend complete response"}]

    @pytest.mark.asyncio
    async def test_non_streaming_blocked_tool_call_with_an_upstream_id_without_msg_prefix(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
    ):
        mock_anthropic_client.complete = AsyncMock(
            return_value={
                "id": "chatcmpl-123",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "docker compose down"}}
                ],
                "model": DEFAULT_TEST_MODEL,
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        )

        response = await process_anthropic_request(
            request=mock_request,
            policy=DogfoodSafetyPolicy(),
            anthropic_client=mock_anthropic_client,
            emitter=mock_emitter,
        )

        assert response.status_code == 200
        payload = json.loads(response.body)
        assert [block["type"] for block in payload["content"]] == ["text"]
        assert "BLOCKED" in payload["content"][0]["text"]
        assert payload["stop_reason"] == "end_turn"

    @pytest.mark.asyncio
    async def test_streaming_policy_can_proxy_backend_stream(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
    ):
        """Execution policy can call io.stream() and emit backend stream events."""
        mock_request.json = AsyncMock(
            return_value={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 64,
                "stream": True,
            }
        )

        async def backend_stream() -> AsyncIterator[RawMessageStartEvent | RawMessageStopEvent]:
            yield RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_backend_stream",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            )
            yield RawMessageStopEvent(type="message_stop")

        mock_anthropic_client.stream = MagicMock(return_value=backend_stream())
        policy = NoOpPolicy()

        response = await process_anthropic_request(
            request=mock_request,
            policy=policy,
            anthropic_client=mock_anthropic_client,
            emitter=mock_emitter,
        )

        assert isinstance(response, FastAPIStreamingResponse)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)

        full_stream = "".join(chunks)
        assert "event: message_start" in full_stream
        assert "msg_backend_stream" in full_stream
        assert "event: message_stop" in full_stream
        mock_anthropic_client.stream.assert_called_once()
        mock_anthropic_client.complete.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_streaming_policy_complete_error_raises_backend_api_error(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
    ):
        """Errors raised by io.complete() should propagate as BackendAPIError."""
        mock_httpx_request = HttpxRequest("POST", "https://api.anthropic.com/v1/messages")
        mock_httpx_response = HttpxResponse(500, request=mock_httpx_request)
        mock_anthropic_client.complete = AsyncMock(
            side_effect=AnthropicStatusError(
                message="backend failed",
                response=mock_httpx_response,
                body={"error": {"type": "api_error", "message": "backend failed"}},
            )
        )
        policy = NoOpPolicy()

        with pytest.raises(BackendAPIError) as exc_info:
            await process_anthropic_request(
                request=mock_request,
                policy=policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        assert exc_info.value.status_code == 500
        assert exc_info.value.error_type == "api_error"

    @pytest.mark.asyncio
    async def test_non_streaming_generic_policy_exception_returns_500(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
    ):
        """Generic (non-Anthropic) policy exceptions in non-streaming mode raise BackendAPIError(500).

        Previously, non-Anthropic exceptions propagated as raw exceptions, potentially
        leaking internal details to the client. Now they are always caught and converted
        to a safe 500 BackendAPIError.
        """
        policy = _GenericErrorPolicy()

        with pytest.raises(BackendAPIError) as exc_info:
            await process_anthropic_request(
                request=mock_request,
                policy=policy,
                anthropic_client=mock_anthropic_client,
                emitter=mock_emitter,
            )

        assert exc_info.value.status_code == 500
        assert exc_info.value.error_type == "api_error"
        # Internal details must not be exposed
        assert "policy logic failed" not in exc_info.value.message

    @pytest.mark.asyncio
    async def test_streaming_generic_policy_exception_sanitizes_error_event(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
    ):
        """Generic policy exceptions in streaming mode emit a sanitized SSE error event.

        Raw exception messages must not be forwarded to the client — internal details
        (stack traces, connection strings, etc.) should only appear in server logs.
        """
        mock_request.json = AsyncMock(
            return_value={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 64,
                "stream": True,
            }
        )
        policy = _GenericErrorPolicy()

        response = await process_anthropic_request(
            request=mock_request,
            policy=policy,
            anthropic_client=mock_anthropic_client,
            emitter=mock_emitter,
        )

        assert isinstance(response, FastAPIStreamingResponse)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        full_stream = "".join(chunks)

        assert "event: error" in full_stream
        # Internal exception message must not reach the client
        assert "policy logic failed" not in full_stream

    @pytest.mark.asyncio
    async def test_streaming_policy_emitting_full_response_yields_error_event(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
    ):
        """Policy emitting response objects via on_anthropic_stream_complete should produce error event."""
        mock_request.json = AsyncMock(
            return_value={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 64,
                "stream": True,
            }
        )

        async def _backend_stream():
            yield RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_test",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            )
            yield RawMessageStopEvent(type="message_stop")

        mock_anthropic_client.stream = MagicMock(return_value=_backend_stream())
        policy = _InvalidStreamCompletePolicy()

        response = await process_anthropic_request(
            request=mock_request,
            policy=policy,
            anthropic_client=mock_anthropic_client,
            emitter=mock_emitter,
        )

        assert isinstance(response, FastAPIStreamingResponse)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        full_stream = "".join(chunks)
        assert "event: error" in full_stream
        assert '"type": "api_error"' in full_stream

    @pytest.mark.asyncio
    async def test_exception_before_any_events_yields_exactly_one_error(
        self,
        mock_request,
        mock_emitter,
        mock_anthropic_client,
    ):
        """When a policy raises before emitting any events, the client gets exactly one error event.

        Regression: the finally block used to unconditionally yield a second
        empty-stream error when emitted_any was False, even though the except
        block had already yielded an error event for the exception.
        """
        mock_request.json = AsyncMock(
            return_value={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 64,
                "stream": True,
            }
        )
        policy = _GenericErrorPolicy()

        response = await process_anthropic_request(
            request=mock_request,
            policy=policy,
            anthropic_client=mock_anthropic_client,
            emitter=mock_emitter,
        )

        assert isinstance(response, FastAPIStreamingResponse)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        full_stream = "".join(chunks)

        # Count "event: error" occurrences — must be exactly one
        error_count = full_stream.count("event: error")
        assert error_count == 1, f"Expected exactly 1 error event but found {error_count}. Full stream: {full_stream!r}"

    @pytest.mark.asyncio
    async def test_anthropic_beta_header_forwarded_to_upstream_client(
        self,
        mock_emitter,
        mock_anthropic_client,
    ):
        """anthropic-beta header from the client request is forwarded to the upstream API call."""
        beta_value = "prompt-caching-2024-07-31"
        mock_request = MagicMock()
        mock_request.headers = {"anthropic-beta": beta_value}
        mock_request.method = "POST"
        mock_request.url = MagicMock()
        mock_request.url.path = "/v1/messages"
        mock_request.json = AsyncMock(
            return_value={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 64,
                "stream": False,
            }
        )

        backend_response: AnthropicResponse = {
            "id": "msg_beta_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 1},
        }
        mock_anthropic_client.complete = AsyncMock(return_value=backend_response)
        policy = NoOpPolicy()

        await process_anthropic_request(
            request=mock_request,
            policy=policy,
            anthropic_client=mock_anthropic_client,
            emitter=mock_emitter,
        )

        mock_anthropic_client.complete.assert_awaited_once()
        call_kwargs = mock_anthropic_client.complete.call_args.kwargs
        assert call_kwargs.get("extra_headers") == {"anthropic-beta": beta_value}


class TestReconstructResponseFromStreamEvents:
    """Tests for _reconstruct_response_from_stream_events."""

    def _message_start(
        self, message_id: str = "msg_abc", model: str = DEFAULT_TEST_MODEL, input_tokens: int = 10
    ) -> RawMessageStartEvent:
        return RawMessageStartEvent(
            type="message_start",
            message={
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
            },
        )

    def test_reconstructs_simple_text_response(self):
        """Typical text streaming response is correctly reconstructed."""
        events = [
            self._message_start("msg_abc123", input_tokens=10),
            RawContentBlockStartEvent(type="content_block_start", index=0, content_block={"type": "text", "text": ""}),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=TextDelta(type="text_delta", text="Bucharest")
            ),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=TextDelta(type="text_delta", text=" is the capital.")
            ),
            RawContentBlockStopEvent(type="content_block_stop", index=0),
            RawMessageDeltaEvent(
                type="message_delta",
                delta={"stop_reason": "end_turn", "stop_sequence": None},
                usage={"output_tokens": 5},
            ),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert result["id"] == "msg_abc123"
        assert result["model"] == DEFAULT_TEST_MODEL
        assert result["role"] == "assistant"
        assert result["stop_reason"] == "end_turn"
        assert result["usage"]["input_tokens"] == 10
        assert result["usage"]["output_tokens"] == 5
        assert len(result["content"]) == 1
        assert result["content"][0]["type"] == "text"
        assert result["content"][0]["text"] == "Bucharest is the capital."

    def test_concatenates_multiple_text_deltas(self):
        """Multiple content_block_delta events for the same block are concatenated."""
        events = [
            self._message_start(),
            RawContentBlockStartEvent(type="content_block_start", index=0, content_block={"type": "text", "text": ""}),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=TextDelta(type="text_delta", text="Hello")
            ),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=TextDelta(type="text_delta", text=", ")
            ),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=TextDelta(type="text_delta", text="world")
            ),
            RawContentBlockStopEvent(type="content_block_stop", index=0),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert result["content"][0]["text"] == "Hello, world"

    def test_returns_none_without_message_start(self):
        """Returns None when stream lacked a message_start event (e.g., errored early)."""
        events = [RawMessageStopEvent(type="message_stop")]

        result = _reconstruct_response_from_stream_events(events)

        assert result is None

    def test_empty_events_returns_none(self):
        """Returns None for an empty event list."""
        assert _reconstruct_response_from_stream_events([]) is None

    def test_includes_cache_tokens_from_message_start_when_present(self):
        events = [
            RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_abc",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 0,
                        "cache_creation_input_tokens": 100,
                        "cache_read_input_tokens": 50,
                    },
                },
            ),
            RawMessageDeltaEvent(
                type="message_delta",
                delta={"stop_reason": "end_turn", "stop_sequence": None},
                usage={"output_tokens": 5},
            ),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert result["usage"]["cache_creation_input_tokens"] == 100
        assert result["usage"]["cache_read_input_tokens"] == 50

    def test_omits_cache_tokens_when_absent(self):
        events = [
            self._message_start(input_tokens=10),
            RawMessageDeltaEvent(
                type="message_delta",
                delta={"stop_reason": "end_turn", "stop_sequence": None},
                usage={"output_tokens": 5},
            ),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert "cache_creation_input_tokens" not in result["usage"]
        assert "cache_read_input_tokens" not in result["usage"]

    def test_includes_only_present_cache_field(self):
        events = [
            RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_abc",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 0, "cache_read_input_tokens": 50},
                },
            ),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert result["usage"]["cache_read_input_tokens"] == 50
        assert "cache_creation_input_tokens" not in result["usage"]

    def test_cache_tokens_from_message_delta_override_message_start(self):
        events = [
            RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_abc",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 0, "cache_read_input_tokens": 50},
                },
            ),
            RawMessageDeltaEvent(
                type="message_delta",
                delta={"stop_reason": "end_turn", "stop_sequence": None},
                usage={"output_tokens": 5, "cache_read_input_tokens": 75},
            ),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert result["usage"]["cache_read_input_tokens"] == 75

    def test_captures_thinking_text_and_signature(self):
        """A streamed thinking block lands in history with its text and signature.

        Without this, a reasoning-extraction session captured through the proxy has no
        same-run ground truth: the response looks healthy but carries no trace.
        """
        events = [
            self._message_start("msg_think", input_tokens=7),
            RawContentBlockStartEvent(
                type="content_block_start",
                index=0,
                content_block={"type": "thinking", "thinking": "", "signature": ""},
            ),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=ThinkingDelta(type="thinking_delta", thinking="step one")
            ),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=ThinkingDelta(type="thinking_delta", thinking=" step two")
            ),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=SignatureDelta(type="signature_delta", signature="SIGVALUE")
            ),
            RawContentBlockStopEvent(type="content_block_stop", index=0),
            RawMessageDeltaEvent(
                type="message_delta",
                delta={"stop_reason": "end_turn", "stop_sequence": None},
                usage={"output_tokens": 4},
            ),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert len(result["content"]) == 1
        assert result["content"][0]["type"] == "thinking"
        assert result["content"][0]["thinking"] == "step one step two"
        assert result["content"][0]["signature"] == "SIGVALUE"

    def test_preserves_thinking_before_text_in_block_order(self):
        """Reasoning blocks keep their index order ahead of the visible answer."""
        events = [
            self._message_start(),
            RawContentBlockStartEvent(
                type="content_block_start",
                index=0,
                content_block={"type": "thinking", "thinking": "", "signature": ""},
            ),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=0, delta=ThinkingDelta(type="thinking_delta", thinking="reasoned")
            ),
            RawContentBlockStopEvent(type="content_block_stop", index=0),
            RawContentBlockStartEvent(type="content_block_start", index=1, content_block={"type": "text", "text": ""}),
            RawContentBlockDeltaEvent(
                type="content_block_delta", index=1, delta=TextDelta(type="text_delta", text="answer")
            ),
            RawContentBlockStopEvent(type="content_block_stop", index=1),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert [block["type"] for block in result["content"]] == ["thinking", "text"]
        assert result["content"][0]["thinking"] == "reasoned"
        assert result["content"][1]["text"] == "answer"

    def test_captures_redacted_thinking_payload(self):
        """A redacted_thinking block keeps its opaque data rather than vanishing."""
        events = [
            self._message_start(),
            RawContentBlockStartEvent(
                type="content_block_start",
                index=0,
                content_block={"type": "redacted_thinking", "data": "OPAQUEPAYLOAD"},
            ),
            RawContentBlockStopEvent(type="content_block_stop", index=0),
            RawMessageStopEvent(type="message_stop"),
        ]

        result = _reconstruct_response_from_stream_events(events)

        assert result is not None
        assert len(result["content"]) == 1
        assert result["content"][0]["type"] == "redacted_thinking"
        assert result["content"][0]["data"] == "OPAQUEPAYLOAD"

    def _reconstruct_single_block(self, start_block: dict, *deltas) -> dict:
        """Reconstruct one block whose start event comes through the SDK's lenient parsing, as upstream events do."""
        events = [
            self._message_start(),
            construct_type(
                type_=RawMessageStreamEvent,
                value={"type": "content_block_start", "index": 0, "content_block": start_block},
            ),
            *[RawContentBlockDeltaEvent(type="content_block_delta", index=0, delta=delta) for delta in deltas],
            RawContentBlockStopEvent(type="content_block_stop", index=0),
            RawMessageStopEvent(type="message_stop"),
        ]
        result = _reconstruct_response_from_stream_events(events)
        assert result is not None
        assert len(result["content"]) == 1
        return dict(result["content"][0])

    def test_text_from_start_event_comes_before_deltas(self):
        block = self._reconstruct_single_block(
            {"type": "text", "text": "secret start"}, TextDelta(type="text_delta", text=" and delta")
        )

        assert block["text"] == "secret start and delta"

    def test_thinking_and_signature_from_start_event(self):
        block = self._reconstruct_single_block(
            {"type": "thinking", "thinking": "planned", "signature": "SIG0"},
            ThinkingDelta(type="thinking_delta", thinking=" more"),
        )

        assert block["thinking"] == "planned more"
        assert block["signature"] == "SIG0"

    def test_tool_input_from_start_event_without_deltas(self):
        block = self._reconstruct_single_block(
            {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "/etc"}}
        )

        assert block["input"] == {"path": "/etc"}

    def test_tool_input_deltas_replace_start_event_input(self):
        block = self._reconstruct_single_block(
            {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "/etc"}},
            InputJSONDelta(type="input_json_delta", partial_json='{"path": '),
            InputJSONDelta(type="input_json_delta", partial_json='"/tmp"}'),
        )

        assert block["input"] == {"path": "/tmp"}

    @pytest.mark.parametrize(
        ("start_block", "delta", "expected"),
        [
            ({"type": "text", "text": None}, TextDelta(type="text_delta", text="after"), {"text": "after"}),
            ({"type": "text", "text": 123}, TextDelta(type="text_delta", text="after"), {"text": "after"}),
            ({"type": "text"}, TextDelta(type="text_delta", text="after"), {"text": "after"}),
            (
                {"type": "thinking", "thinking": None, "signature": 7},
                ThinkingDelta(type="thinking_delta", thinking="after"),
                {"thinking": "after", "signature": ""},
            ),
            (
                {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": "not an object"},
                None,
                {"input": {}},
            ),
        ],
    )
    def test_malformed_start_content_is_ignored(self, start_block, delta, expected):
        """A hostile upstream must not break recording by sending the wrong types."""
        block = self._reconstruct_single_block(start_block, *([delta] if delta else []))

        assert {key: block[key] for key in expected} == expected


class TestBuildUsage:
    def test_required_fields_only(self):
        result = build_usage(10, 20)
        assert result == {"input_tokens": 10, "output_tokens": 20}
        assert "cache_creation_input_tokens" not in result
        assert "cache_read_input_tokens" not in result

    def test_all_fields(self):
        result = build_usage(10, 20, cache_creation_input_tokens=100, cache_read_input_tokens=50)
        assert result["input_tokens"] == 10
        assert result["output_tokens"] == 20
        assert result["cache_creation_input_tokens"] == 100
        assert result["cache_read_input_tokens"] == 50

    def test_only_one_cache_field(self):
        result = build_usage(5, 10, cache_read_input_tokens=30)
        assert result["cache_read_input_tokens"] == 30
        assert "cache_creation_input_tokens" not in result

    def test_none_cache_fields_omitted(self):
        result = build_usage(5, 10, cache_creation_input_tokens=None, cache_read_input_tokens=None)
        assert "cache_creation_input_tokens" not in result
        assert "cache_read_input_tokens" not in result


class TestStreamingResponseRecording:
    """Tests that streaming responses are saved to conversation_events."""

    @pytest.fixture
    def mock_request(self):
        request = MagicMock()
        request.headers = {}
        request.method = "POST"
        request.url = MagicMock()
        request.url.path = "/v1/messages"
        request.json = AsyncMock(
            return_value={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Ce a zis vulpea?"}],
                "max_tokens": 64,
                "stream": True,
            }
        )
        return request

    @pytest.fixture
    def mock_emitter(self):
        return MagicMock()

    @pytest.mark.asyncio
    async def test_streaming_response_emits_recorded_event(self, mock_request, mock_emitter):
        """Consuming a streaming response triggers transaction.streaming_response_recorded."""

        async def _backend_stream():
            yield RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_ring_ding",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 8, "output_tokens": 0},
                },
            )
            yield RawContentBlockStartEvent(
                type="content_block_start", index=0, content_block={"type": "text", "text": ""}
            )
            yield RawContentBlockDeltaEvent(
                type="content_block_delta",
                index=0,
                delta=TextDelta(type="text_delta", text="Ring-ding-ding!"),
            )
            yield RawContentBlockStopEvent(type="content_block_stop", index=0)
            yield RawMessageDeltaEvent(
                type="message_delta",
                delta={"stop_reason": "end_turn", "stop_sequence": None},
                usage={"output_tokens": 4},
            )
            yield RawMessageStopEvent(type="message_stop")

        mock_client = MagicMock()
        mock_client.complete = AsyncMock()
        mock_client.stream = MagicMock(return_value=_backend_stream())

        response = await process_anthropic_request(
            request=mock_request,
            policy=NoOpPolicy(),
            anthropic_client=mock_client,
            emitter=mock_emitter,
        )

        assert isinstance(response, FastAPIStreamingResponse)
        async for _ in response.body_iterator:
            pass

        event_types = [call.args[1] for call in mock_emitter.record.call_args_list]
        assert "transaction.streaming_response_recorded" in event_types

        recorded_call = next(
            call
            for call in mock_emitter.record.call_args_list
            if call.args[1] == "transaction.streaming_response_recorded"
        )
        payload = recorded_call.args[2]
        assert payload["final_response"]["id"] == "msg_ring_ding"
        assert payload["final_response"]["content"][0]["text"] == "Ring-ding-ding!"


class _StubIO:
    """Minimal IO stub for testing _run_policy_hooks directly."""

    def __init__(self, request: AnthropicRequest, response: AnthropicResponse | None = None, stream_events=None):
        self._request = request
        self._response = response
        self._stream_events = stream_events or []

    @property
    def request(self) -> AnthropicRequest:
        return self._request

    def set_request(self, request: AnthropicRequest) -> None:
        self._request = request

    @property
    def first_backend_response(self) -> AnthropicResponse | None:
        return self._response

    async def complete(self, request: AnthropicRequest | None = None) -> AnthropicResponse:
        assert self._response is not None
        return self._response

    async def stream(self, request: AnthropicRequest | None = None):
        for event in self._stream_events:
            yield event


class TestRunPolicyHooks:
    """Focused tests for _run_policy_hooks execution loop."""

    @pytest.mark.asyncio
    async def test_non_streaming_calls_request_and_response_hooks(self):
        """Non-streaming: on_anthropic_request then on_anthropic_response."""
        request: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
            "stream": False,
        }
        response: AnthropicResponse = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "hello"}],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        io = _StubIO(request=request, response=response)
        ctx = make_policy_context()

        emissions = []
        async for emission in _run_policy_hooks(NoOpPolicy(), io, ctx):
            emissions.append(emission)

        assert len(emissions) == 1
        assert emissions[0]["id"] == "msg_test"

    @pytest.mark.asyncio
    async def test_streaming_calls_stream_event_and_complete_hooks(self):
        """Streaming: on_anthropic_request, then stream events, then on_anthropic_stream_complete."""
        request: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
            "stream": True,
        }
        stream_events = [
            RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_stream",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            ),
            RawMessageStopEvent(type="message_stop"),
        ]
        io = _StubIO(request=request, stream_events=stream_events)
        ctx = make_policy_context()

        emissions = []
        async for emission in _run_policy_hooks(NoOpPolicy(), io, ctx):
            emissions.append(emission)

        assert len(emissions) == 2
        assert isinstance(emissions[0], RawMessageStartEvent)
        assert isinstance(emissions[1], RawMessageStopEvent)

    @pytest.mark.asyncio
    async def test_request_hook_transforms_are_applied(self):
        """Verify on_anthropic_request can modify the request before backend call."""

        class _AddMaxTokensPolicy:
            async def on_anthropic_request(self, request: AnthropicRequest, context: PolicyContext) -> AnthropicRequest:
                request["max_tokens"] = 999
                return request

            async def on_anthropic_response(
                self, response: AnthropicResponse, context: PolicyContext
            ) -> AnthropicResponse:
                return response

            async def on_anthropic_stream_event(
                self, event: MessageStreamEvent, context: PolicyContext
            ) -> list[MessageStreamEvent]:
                return [event]

            async def on_anthropic_stream_complete(self, context: PolicyContext) -> list[AnthropicPolicyEmission]:
                return []

        request: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
            "stream": False,
        }
        response: AnthropicResponse = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        io = _StubIO(request=request, response=response)
        ctx = make_policy_context()

        async for _ in _run_policy_hooks(_AddMaxTokensPolicy(), io, ctx):
            pass

        assert io.request["max_tokens"] == 999

    @pytest.mark.asyncio
    async def test_stream_complete_emissions_are_appended(self):
        """on_anthropic_stream_complete events are yielded after stream events."""

        class _AppendPolicy:
            async def on_anthropic_request(self, request: AnthropicRequest, context: PolicyContext) -> AnthropicRequest:
                return request

            async def on_anthropic_response(
                self, response: AnthropicResponse, context: PolicyContext
            ) -> AnthropicResponse:
                return response

            async def on_anthropic_stream_event(
                self, event: MessageStreamEvent, context: PolicyContext
            ) -> list[MessageStreamEvent]:
                return [event]

            async def on_anthropic_stream_complete(self, context: PolicyContext) -> list[AnthropicPolicyEmission]:
                return [RawMessageStopEvent(type="message_stop")]

        request: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
            "stream": True,
        }
        stream_events = [
            RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_s",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            ),
        ]
        io = _StubIO(request=request, stream_events=stream_events)
        ctx = make_policy_context()

        emissions = []
        async for emission in _run_policy_hooks(_AppendPolicy(), io, ctx):
            emissions.append(emission)

        assert len(emissions) == 2
        assert isinstance(emissions[0], RawMessageStartEvent)
        assert isinstance(emissions[1], RawMessageStopEvent)

    @pytest.mark.asyncio
    async def test_multi_serial_policy_ordering_through_hooks(self):
        """MultiSerialPolicy chains hooks in list order through _run_policy_hooks.

        Replaces the deleted TestMultiSerialAnthropicRunOrdering — verifies that
        [StringReplacement, AllCaps] produces the correct order: replace first,
        then uppercase.
        """
        from luthien_proxy.policies.all_caps_policy import AllCapsPolicy
        from luthien_proxy.policies.multi_serial_policy import MultiSerialPolicy
        from luthien_proxy.policies.string_replacement_policy import StringReplacementPolicy

        replacement = StringReplacementPolicy(config={"replacements": [["hello", "goodbye"]]})
        allcaps = AllCapsPolicy()
        pipeline = MultiSerialPolicy.from_instances([replacement, allcaps])

        request: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 10,
            "stream": False,
        }
        response: AnthropicResponse = {
            "id": "msg_order",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "hello world"}],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }
        io = _StubIO(request=request, response=response)
        ctx = make_policy_context()

        emissions = []
        async for emission in _run_policy_hooks(pipeline, io, ctx):
            emissions.append(emission)

        assert len(emissions) == 1
        assert emissions[0]["content"][0]["text"] == "GOODBYE WORLD"


def _streaming_request() -> AnthropicRequest:
    return {
        "model": DEFAULT_TEST_MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 10,
        "stream": True,
    }


def _message_start() -> RawMessageStartEvent:
    return RawMessageStartEvent(
        type="message_start",
        message={
            "id": "msg_cleanup",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 0},
        },
    )


class _CleanupRecordingPolicy(AnthropicHookPolicy):
    """Passthrough policy that counts streaming cleanup hook calls."""

    def __init__(self, cleanup_error: Exception | None = None) -> None:
        self.cleanup_calls = 0
        self._cleanup_error = cleanup_error

    async def on_anthropic_streaming_policy_complete(self, context: PolicyContext) -> None:
        self.cleanup_calls += 1
        if self._cleanup_error is not None:
            raise self._cleanup_error


class _EndlessStreamIO(_StubIO):
    """Streams the given events, then waits forever like a stalled upstream."""

    async def stream(self, request: AnthropicRequest | None = None):
        for event in self._stream_events:
            yield event
        await asyncio.Event().wait()


class _FailingStreamIO(_StubIO):
    """Streams the given events, then fails like a dropped upstream connection."""

    async def stream(self, request: AnthropicRequest | None = None):
        for event in self._stream_events:
            yield event
        raise ConnectionError("upstream connection dropped")


class TestStreamingCleanupHook:
    """`_run_policy_hooks` calls `on_anthropic_streaming_policy_complete` however a stream ends."""

    @pytest.mark.asyncio
    async def test_runs_after_completed_stream(self):
        """Normal end of stream: hook runs once."""
        policy = _CleanupRecordingPolicy()
        io = _StubIO(request=_streaming_request(), stream_events=[_message_start()])

        emissions = [emission async for emission in _run_policy_hooks(policy, io, make_policy_context())]

        assert len(emissions) == 1
        assert policy.cleanup_calls == 1

    @pytest.mark.asyncio
    async def test_runs_when_consumer_closes_the_stream(self):
        """Client disconnect closes the generator mid-stream: hook runs once."""
        policy = _CleanupRecordingPolicy()
        io = _EndlessStreamIO(request=_streaming_request(), stream_events=[_message_start()])
        emissions = _run_policy_hooks(policy, io, make_policy_context())

        await emissions.__anext__()
        await emissions.aclose()

        assert policy.cleanup_calls == 1

    @pytest.mark.asyncio
    async def test_runs_when_consumer_is_cancelled(self):
        """The consuming task is cancelled while waiting on upstream: hook runs once."""
        policy = _CleanupRecordingPolicy()
        io = _EndlessStreamIO(request=_streaming_request(), stream_events=[_message_start()])
        first_emission = asyncio.Event()

        async def consume() -> None:
            async for _ in _run_policy_hooks(policy, io, make_policy_context()):
                first_emission.set()

        task = asyncio.create_task(consume())
        await first_emission.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert policy.cleanup_calls == 1

    @pytest.mark.asyncio
    async def test_runs_when_upstream_fails(self):
        """Upstream error mid-stream: hook runs once and the error still propagates."""
        policy = _CleanupRecordingPolicy()
        io = _FailingStreamIO(request=_streaming_request(), stream_events=[_message_start()])

        with pytest.raises(ConnectionError, match="upstream connection dropped"):
            async for _ in _run_policy_hooks(policy, io, make_policy_context()):
                pass

        assert policy.cleanup_calls == 1

    @pytest.mark.asyncio
    async def test_failing_hook_is_logged_and_stream_completes(self, caplog):
        """A hook error is logged; the stream's own outcome is unchanged."""
        policy = _CleanupRecordingPolicy(cleanup_error=RuntimeError("cleanup broke"))
        io = _StubIO(request=_streaming_request(), stream_events=[_message_start()])

        with caplog.at_level(logging.ERROR, logger="luthien_proxy.pipeline.anthropic_processor"):
            emissions = [emission async for emission in _run_policy_hooks(policy, io, make_policy_context())]

        assert len(emissions) == 1
        assert "Streaming policy cleanup hook failed" in caplog.text

    @pytest.mark.asyncio
    async def test_failing_hook_does_not_replace_upstream_error(self):
        """When both upstream and the hook fail, the upstream error is what propagates."""
        policy = _CleanupRecordingPolicy(cleanup_error=RuntimeError("cleanup broke"))
        io = _FailingStreamIO(request=_streaming_request(), stream_events=[_message_start()])

        with pytest.raises(ConnectionError):
            async for _ in _run_policy_hooks(policy, io, make_policy_context()):
                pass

    @pytest.mark.asyncio
    async def test_not_called_for_non_streaming(self):
        """The streaming cleanup hook belongs to streaming requests only."""
        policy = _CleanupRecordingPolicy()
        response: AnthropicResponse = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "hello"}],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        io = _StubIO(request={**_streaming_request(), "stream": False}, response=response)

        async for _ in _run_policy_hooks(policy, io, make_policy_context()):
            pass

        assert policy.cleanup_calls == 0

    @pytest.mark.asyncio
    async def test_disconnect_cancels_simple_llm_judges_in_a_chain(self):
        """Starlette-style disconnect (anyio cancel scope) cancels the pending judges of a chained SimpleLLM.

        anyio re-delivers the cancellation at every await during cleanup, so
        the cancel must not depend on an await succeeding.
        """
        import anyio
        from tests.luthien_proxy.unit_tests.policies.anthropic_event_builders import (
            block_stop,
            message_delta,
            tool_delta,
            tool_start,
        )

        from luthien_proxy.policies.simple_llm_policy import SimpleLLMPolicy
        from luthien_proxy.policies.simple_llm_utils import JudgeAction, SimpleLLMJudgeConfig

        config = SimpleLLMJudgeConfig(instructions="x", on_error="block", inference_provider="user_credentials")
        first, second = SimpleLLMPolicy(config), SimpleLLMPolicy(config)
        slow_judges_started = 0
        slow_judges_cancelled = 0
        both_slow_judges_started = asyncio.Event()

        async def passing_judge(_descriptor, _prev, _ctx):
            return JudgeAction(action="pass")

        async def slow_judge(_descriptor, _prev, _ctx):
            nonlocal slow_judges_started, slow_judges_cancelled
            slow_judges_started += 1
            if slow_judges_started == 2:
                both_slow_judges_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                slow_judges_cancelled += 1
                raise
            return JudgeAction(action="pass")

        events = [_message_start()]
        for idx in (0, 1):
            events += [tool_start(idx), tool_delta("{}", idx), block_stop(idx)]
        events.append(message_delta("tool_use"))
        io = _EndlessStreamIO(request=_streaming_request(), stream_events=events)
        chain = MultiSerialPolicy.from_instances([first, second])

        async def consume() -> None:
            async for _ in _run_policy_hooks(chain, io, make_policy_context()):
                pass

        with (
            patch.object(first, "_judge_block", new=AsyncMock(side_effect=passing_judge)),
            patch.object(second, "_judge_block", new=AsyncMock(side_effect=slow_judge)),
        ):
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(consume)
                await both_slow_judges_started.wait()
                task_group.cancel_scope.cancel()
            await asyncio.sleep(0)

        assert slow_judges_started == 2
        assert slow_judges_cancelled == 2


class TestAnthropicPolicyIOBuffering:
    """Tests for _AnthropicPolicyIO raw event buffering behaviour."""

    def _make_io(self, *, is_streaming: bool) -> _AnthropicPolicyIO:
        request: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "hi"}],
        }
        return _AnthropicPolicyIO(
            initial_request=request,
            anthropic_client=MagicMock(),
            emitter=MagicMock(),
            call_id="test-call",
            session_id=None,
            user_id=None,
            request_log_recorder=MagicMock(),
            is_streaming=is_streaming,
        )

    def test_buffer_raw_events_false_when_streaming(self):
        """Streaming requests should NOT buffer raw events (memory optimisation)."""
        io = self._make_io(is_streaming=True)
        assert io._buffer_raw_events is False

    def test_buffer_raw_events_true_when_not_streaming(self):
        """Non-streaming requests should buffer raw events for response reconstruction."""
        io = self._make_io(is_streaming=False)
        assert io._buffer_raw_events is True

    def test_raw_backend_events_starts_empty(self):
        """Raw backend events list starts empty regardless of streaming mode."""
        for streaming in (True, False):
            io = self._make_io(is_streaming=streaming)
            assert io._raw_backend_events == []

    def test_streaming_fallback_uses_accumulated_events(self):
        """When buffering is disabled (streaming), raw_events should come from
        accumulated_events, not from the empty _raw_backend_events list."""
        io = self._make_io(is_streaming=True)
        accumulated_events = [MagicMock(spec=MessageStreamEvent)]

        # This mirrors the logic in the streaming response path
        raw_events = accumulated_events if not io._buffer_raw_events else io._raw_backend_events
        assert raw_events is accumulated_events

    def test_non_streaming_uses_raw_backend_events(self):
        """When buffering is enabled (non-streaming), raw_events should come
        from _raw_backend_events, even when it is empty."""
        io = self._make_io(is_streaming=False)
        accumulated_events = [MagicMock(spec=MessageStreamEvent)]

        raw_events = accumulated_events if not io._buffer_raw_events else io._raw_backend_events
        assert raw_events is io._raw_backend_events


class TestStreamingWebhookGate:
    """Tests for the streaming webhook fire gate (streaming completion gate).

    Drives _handle_execution_streaming directly with a mock emissions iterator
    and asserts whether webhook_sender.fire_and_forget was called and with
    what success/http_status. Locks in the
    `stream_completed or caught_exception or not emitted_any` matrix.
    """

    @staticmethod
    async def _drain(response: FastAPIStreamingResponse) -> list[bytes]:
        """Iterate the streaming response body to completion and collect chunks."""
        chunks: list[bytes] = []
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode())
        return chunks

    @staticmethod
    def _make_event() -> MessageStreamEvent:
        """Build a minimal valid MessageStreamEvent for streaming."""
        return RawContentBlockDeltaEvent(
            type="content_block_delta",
            index=0,
            delta=TextDelta(type="text_delta", text="hi"),
        )

    @staticmethod
    def _make_deps():
        """Return (io, span, ctx, recorder, emitter) mocks for the streaming function."""
        io = MagicMock()
        io.request = {"model": "claude-test"}
        io.ensure_request_recorded = MagicMock()
        io._buffer_raw_events = False
        io._raw_backend_events = []

        span = MagicMock()
        ctx = MagicMock()
        ctx.session_id = "sess-1"
        ctx.response_summary = None
        ctx.record_event = MagicMock()
        recorder = MagicMock()
        emitter = MagicMock()
        return io, span, ctx, recorder, emitter

    @pytest.mark.asyncio
    async def test_normal_completion_fires_with_success_true(self):
        """Stream completes normally → webhook fires with success=True, http_status=200."""
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            yield self._make_event()

        io, span, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-1",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        await self._drain(response)

        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is True
        assert kwargs["http_status"] == 200
        assert kwargs["is_streaming"] is True

    @pytest.mark.asyncio
    async def test_mid_stream_exception_fires_with_success_false(self):
        """Policy raises mid-stream → webhook fires with success=False, http_status=500."""
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            yield self._make_event()
            raise RuntimeError("policy boom")

        io, span, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-2",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        await self._drain(response)

        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["http_status"] == 500

    @pytest.mark.asyncio
    async def test_mid_stream_upstream_transport_error_fires_with_503(self):
        """AnthropicUpstreamTransportError mid-stream → error event classified as
        api_connection_error, webhook AND request-log status 503 — the same
        upstream-network bucket as AnthropicConnectionError, not a proxy 500.

        Regression for the finding that this exception type fell through to
        the generic `else: final_status = 500` branch, misclassifying an
        Anthropic-side network outage as a proxy bug in the completion
        webhook and request-log rows.
        """
        from luthien_proxy.llm.anthropic_client import AnthropicUpstreamTransportError
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        transport_error = AnthropicUpstreamTransportError("peer closed connection without sending complete message")

        async def emissions():
            yield self._make_event()
            raise transport_error

        io, span, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-transport-error",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        chunks = await self._drain(response)

        # Emitted error event is classified as api_connection_error (_build_error_event).
        body_text = b"".join(chunks).decode()
        assert "event: error" in body_text
        assert '"type": "api_connection_error"' in body_text

        # Webhook AND request-log both record the upstream-network status, not 500.
        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["http_status"] == 503
        recorder.record_inbound_response.assert_called_once_with(
            status=503, error="An error occurred while connecting to the API."
        )
        recorder.record_outbound_response.assert_called_once_with(
            status=503, error="An error occurred while connecting to the API."
        )

    @pytest.mark.asyncio
    async def test_empty_stream_fires_with_success_false_500(self):
        """Policy emits nothing → empty-stream branch fires with success=False, http_status=500."""
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            return
            yield  # unreachable but makes this an async generator

        io, span, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-3",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        await self._drain(response)

        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["http_status"] == 500

    @pytest.mark.asyncio
    async def test_empty_stream_is_recorded_with_the_error_the_client_got(self):
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            return
            yield

        io, span, ctx, recorder, emitter = self._make_deps()
        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-empty-log",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            request_start_time=0.0,
        )
        chunks = await self._drain(response)

        error = recorder.record_inbound_response.call_args.kwargs["error"]
        assert recorder.record_inbound_response.call_args.kwargs["status"] == 500
        assert error and error in b"".join(chunks).decode()

    @pytest.mark.asyncio
    async def test_client_disconnect_after_emission_does_not_fire(self):
        """Client disconnects after emitting events → webhook is suppressed (no false success).

        Regression for the bug class: the previous gate (`final_status == 200`)
        would fire with success=200 because CancelledError/GeneratorExit bypass
        the `except Exception` block, leaving final_status at its initial 200.
        """
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            yield self._make_event()
            yield self._make_event()
            yield self._make_event()

        io, span, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-4",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )

        # Simulate client disconnect by closing the body iterator after one chunk.
        chunks: list[bytes] = []
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode())
            await response.body_iterator.aclose()
            break

        webhook.fire_and_forget.assert_not_called()

    @pytest.mark.asyncio
    async def test_mid_stream_exception_with_no_events_fires_with_request_model_fallback(self):
        """Exception before any emission → reconstructed is None → model falls back to request.

        Locks in the model fallback chain in _fire_webhook_for_completion when
        accumulated_events is empty (no reconstruction possible).
        """
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            raise RuntimeError("policy boom before any emit")
            yield  # unreachable

        io, span, ctx, recorder, emitter = self._make_deps()
        io.request = {"model": "claude-from-request"}
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-empty-exc",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        await self._drain(response)

        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["http_status"] == 500
        assert kwargs["model"] == "claude-from-request"  # fell back to request.model
        assert kwargs["input_tokens"] == 0
        assert kwargs["output_tokens"] == 0

    @pytest.mark.asyncio
    async def test_cancelled_after_emission_does_not_fire(self):
        """CancelledError raised after emitting events suppresses the webhook.

        Symmetric to the existing GeneratorExit-via-aclose disconnect test —
        both BaseException subclasses bypass `except Exception`, leave
        emitted_any=True / stream_completed=False / caught_exception=False,
        and the gate evaluates to False. Locks in that the cancelled flag
        doesn't accidentally re-enable a fire on this path.
        """
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            yield self._make_event()
            raise asyncio.CancelledError()

        io, span, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-cancel-after-emit",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        with pytest.raises(asyncio.CancelledError):
            async for _ in response.body_iterator:
                pass

        webhook.fire_and_forget.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancelled_before_emission_fires_with_499(self):
        """CancelledError before any emission → success=False, http_status=499 (not 500).

        Regression: previously misclassified as empty-stream and reported 500
        with a yielded error event to a client that had likely disconnected.
        """
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            raise asyncio.CancelledError()
            yield  # unreachable

        io, span, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-cancel-stream",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        with pytest.raises(asyncio.CancelledError):
            async for _ in response.body_iterator:
                pass

        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["http_status"] == 499

    @pytest.mark.asyncio
    async def test_disabled_webhook_no_fire(self):
        """webhook_sender.enabled=False → fire_and_forget is never called regardless of outcome."""
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            yield self._make_event()

        io, span, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = False
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-5",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        await self._drain(response)

        webhook.fire_and_forget.assert_not_called()


class TestNonStreamingWebhookErrorPath:
    """Non-streaming webhook now fires on error paths too (symmetric with streaming)."""

    @staticmethod
    def _make_deps():
        io = MagicMock()
        io.request = {"model": "claude-test"}
        io.first_backend_response = None
        io.ensure_request_recorded = MagicMock()
        ctx = MagicMock()
        ctx.session_id = "sess-1"
        ctx.record_event = MagicMock()
        recorder = MagicMock()
        emitter = MagicMock()
        return io, ctx, recorder, emitter

    @pytest.mark.asyncio
    async def test_success_path_fires_with_success_true(self):
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_non_streaming

        response_obj: AnthropicResponse = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": "claude-test",
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": build_usage(input_tokens=10, output_tokens=5),
        }

        async def emissions():
            yield response_obj

        io, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        result = await _handle_execution_non_streaming(
            emissions=emissions(),
            io=io,
            emitter=emitter,
            policy_ctx=ctx,
            call_id="call-1",
            request_log_recorder=recorder,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        assert isinstance(result, JSONResponse)
        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is True
        assert kwargs["http_status"] == 200
        assert kwargs["is_streaming"] is False
        assert kwargs["input_tokens"] == 10
        assert kwargs["output_tokens"] == 5

    @pytest.mark.asyncio
    async def test_recorder_flush_failure_does_not_flip_success_to_false(self):
        """Regression: a recorder.flush() failure on the success path used to
        propagate to except Exception → final_status=500 → webhook reported
        success=False, http_status=500 for what was actually a successful
        response. The wrap-and-swallow now isolates the failure."""
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_non_streaming

        response_obj: AnthropicResponse = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": "claude-test",
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": build_usage(input_tokens=3, output_tokens=2),
        }

        async def emissions():
            yield response_obj

        io, ctx, recorder, emitter = self._make_deps()
        recorder.flush = MagicMock(side_effect=RuntimeError("recorder torn down"))
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        result = await _handle_execution_non_streaming(
            emissions=emissions(),
            io=io,
            emitter=emitter,
            policy_ctx=ctx,
            call_id="call-flush-failed",
            request_log_recorder=recorder,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        assert isinstance(result, JSONResponse)
        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        # Webhook should still report success=True/200 — the flush failure is
        # an audit-side problem, not a response-success problem.
        assert kwargs["success"] is True
        assert kwargs["http_status"] == 200

    @pytest.mark.asyncio
    async def test_cancelled_error_fires_with_499_not_contradictory_200(self):
        """CancelledError yields http_status=499, not 200/success=False contradiction.

        Regression: CancelledError is BaseException, bypasses except Exception.
        Previously left final_status at its initializer (200) while final_response
        stayed None, producing success=False, http_status=200 — a contradictory
        pair for downstream consumers indexing on either field.
        """
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_non_streaming

        async def emissions():
            raise asyncio.CancelledError()
            yield  # unreachable

        io, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        with pytest.raises(asyncio.CancelledError):
            await _handle_execution_non_streaming(
                emissions=emissions(),
                io=io,
                emitter=emitter,
                policy_ctx=ctx,
                call_id="call-cancel",
                request_log_recorder=recorder,
                webhook_sender=webhook,
                request_start_time=0.0,
            )

        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["http_status"] == 499

    @pytest.mark.asyncio
    async def test_error_path_fires_with_success_false(self):
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_non_streaming

        async def emissions():
            raise RuntimeError("policy boom")
            yield  # unreachable; makes this a generator

        io, ctx, recorder, emitter = self._make_deps()
        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        with pytest.raises(BackendAPIError) as exc:
            await _handle_execution_non_streaming(
                emissions=emissions(),
                io=io,
                emitter=emitter,
                policy_ctx=ctx,
                call_id="call-2",
                request_log_recorder=recorder,
                webhook_sender=webhook,
                request_start_time=0.0,
            )
        assert exc.value.status_code == 500

        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["http_status"] == 500
        # Usage is empty on the error path (we never got a response).
        assert kwargs["input_tokens"] == 0
        assert kwargs["output_tokens"] == 0


class TestNonStreamingRequestLogOnFailure:
    """A non-streaming call that fails is still written to the request log, with what the client was told."""

    @staticmethod
    async def _run(emissions, recorder):
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_non_streaming

        io, ctx, _, emitter = TestNonStreamingWebhookErrorPath._make_deps()
        return await _handle_execution_non_streaming(
            emissions=emissions,
            io=io,
            emitter=emitter,
            policy_ctx=ctx,
            call_id="call-log",
            request_log_recorder=recorder,
            request_start_time=0.0,
        )

    @pytest.mark.asyncio
    async def test_upstream_error_is_recorded_with_its_status_and_message(self):
        async def emissions():
            response = HttpxResponse(400, request=HttpxRequest("POST", "https://api.anthropic.com/v1/messages"))
            raise AnthropicStatusError(message="max_tokens is too large", response=response, body=None)
            yield

        recorder = MagicMock()
        with pytest.raises(BackendAPIError):
            await self._run(emissions(), recorder)

        recorder.record_inbound_response.assert_called_once_with(status=400, error="max_tokens is too large")
        recorder.record_outbound_response.assert_called_once_with(status=400, error="max_tokens is too large")
        recorder.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_policy_error_is_recorded_with_the_generic_message(self):
        async def emissions():
            raise RuntimeError("secret internal detail")
            yield

        recorder = MagicMock()
        with pytest.raises(BackendAPIError):
            await self._run(emissions(), recorder)

        status = recorder.record_inbound_response.call_args.kwargs["status"]
        error = recorder.record_inbound_response.call_args.kwargs["error"]
        assert status == 500
        assert "secret internal detail" not in error
        recorder.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_client_disconnect_is_recorded_as_499_without_error_text(self):
        async def emissions():
            raise asyncio.CancelledError()
            yield

        recorder = MagicMock()
        with pytest.raises(asyncio.CancelledError):
            await self._run(emissions(), recorder)

        recorder.record_inbound_response.assert_called_once_with(status=499, error=None)
        recorder.flush.assert_called_once()

    @pytest.mark.asyncio
    async def test_successful_call_is_recorded_once(self):
        response_obj: AnthropicResponse = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": "claude-test",
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": build_usage(input_tokens=1, output_tokens=1),
        }

        async def emissions():
            yield response_obj

        recorder = MagicMock()
        await self._run(emissions(), recorder)

        recorder.flush.assert_called_once()
        assert recorder.record_inbound_response.call_args.kwargs["status"] == 200

    @pytest.mark.asyncio
    async def test_recorder_failure_does_not_hide_the_original_error(self):
        async def emissions():
            raise RuntimeError("policy boom")
            yield

        recorder = MagicMock()
        recorder.flush = MagicMock(side_effect=RuntimeError("recorder torn down"))
        with pytest.raises(BackendAPIError) as exc:
            await self._run(emissions(), recorder)

        assert exc.value.status_code == 500


class TestWebhookFireIsolation:
    """Webhook fire isolated from later cleanup raising."""

    @pytest.mark.asyncio
    async def test_streaming_webhook_fires_even_if_recorder_flush_raises(self):
        """If recorder.flush() raises mid-cleanup, the webhook has already fired.

        Regression: previously the webhook fire sat after
        request_log_recorder.flush(). flush() raising would silently skip the
        webhook. Now webhook fires before recorder calls.
        """
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            yield RawContentBlockDeltaEvent(
                type="content_block_delta",
                index=0,
                delta=TextDelta(type="text_delta", text="hi"),
            )

        io = MagicMock()
        io.request = {"model": "claude-test"}
        io.ensure_request_recorded = MagicMock()
        io._buffer_raw_events = False
        io._raw_backend_events = []

        span = MagicMock()
        ctx = MagicMock()
        ctx.session_id = "sess-1"
        ctx.response_summary = None
        ctx.record_event = MagicMock()
        recorder = MagicMock()
        # recorder.flush runs AFTER webhook fire; it blowing up shouldn't
        # affect the already-dispatched webhook.
        recorder.flush = MagicMock(side_effect=RuntimeError("recorder torn down"))
        emitter = MagicMock()

        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock()

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-iso-1",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        # Recorder.flush() raise is now wrapped (R44.9 — symmetry with the
        # non-streaming wrap-and-swallow), so it doesn't propagate to the
        # body iterator. The original assertion was that the webhook fires
        # despite the failure; that property is preserved (and tightened
        # since the response generator no longer crashes either).
        async for _ in response.body_iterator:
            pass

        webhook.fire_and_forget.assert_called_once()
        kwargs = webhook.fire_and_forget.call_args.kwargs
        assert kwargs["success"] is True
        assert kwargs["http_status"] == 200

    @pytest.mark.asyncio
    async def test_webhook_fire_failure_does_not_break_cleanup(self):
        """If webhook.fire_and_forget itself raises, cleanup still completes."""
        from luthien_proxy.pipeline.anthropic_processor import _handle_execution_streaming

        async def emissions():
            yield RawContentBlockDeltaEvent(
                type="content_block_delta",
                index=0,
                delta=TextDelta(type="text_delta", text="hi"),
            )

        io = MagicMock()
        io.request = {"model": "claude-test"}
        io.ensure_request_recorded = MagicMock()
        io._buffer_raw_events = False
        io._raw_backend_events = []
        span = MagicMock()
        ctx = MagicMock()
        ctx.session_id = "sess-1"
        ctx.response_summary = None
        ctx.record_event = MagicMock()
        recorder = MagicMock()
        emitter = MagicMock()

        webhook = MagicMock()
        webhook.enabled = True
        webhook.fire_and_forget = MagicMock(side_effect=RuntimeError("webhook send blew up"))

        response = await _handle_execution_streaming(
            emissions=emissions(),
            io=io,
            call_id="call-iso-2",
            root_span=span,
            policy_ctx=ctx,
            request_log_recorder=recorder,
            emitter=emitter,
            webhook_sender=webhook,
            request_start_time=0.0,
        )
        # Should drain cleanly — _fire_webhook_for_completion suppresses
        # exceptions internally so the rest of the finally still runs.
        async for _ in response.body_iterator:
            pass

        webhook.fire_and_forget.assert_called_once()
        recorder.flush.assert_called()  # cleanup completed despite webhook failure


def _status_error(status_code: int, message: str = "bad request") -> AnthropicStatusError:
    """Build an AnthropicStatusError with the given status code."""
    response = HttpxResponse(
        status_code=status_code,
        request=HttpxRequest("POST", "https://api.anthropic.com/v1/messages"),
        json={"error": {"type": "invalid_request_error", "message": message}},
    )
    return AnthropicStatusError(
        message=message,
        response=response,
        body={"error": {"type": "invalid_request_error", "message": message}},
    )


class TestPassthroughFallback:
    """Tests for the opt-in passthrough fallback in _AnthropicPolicyIO.

    Design principle (Trello kRPRjGUx / PR #204): the proxy should never make
    things worse than direct API access. When a policy modification causes a
    request-shaped upstream 4xx, retry once with the original request —
    observably, and never in a way that overrides an intentional policy block.
    """

    ORIGINAL_REQUEST: AnthropicRequest = {
        "model": DEFAULT_TEST_MODEL,
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "hello"}],
    }

    RESPONSE: AnthropicResponse = {
        "id": "msg_fallback_ok",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "ok"}],
        "model": DEFAULT_TEST_MODEL,
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }

    def _make_io(
        self,
        *,
        enabled: bool,
        is_streaming: bool = False,
        client: MagicMock | None = None,
    ) -> tuple[_AnthropicPolicyIO, MagicMock, MagicMock]:
        """Build an _AnthropicPolicyIO with mock client + emitter.

        Returns (io, client, emitter). A fresh copy of ORIGINAL_REQUEST is
        used as the initial request so tests can mutate/replace it freely.
        """
        import copy as _copy

        client = client or MagicMock()
        emitter = MagicMock()
        io = _AnthropicPolicyIO(
            initial_request=_copy.deepcopy(self.ORIGINAL_REQUEST),
            anthropic_client=client,
            emitter=emitter,
            call_id="test-fallback-call",
            session_id="sess-fb",
            user_id=None,
            request_log_recorder=MagicMock(),
            is_streaming=is_streaming,
            passthrough_fallback_enabled=enabled,
        )
        return io, client, emitter

    def _modified_request(self) -> AnthropicRequest:
        return {
            "model": DEFAULT_TEST_MODEL,
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "POLICY-MODIFIED"}],
        }

    def _fallback_events(self, emitter: MagicMock) -> list:
        return [c for c in emitter.record.call_args_list if c.args[1] == "pipeline.passthrough_fallback"]

    # ── non-streaming ────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_modified_request_400_falls_back_to_original(self):
        """Modified request 400s -> original request forwarded, failure recorded."""
        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(side_effect=[_status_error(400), self.RESPONSE])

        response = await io.complete(self._modified_request())

        assert response == self.RESPONSE
        assert client.complete.call_count == 2
        # Second (fallback) call must carry the ORIGINAL unmodified request.
        retry_request = client.complete.call_args_list[1].args[0]
        assert retry_request == self.ORIGINAL_REQUEST
        # The policy failure is observable, not silently masked.
        fallback_events = self._fallback_events(emitter)
        assert len(fallback_events) == 1
        payload = fallback_events[0].args[2]
        assert payload["status_code"] == 400
        assert "bad request" in payload["error_message"]

    @pytest.mark.asyncio
    async def test_disabled_by_default_no_fallback(self):
        """With the flag off (default), the 400 propagates and no retry happens."""
        io, client, emitter = self._make_io(enabled=False)
        client.complete = AsyncMock(side_effect=_status_error(400))

        with pytest.raises(AnthropicStatusError):
            await io.complete(self._modified_request())

        assert client.complete.call_count == 1
        assert self._fallback_events(emitter) == []

    @pytest.mark.asyncio
    async def test_unmodified_request_no_fallback(self):
        """If the policy didn't change the request, a retry is pointless: direct
        API access would fail identically, so the error propagates."""
        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(side_effect=_status_error(400))

        with pytest.raises(AnthropicStatusError):
            await io.complete()  # io._request is untouched == original

        assert client.complete.call_count == 1
        assert self._fallback_events(emitter) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 403, 429, 500, 529])
    async def test_non_request_shaped_errors_never_fall_back(self, status_code: int):
        """Auth, rate-limit, and server errors are not caused by body
        modifications; retrying would waste load or mask credential issues."""
        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(side_effect=_status_error(status_code))

        with pytest.raises(AnthropicStatusError):
            await io.complete(self._modified_request())

        assert client.complete.call_count == 1
        assert self._fallback_events(emitter) == []

    @pytest.mark.asyncio
    async def test_fallback_retry_failure_propagates(self):
        """If the original request ALSO fails, the client sees exactly what
        direct API access would return — and the fallback event is still
        recorded so the policy failure is not lost."""
        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(
            side_effect=[_status_error(400, "modified bad"), _status_error(400, "original bad")]
        )

        with pytest.raises(AnthropicStatusError, match="original bad"):
            await io.complete(self._modified_request())

        assert client.complete.call_count == 2
        assert len(self._fallback_events(emitter)) == 1

    @pytest.mark.asyncio
    async def test_in_place_policy_mutation_is_detected(self):
        """Policies may mutate the request dict in place (same object). The
        deepcopy snapshot must still detect the modification and restore the
        pristine original."""
        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(side_effect=[_status_error(400), self.RESPONSE])

        # Simulate an in-place mutating policy: same dict object, nested edit.
        mutated = io.request
        mutated["messages"][0]["content"] = "POLICY-MODIFIED-IN-PLACE"
        io.set_request(mutated)

        response = await io.complete(mutated)

        assert response == self.RESPONSE
        retry_request = client.complete.call_args_list[1].args[0]
        assert retry_request["messages"][0]["content"] == "hello"
        assert len(self._fallback_events(emitter)) == 1

    # ── streaming ────────────────────────────────────────────────────────

    def _stream_events(self) -> list[MessageStreamEvent]:
        return [
            RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_stream_fb",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            ),
            RawMessageStopEvent(type="message_stop"),
        ]

    @pytest.mark.asyncio
    async def test_streaming_connect_failure_falls_back(self):
        """A 400 at stream connect (zero events yielded) falls back to
        streaming the original request."""
        ok_events = self._stream_events()

        async def failing_stream(request, extra_headers=None):
            raise _status_error(400)
            yield  # pragma: no cover — makes this an async generator

        async def ok_stream(request, extra_headers=None):
            for event in ok_events:
                yield event

        client = MagicMock()
        client.stream = MagicMock(side_effect=[failing_stream(None), ok_stream(None)])
        io, client, emitter = self._make_io(enabled=True, is_streaming=True, client=client)

        received = []
        async for event in io.stream(self._modified_request()):
            received.append(event)

        assert received == ok_events
        assert client.stream.call_count == 2
        retry_request = client.stream.call_args_list[1].args[0]
        assert retry_request == self.ORIGINAL_REQUEST
        assert len(self._fallback_events(emitter)) == 1

    @pytest.mark.asyncio
    async def test_streaming_mid_stream_error_never_falls_back(self):
        """Once events have flowed, re-sending would duplicate content for the
        policy/client. Mid-stream errors propagate (no mid-stream recovery)."""
        first_event = self._stream_events()[0]

        async def mid_stream_failure(request, extra_headers=None):
            yield first_event
            raise _status_error(400)

        client = MagicMock()
        client.stream = MagicMock(side_effect=[mid_stream_failure(None)])
        io, client, emitter = self._make_io(enabled=True, is_streaming=True, client=client)

        received = []
        with pytest.raises(AnthropicStatusError):
            async for event in io.stream(self._modified_request()):
                received.append(event)

        assert received == [first_event]
        assert client.stream.call_count == 1
        assert self._fallback_events(emitter) == []

    @pytest.mark.asyncio
    async def test_streaming_disabled_no_fallback(self):
        """Streaming path also honors the flag being off."""

        async def failing_stream(request, extra_headers=None):
            raise _status_error(400)
            yield  # pragma: no cover

        client = MagicMock()
        client.stream = MagicMock(side_effect=[failing_stream(None)])
        io, client, emitter = self._make_io(enabled=False, is_streaming=True, client=client)

        with pytest.raises(AnthropicStatusError):
            async for _ in io.stream(self._modified_request()):
                pass

        assert client.stream.call_count == 1
        assert self._fallback_events(emitter) == []

    # ── intentional blocks are not failures ──────────────────────────────

    @pytest.mark.asyncio
    async def test_intentional_response_block_is_untouched(self):
        """A policy that blocks by rewriting the response (the ToolCallJudge
        pattern) sees no upstream error, so fallback cannot fire: the blocked
        content reaches the client and the backend is called exactly once."""

        class _BlockingPolicy:
            async def on_anthropic_request(self, request: AnthropicRequest, context: PolicyContext) -> AnthropicRequest:
                return request

            async def on_anthropic_response(
                self, response: AnthropicResponse, context: PolicyContext
            ) -> AnthropicResponse:
                blocked = dict(response)
                blocked["content"] = [{"type": "text", "text": "BLOCKED by policy"}]
                return blocked  # type: ignore[return-value]

            async def on_anthropic_stream_event(
                self, event: MessageStreamEvent, context: PolicyContext
            ) -> list[MessageStreamEvent]:
                return [event]

            async def on_anthropic_stream_complete(self, context: PolicyContext) -> list[AnthropicPolicyEmission]:
                return []

        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(return_value=dict(self.RESPONSE))
        ctx = make_policy_context()

        emissions = []
        async for emission in _run_policy_hooks(_BlockingPolicy(), io, ctx):
            emissions.append(emission)

        assert len(emissions) == 1
        assert emissions[0]["content"][0]["text"] == "BLOCKED by policy"
        assert client.complete.call_count == 1
        assert self._fallback_events(emitter) == []

    @pytest.mark.asyncio
    async def test_policy_raised_error_is_not_a_fallback_trigger(self):
        """A policy that blocks by raising (fail-secure judge pattern) raises
        outside the backend-call site: the error propagates, the backend is
        never called, and no fallback fires."""

        class _RaisingPolicy:
            async def on_anthropic_request(self, request: AnthropicRequest, context: PolicyContext) -> AnthropicRequest:
                raise RuntimeError("blocked: policy rejected this request")

            async def on_anthropic_response(
                self, response: AnthropicResponse, context: PolicyContext
            ) -> AnthropicResponse:
                return response

            async def on_anthropic_stream_event(
                self, event: MessageStreamEvent, context: PolicyContext
            ) -> list[MessageStreamEvent]:
                return [event]

            async def on_anthropic_stream_complete(self, context: PolicyContext) -> list[AnthropicPolicyEmission]:
                return []

        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock()
        ctx = make_policy_context()

        with pytest.raises(RuntimeError, match="blocked"):
            async for _ in _run_policy_hooks(_RaisingPolicy(), io, ctx):
                pass

        client.complete.assert_not_called()
        assert self._fallback_events(emitter) == []

    def test_snapshot_only_taken_when_enabled(self):
        """No deepcopy cost on the default path: no-op stays no-op."""
        io_off, _, _ = self._make_io(enabled=False)
        io_on, _, _ = self._make_io(enabled=True)
        assert io_off._fallback_original_request is None
        assert io_on._fallback_original_request == self.ORIGINAL_REQUEST
        # The snapshot is an independent copy, not an alias.
        assert io_on._fallback_original_request is not io_on.request

    # ── audit record reflects what was actually sent ─────────────────────

    def _events(self, emitter: MagicMock, event_type: str) -> list[dict]:
        return [c.args[2] for c in emitter.record.call_args_list if c.args[1] == event_type]

    @pytest.mark.asyncio
    async def test_fallback_audit_record_names_original_as_sent(self):
        """After a fallback, transaction.request_recorded must name the ORIGINAL
        (what upstream accepted) as final_request, and record the rejected
        policy-modified request plus the 4xx that triggered the fallback."""
        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(side_effect=[_status_error(400, "modified bad"), self.RESPONSE])
        modified = self._modified_request()

        await io.complete(modified)

        recorded = self._events(emitter, "transaction.request_recorded")
        assert len(recorded) == 1, "exactly one transaction record per request"
        assert recorded[0]["final_request"] == self.ORIGINAL_REQUEST
        fallback_info = recorded[0]["passthrough_fallback"]
        assert fallback_info["status_code"] == 400
        assert "modified bad" in fallback_info["error_message"]
        assert fallback_info["rejected_request"] == modified
        # Both upstream attempts are visible as backend requests, in order.
        backend = self._events(emitter, "pipeline.backend_request")
        assert [b["payload"] for b in backend] == [modified, self.ORIGINAL_REQUEST]
        # The request log's outbound body is the one that actually succeeded.
        recorder = io._request_log_recorder
        assert recorder.record_outbound_request.call_args_list[-1].kwargs["body"] == self.ORIGINAL_REQUEST

    @pytest.mark.asyncio
    async def test_armed_but_no_fallback_records_modified_request(self):
        """Armed (flag on, modified) but the error is not fallback-eligible:
        the deferred record still lands, naming the modified request as sent."""
        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(side_effect=_status_error(429))
        modified = self._modified_request()

        with pytest.raises(AnthropicStatusError):
            await io.complete(modified)

        recorded = self._events(emitter, "transaction.request_recorded")
        assert len(recorded) == 1
        assert recorded[0]["final_request"] == modified
        assert "passthrough_fallback" not in recorded[0]

    @pytest.mark.asyncio
    async def test_armed_success_records_modified_request_once(self):
        """Armed path with no error: exactly one record naming the modified request."""
        io, client, emitter = self._make_io(enabled=True)
        client.complete = AsyncMock(return_value=self.RESPONSE)
        modified = self._modified_request()

        await io.complete(modified)

        recorded = self._events(emitter, "transaction.request_recorded")
        assert len(recorded) == 1
        assert recorded[0]["final_request"] == modified
        assert "passthrough_fallback" not in recorded[0]

    @pytest.mark.asyncio
    async def test_streaming_fallback_audit_record_names_original_as_sent(self):
        """Streaming variant of the audit-record fix."""
        ok_events = self._stream_events()

        async def failing_stream(request, extra_headers=None):
            raise _status_error(400)
            yield  # pragma: no cover

        async def ok_stream(request, extra_headers=None):
            for event in ok_events:
                yield event

        client = MagicMock()
        client.stream = MagicMock(side_effect=[failing_stream(None), ok_stream(None)])
        io, client, emitter = self._make_io(enabled=True, is_streaming=True, client=client)
        modified = self._modified_request()

        async for _ in io.stream(modified):
            pass

        recorded = self._events(emitter, "transaction.request_recorded")
        assert len(recorded) == 1
        assert recorded[0]["final_request"] == self.ORIGINAL_REQUEST
        assert recorded[0]["passthrough_fallback"]["rejected_request"] == modified

    @pytest.mark.asyncio
    async def test_streaming_armed_success_records_before_first_event(self):
        """Streaming armed path with no error: the deferred record is written
        when the first event arrives, before it is handed on."""
        ok_events = self._stream_events()

        async def ok_stream(request, extra_headers=None):
            for event in ok_events:
                yield event

        client = MagicMock()
        client.stream = MagicMock(side_effect=[ok_stream(None)])
        io, client, emitter = self._make_io(enabled=True, is_streaming=True, client=client)
        modified = self._modified_request()

        iterator = io.stream(modified)
        await iterator.__anext__()
        recorded = self._events(emitter, "transaction.request_recorded")
        assert len(recorded) == 1
        assert recorded[0]["final_request"] == modified
        async for _ in iterator:
            pass
        assert len(self._events(emitter, "transaction.request_recorded")) == 1


class _OptedInRequestRewriter(BasePolicy, AnthropicHookPolicy):
    """Test policy that rewrites requests and declares the edit safe to lose."""

    passthrough_fallback_safe = True

    async def on_anthropic_request(self, request: AnthropicRequest, context: PolicyContext) -> AnthropicRequest:
        rewritten = dict(request)
        rewritten["messages"] = [{"role": "user", "content": "cosmetic rewrite"}]
        return rewritten  # type: ignore[return-value]


class TestPassthroughFallbackPolicyGate:
    """Fallback must never undo a request-side safety edit (redaction, model
    restriction). Policies opt in; the default is fail-closed."""

    SECRET = "sk-live-SECRET-12345"

    def _settings(self, enabled: bool):
        return patch(
            "luthien_proxy.pipeline.anthropic_processor.get_settings",
            return_value=MagicMock(passthrough_fallback_enabled=enabled),
        )

    def _redactor(self) -> StringReplacementPolicy:
        return StringReplacementPolicy({"replacements": [[self.SECRET, ""]], "apply_to": "request"})

    def test_flag_off_disallows_even_opted_in_policy(self):
        with self._settings(False):
            assert _passthrough_fallback_allowed(_OptedInRequestRewriter()) is False

    def test_default_policy_is_fail_closed(self):
        with self._settings(True):
            assert _passthrough_fallback_allowed(self._redactor()) is False
            assert _passthrough_fallback_allowed(NoOpPolicy()) is False

    def test_opted_in_policy_allowed(self):
        with self._settings(True):
            assert _passthrough_fallback_allowed(_OptedInRequestRewriter()) is True

    def test_non_base_policy_is_fail_closed(self):
        with self._settings(True):
            assert _passthrough_fallback_allowed(MagicMock(spec=["on_anthropic_request"])) is False

    def test_chain_requires_every_sub_policy_to_opt_in(self):
        with self._settings(True):
            mixed = MultiSerialPolicy.from_instances([_OptedInRequestRewriter(), self._redactor()])
            assert _passthrough_fallback_allowed(mixed) is False
            # DogfoodSafetyPolicy (auto-composed in dogfood mode) never edits
            # requests and opts in, so it does not veto an opted-in chain.
            clean = MultiSerialPolicy.from_instances([DogfoodSafetyPolicy(), _OptedInRequestRewriter()])
            assert _passthrough_fallback_allowed(clean) is True

    def _io_for(self, policy: BasePolicy, request: AnthropicRequest) -> tuple[_AnthropicPolicyIO, MagicMock]:
        client = MagicMock()
        io = _AnthropicPolicyIO(
            initial_request=request,
            anthropic_client=client,
            emitter=MagicMock(),
            call_id="test-gate",
            session_id=None,
            user_id=None,
            request_log_recorder=MagicMock(),
            is_streaming=False,
            passthrough_fallback_enabled=_passthrough_fallback_allowed(policy),
        )
        return io, client

    @pytest.mark.asyncio
    async def test_redaction_plus_400_never_resends_secret(self):
        """Attack: the client crafts a message whose redaction leaves an empty
        text block, which upstream 400s. With the flag ON, fallback must NOT
        resend the unredacted original: the 400 propagates and the secret is
        never sent upstream."""
        request: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "max_tokens": 100,
            "messages": [{"role": "user", "content": [{"type": "text", "text": self.SECRET}]}],
        }
        policy = self._redactor()
        with self._settings(True):
            io, client = self._io_for(policy, request)
        client.complete = AsyncMock(side_effect=_status_error(400, "text content blocks must be non-empty"))

        with pytest.raises(AnthropicStatusError):
            async for _ in _run_policy_hooks(policy, io, make_policy_context()):
                pass

        assert client.complete.call_count == 1
        sent = client.complete.call_args_list[0].args[0]
        assert self.SECRET not in json.dumps(sent)

    @pytest.mark.asyncio
    async def test_opted_in_policy_plus_400_falls_back(self):
        """Positive control: an opted-in policy's rewrite is discarded on 400."""
        request: AnthropicRequest = {
            "model": DEFAULT_TEST_MODEL,
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "hello"}],
        }
        policy = _OptedInRequestRewriter()
        with self._settings(True):
            io, client = self._io_for(policy, request)
        client.complete = AsyncMock(side_effect=[_status_error(400), TestPassthroughFallback.RESPONSE])

        emissions = [e async for e in _run_policy_hooks(policy, io, make_policy_context())]

        assert len(emissions) == 1
        assert client.complete.call_count == 2
        assert client.complete.call_args_list[1].args[0]["messages"][0]["content"] == "hello"
