"""Unit tests for AnthropicClient."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import httpx
import pytest
from anthropic.types import (
    Message,
    MessageDeltaUsage,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    RawContentBlockStopEvent,
    RawMessageDeltaEvent,
    RawMessageStartEvent,
    RawMessageStopEvent,
    TextBlock,
    TextDelta,
    Usage,
)
from anthropic.types.raw_message_delta_event import Delta
from tests.constants import DEFAULT_TEST_MODEL

from luthien_proxy.llm.anthropic_client import (
    GATEWAY_HOP_HEADER,
    GATEWAY_INSTANCE_ID,
    AnthropicClient,
    AnthropicUpstreamResponseError,
    AnthropicUpstreamTransportError,
)
from luthien_proxy.llm.types.anthropic import AnthropicRequest


@pytest.fixture
def sample_request() -> AnthropicRequest:
    """Create a sample Anthropic request."""
    return AnthropicRequest(
        model=DEFAULT_TEST_MODEL,
        messages=[{"role": "user", "content": "Hello"}],
        max_tokens=100,
    )


@pytest.fixture
def sample_message() -> Message:
    """Create a sample Anthropic Message response."""
    return Message(
        id="msg_123",
        type="message",
        role="assistant",
        content=[TextBlock(type="text", text="Hi there!")],
        model=DEFAULT_TEST_MODEL,
        stop_reason="end_turn",
        usage=Usage(input_tokens=10, output_tokens=5),
    )


@pytest.fixture
def sample_stream_events() -> list:
    """Create sample streaming events."""
    return [
        RawMessageStartEvent(
            type="message_start",
            message=Message(
                id="msg_123",
                type="message",
                role="assistant",
                content=[],
                model=DEFAULT_TEST_MODEL,
                stop_reason=None,
                usage=Usage(input_tokens=10, output_tokens=0),
            ),
        ),
        RawContentBlockStartEvent(
            type="content_block_start",
            index=0,
            content_block=TextBlock(type="text", text=""),
        ),
        RawContentBlockDeltaEvent(
            type="content_block_delta",
            index=0,
            delta=TextDelta(type="text_delta", text="Hi"),
        ),
        RawContentBlockDeltaEvent(
            type="content_block_delta",
            index=0,
            delta=TextDelta(type="text_delta", text=" there!"),
        ),
        RawContentBlockStopEvent(
            type="content_block_stop",
            index=0,
        ),
        RawMessageDeltaEvent(
            type="message_delta",
            delta=Delta(stop_reason="end_turn", stop_sequence=None),
            usage=MessageDeltaUsage(output_tokens=5),
        ),
        RawMessageStopEvent(type="message_stop"),
    ]


class TestAnthropicClientInit:
    """Test AnthropicClient initialization."""

    def test_init_with_api_key(self):
        client = AnthropicClient(api_key="test-key")
        assert client._client is not None

    def test_init_with_auth_token(self):
        client = AnthropicClient(auth_token="oauth-token")
        assert client._client is not None

    def test_init_with_base_url(self):
        client = AnthropicClient(api_key="test-key", base_url="https://custom.api.com")
        assert client._client.base_url == "https://custom.api.com"

    def test_auth_token_does_not_set_default_headers(self):
        """Auth token construction should not set default_headers."""
        with patch("anthropic.AsyncAnthropic") as MockAnthropic:
            AnthropicClient(auth_token="some-token")
            call_kwargs = MockAnthropic.call_args.kwargs
            # default_headers should not be set for auth_token clients
            assert "default_headers" not in call_kwargs or call_kwargs["default_headers"] is None

    def test_no_credentials_raises_value_error(self):
        """Constructing without api_key or auth_token raises ValueError."""
        with pytest.raises(ValueError, match="Either api_key or auth_token must be provided"):
            AnthropicClient()

    def test_auth_token_clears_api_key(self):
        """When using auth_token, _client.api_key must be None to prevent SDK env-read."""
        client = AnthropicClient(auth_token="oauth-token")
        assert client._client.api_key is None

    def test_api_key_preserved_when_not_using_auth_token(self):
        """When using api_key, _client.api_key should be preserved, not None."""
        client = AnthropicClient(api_key="test-api-key")
        assert client._client.api_key is not None
        assert client._client.api_key == "test-api-key"


def _mock_stream_for_message(mock_async_client: AsyncMock, message: Message) -> None:
    """Set up mock_async_client.messages.stream to return a context manager
    whose get_final_message() resolves to the given Message.

    complete() now uses messages.stream() internally (some models like Opus
    require streaming), so all complete() tests need this mock pattern.
    """
    mock_stream = MagicMock()
    mock_stream.__aenter__ = AsyncMock(return_value=mock_stream)
    mock_stream.__aexit__ = AsyncMock(return_value=None)
    mock_stream.get_final_message = AsyncMock(return_value=message)
    mock_async_client.messages.stream = MagicMock(return_value=mock_stream)


class TestAnthropicClientComplete:
    """Test AnthropicClient.complete() method."""

    @pytest.mark.asyncio
    async def test_complete_success(self, sample_request: AnthropicRequest, sample_message: Message):
        """Test successful non-streaming completion."""
        client = AnthropicClient(api_key="test-key")

        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        client._client = mock_async_client

        result = await client.complete(sample_request)

        assert result["id"] == "msg_123"
        assert result["type"] == "message"
        assert result["role"] == "assistant"
        assert result["model"] == DEFAULT_TEST_MODEL
        assert result["stop_reason"] == "end_turn"
        assert len(result["content"]) == 1
        assert result["content"][0]["type"] == "text"
        assert result["content"][0]["text"] == "Hi there!"

        mock_async_client.messages.stream.assert_called_once()
        call_kwargs = mock_async_client.messages.stream.call_args.kwargs
        assert call_kwargs["model"] == DEFAULT_TEST_MODEL
        assert call_kwargs["max_tokens"] == 100
        assert len(call_kwargs["messages"]) == 1

    @pytest.mark.asyncio
    async def test_complete_with_system_prompt(self, sample_message: Message):
        """Test completion with system prompt."""
        client = AnthropicClient(api_key="test-key")
        request = AnthropicRequest(
            model=DEFAULT_TEST_MODEL,
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=100,
            system="You are a helpful assistant.",
        )

        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        client._client = mock_async_client

        await client.complete(request)

        call_kwargs = mock_async_client.messages.stream.call_args.kwargs
        assert call_kwargs["system"] == "You are a helpful assistant."

    @pytest.mark.asyncio
    async def test_complete_with_optional_params(self, sample_message: Message):
        """Test completion with optional parameters."""
        client = AnthropicClient(api_key="test-key")
        request = AnthropicRequest(
            model=DEFAULT_TEST_MODEL,
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=100,
            temperature=0.7,
            top_p=0.9,
            top_k=40,
            stop_sequences=["END"],
        )

        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        client._client = mock_async_client

        await client.complete(request)

        call_kwargs = mock_async_client.messages.stream.call_args.kwargs
        assert call_kwargs["temperature"] == 0.7
        assert call_kwargs["top_p"] == 0.9
        assert call_kwargs["top_k"] == 40
        assert call_kwargs["stop_sequences"] == ["END"]

    @pytest.mark.asyncio
    async def test_complete_excludes_none_values(self, sample_message: Message):
        """Test that complete excludes None/unset values from request."""
        client = AnthropicClient(api_key="test-key")
        request = AnthropicRequest(
            model=DEFAULT_TEST_MODEL,
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=100,
            # temperature not set - should not be in call
        )

        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        client._client = mock_async_client

        await client.complete(request)

        call_kwargs = mock_async_client.messages.stream.call_args.kwargs
        assert "temperature" not in call_kwargs

    @pytest.mark.asyncio
    async def test_complete_with_thinking(self, sample_message: Message):
        """Test completion with thinking parameter."""
        client = AnthropicClient(api_key="test-key")
        request = AnthropicRequest(
            model=DEFAULT_TEST_MODEL,
            messages=[{"role": "user", "content": "Think about this"}],
            max_tokens=16000,
            thinking={"type": "enabled", "budget_tokens": 10000},
        )

        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        client._client = mock_async_client

        await client.complete(request)

        call_kwargs = mock_async_client.messages.stream.call_args.kwargs
        assert call_kwargs["thinking"] == {"type": "enabled", "budget_tokens": 10000}

    @pytest.mark.asyncio
    async def test_complete_forwards_cache_tokens_when_present(self, sample_request: AnthropicRequest):
        client = AnthropicClient(api_key="test-key")
        message_with_cache = Message(
            id="msg_cache",
            type="message",
            role="assistant",
            content=[TextBlock(type="text", text="cached")],
            model=DEFAULT_TEST_MODEL,
            stop_reason="end_turn",
            usage=Usage(
                input_tokens=10,
                output_tokens=5,
                cache_creation_input_tokens=100,
                cache_read_input_tokens=50,
            ),
        )
        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, message_with_cache)
        client._client = mock_async_client

        result = await client.complete(sample_request)

        assert result["usage"]["cache_creation_input_tokens"] == 100
        assert result["usage"]["cache_read_input_tokens"] == 50

    @pytest.mark.asyncio
    async def test_complete_omits_cache_tokens_when_absent(
        self, sample_request: AnthropicRequest, sample_message: Message
    ):
        client = AnthropicClient(api_key="test-key")
        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        client._client = mock_async_client

        result = await client.complete(sample_request)

        assert "cache_creation_input_tokens" not in result["usage"]
        assert "cache_read_input_tokens" not in result["usage"]


def _mock_raw_stream(mock_async_client: AsyncMock, events: list) -> None:
    """Set up mock_async_client.messages.create to return an AsyncStream-like
    context manager that yields the given raw events.

    stream() uses messages.create(stream=True), which returns an AsyncStream
    that supports both async context manager and async iteration.
    """

    async def mock_stream_iter():
        for event in events:
            yield event

    mock_stream = MagicMock()
    mock_stream.__aenter__ = AsyncMock(return_value=mock_stream)
    mock_stream.__aexit__ = AsyncMock(return_value=None)
    mock_stream.__aiter__ = lambda self: mock_stream_iter()
    mock_async_client.messages.create = AsyncMock(return_value=mock_stream)


class TestAnthropicClientStream:
    """Test AnthropicClient.stream() method."""

    @pytest.mark.asyncio
    async def test_stream_success(self, sample_request: AnthropicRequest, sample_stream_events: list):
        """Test successful streaming yields only raw wire-protocol events."""
        client = AnthropicClient(api_key="test-key")

        mock_async_client = AsyncMock()
        _mock_raw_stream(mock_async_client, sample_stream_events)
        client._client = mock_async_client

        events = []
        async for event in client.stream(sample_request):
            events.append(event)

        assert len(events) == 7
        assert events[0].type == "message_start"
        assert events[1].type == "content_block_start"
        assert events[2].type == "content_block_delta"
        assert events[3].type == "content_block_delta"
        assert events[4].type == "content_block_stop"
        assert events[5].type == "message_delta"
        assert events[6].type == "message_stop"

    @pytest.mark.asyncio
    async def test_stream_passes_parameters(self, sample_stream_events: list):
        """Test that stream passes parameters correctly via messages.create(stream=True)."""
        client = AnthropicClient(api_key="test-key")
        request = AnthropicRequest(
            model=DEFAULT_TEST_MODEL,
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=100,
            temperature=0.5,
            system="Be concise.",
        )

        mock_async_client = AsyncMock()
        _mock_raw_stream(mock_async_client, sample_stream_events)
        client._client = mock_async_client

        async for _ in client.stream(request):
            pass

        mock_async_client.messages.create.assert_called_once()
        call_kwargs = mock_async_client.messages.create.call_args.kwargs
        assert call_kwargs["model"] == DEFAULT_TEST_MODEL
        assert call_kwargs["max_tokens"] == 100
        assert call_kwargs["temperature"] == 0.5
        assert call_kwargs["system"] == "Be concise."
        assert call_kwargs["stream"] is True

    @pytest.mark.asyncio
    async def test_upstream_calls_carry_this_gateway_id(
        self, sample_request: AnthropicRequest, sample_message: Message, sample_stream_events: list
    ):
        """Both call paths mark themselves, so a call that loops back to this gateway can be refused."""
        client = AnthropicClient(api_key="test-key")
        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        _mock_raw_stream(mock_async_client, sample_stream_events)
        client._client = mock_async_client

        await client.complete(sample_request, extra_headers={"anthropic-beta": "beta-1"})
        async for _ in client.stream(sample_request):
            pass

        complete_headers = mock_async_client.messages.stream.call_args.kwargs["extra_headers"]
        stream_headers = mock_async_client.messages.create.call_args.kwargs["extra_headers"]
        assert complete_headers == {"anthropic-beta": "beta-1", GATEWAY_HOP_HEADER: GATEWAY_INSTANCE_ID}
        assert stream_headers == {GATEWAY_HOP_HEADER: GATEWAY_INSTANCE_ID}

    @pytest.mark.asyncio
    async def test_stream_text_delta_content(self, sample_request: AnthropicRequest, sample_stream_events: list):
        """Test that text delta events contain expected content."""
        client = AnthropicClient(api_key="test-key")

        mock_async_client = AsyncMock()
        _mock_raw_stream(mock_async_client, sample_stream_events)
        client._client = mock_async_client

        text_deltas = []
        async for event in client.stream(sample_request):
            if event.type == "content_block_delta":
                text_deltas.append(event.delta.text)

        assert text_deltas == ["Hi", " there!"]

    @pytest.mark.asyncio
    async def test_complete_forwards_unknown_fields_via_extra_body(self, sample_message: Message):
        """Test that unknown request fields are forwarded via extra_body."""
        client = AnthropicClient(api_key="test-key")
        request: dict = {
            "model": DEFAULT_TEST_MODEL,
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 100,
            "output_config": {"format": {"type": "json"}},
            "service_tier": "auto",
        }

        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        client._client = mock_async_client

        await client.complete(request)

        call_kwargs = mock_async_client.messages.stream.call_args.kwargs
        assert "extra_body" in call_kwargs
        assert call_kwargs["extra_body"]["output_config"] == {"format": {"type": "json"}}
        assert call_kwargs["extra_body"]["service_tier"] == "auto"

    @pytest.mark.asyncio
    async def test_complete_no_extra_body_when_all_fields_known(self, sample_message: Message):
        """Test that extra_body is not set when request only has known fields."""
        client = AnthropicClient(api_key="test-key")
        request = AnthropicRequest(
            model=DEFAULT_TEST_MODEL,
            messages=[{"role": "user", "content": "Hello"}],
            max_tokens=100,
        )

        mock_async_client = AsyncMock()
        _mock_stream_for_message(mock_async_client, sample_message)
        client._client = mock_async_client

        await client.complete(request)

        call_kwargs = mock_async_client.messages.stream.call_args.kwargs
        assert "extra_body" not in call_kwargs


class TestAnthropicClientTransportErrorWrapping:
    """Tests that complete()/stream() wrap raw httpx.TransportError raised during
    the actual upstream call into AnthropicUpstreamTransportError — a distinct
    gateway-owned type so the pipeline can tell a genuine upstream network
    flap apart from a raw httpx.TransportError raised elsewhere (e.g. a
    policy's own outbound call), which must NOT be downgraded the same way
    (review finding on PR #814).
    """

    @pytest.mark.asyncio
    async def test_complete_wraps_transport_error_from_get_final_message(self, sample_request: AnthropicRequest):
        transport_error = httpx.RemoteProtocolError("peer closed connection")
        mock_stream = MagicMock()
        mock_stream.__aenter__ = AsyncMock(return_value=mock_stream)
        mock_stream.__aexit__ = AsyncMock(return_value=None)
        mock_stream.get_final_message = AsyncMock(side_effect=transport_error)

        client = AnthropicClient(api_key="test-key")
        mock_async_client = AsyncMock()
        mock_async_client.messages.stream = MagicMock(return_value=mock_stream)
        client._client = mock_async_client

        with pytest.raises(AnthropicUpstreamTransportError) as exc_info:
            await client.complete(sample_request)

        assert exc_info.value.__cause__ is transport_error

    @pytest.mark.asyncio
    async def test_stream_wraps_transport_error_mid_iteration(self, sample_request: AnthropicRequest):
        transport_error = httpx.ReadError("connection dropped mid-read")

        async def mock_stream_iter():
            yield RawMessageStartEvent(
                type="message_start",
                message={
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": DEFAULT_TEST_MODEL,
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 0},
                },
            )
            raise transport_error

        mock_stream = MagicMock()
        mock_stream.__aenter__ = AsyncMock(return_value=mock_stream)
        mock_stream.__aexit__ = AsyncMock(return_value=None)
        mock_stream.__aiter__ = lambda self: mock_stream_iter()

        client = AnthropicClient(api_key="test-key")
        mock_async_client = AsyncMock()
        mock_async_client.messages.create = AsyncMock(return_value=mock_stream)
        client._client = mock_async_client

        events = []
        with pytest.raises(AnthropicUpstreamTransportError) as exc_info:
            async for event in client.stream(sample_request):
                events.append(event)

        assert len(events) == 1
        assert exc_info.value.__cause__ is transport_error

    @pytest.mark.asyncio
    async def test_complete_does_not_wrap_non_transport_errors(self, sample_request: AnthropicRequest):
        """A non-network error from the SDK call must propagate unwrapped —
        only httpx.TransportError gets the upstream-boundary treatment."""
        sdk_error = RuntimeError("unexpected SDK shape")
        mock_stream = MagicMock()
        mock_stream.__aenter__ = AsyncMock(return_value=mock_stream)
        mock_stream.__aexit__ = AsyncMock(return_value=None)
        mock_stream.get_final_message = AsyncMock(side_effect=sdk_error)

        client = AnthropicClient(api_key="test-key")
        mock_async_client = AsyncMock()
        mock_async_client.messages.stream = MagicMock(return_value=mock_stream)
        client._client = mock_async_client

        with pytest.raises(RuntimeError) as exc_info:
            await client.complete(sample_request)

        assert exc_info.value is sdk_error


def _sse(event_type: str, data: dict) -> str:
    return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"


class TestAnthropicClientUnparsableResponse:
    """complete() turns a response the SDK can't assemble into AnthropicUpstreamResponseError."""

    @pytest.mark.asyncio
    async def test_tool_input_with_lone_surrogate_escape(self, sample_request: AnthropicRequest):
        """The SDK's JSON parser rejects a lone surrogate escape in tool input; Python's json accepts it."""
        body = "".join(
            [
                _sse(
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "content": [],
                            "model": DEFAULT_TEST_MODEL,
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": 1, "output_tokens": 0},
                        },
                    },
                ),
                _sse(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}},
                    },
                ),
                _sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "input_json_delta", "partial_json": '{"path": "a\\ud800b"}'},
                    },
                ),
                _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
                _sse("message_stop", {"type": "message_stop"}),
            ]
        )
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        )
        client = AnthropicClient(api_key="test-key")
        client._client = anthropic.AsyncAnthropic(
            api_key="test-key", base_url="http://upstream.test", http_client=httpx.AsyncClient(transport=transport)
        )

        with pytest.raises(AnthropicUpstreamResponseError) as exc_info:
            await client.complete(sample_request)

        assert isinstance(exc_info.value, ValueError)
        assert "surrogate" in str(exc_info.value) or "hex escape" in str(exc_info.value)
