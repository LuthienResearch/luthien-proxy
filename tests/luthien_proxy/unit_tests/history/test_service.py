"""Tests for conversation history service layer.

Tests the pure business logic functions for fetching sessions,
parsing conversation turns, and exporting to markdown.
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from tests.constants import DEFAULT_TEST_MODEL

from luthien_proxy.history.models import (
    ConversationMessage,
    ConversationTurn,
    MessageType,
    PolicyAnnotation,
    SessionDetail,
)
from luthien_proxy.history.service import (
    _build_turn,
    _extract_preview_message,
    _extract_tool_calls,
    _get_event_summary,
    _parse_request_messages,
    _parse_response_messages,
    _safe_parse_json,
    export_session_jsonl,
    export_session_markdown,
    extract_text_content,
    fetch_session_detail,
    fetch_session_list,
)


class TestGetEventSummary:
    """Test friendly-text fallback for known policy event types."""

    @pytest.mark.parametrize(
        "event_type,expected",
        [
            (
                "policy.string_replacement.request_modified",
                "Request modified by string replacement",
            ),
            (
                "policy.string_replacement.response_modified",
                "Response modified by string replacement",
            ),
            ("policy.judge.tool_call_blocked", "Tool call blocked"),
        ],
    )
    def test_falls_back_to_event_type_description(self, event_type, expected):
        """When payload has no `summary`, use the dict-based description."""
        assert _get_event_summary(event_type, None) == expected
        assert _get_event_summary(event_type, {}) == expected
        assert _get_event_summary(event_type, {"summary": ""}) == expected

    def test_payload_summary_takes_precedence(self):
        """A non-empty payload `summary` wins over the fallback dict."""
        assert (
            _get_event_summary(
                "policy.string_replacement.response_modified",
                {"summary": "Replaced 'foo' with 'bar'"},
            )
            == "Replaced 'foo' with 'bar'"
        )

    def test_unknown_event_type_returns_raw(self):
        """Unknown event types fall through to the raw event_type string."""
        assert _get_event_summary("policy.unknown.event", None) == "policy.unknown.event"


class TestExtractTextContent:
    """Test text content extraction from various message formats."""

    @pytest.mark.parametrize(
        "content,expected",
        [
            ("Hello world", "Hello world"),
            ("", ""),
            (None, ""),
            ([{"type": "text", "text": "First"}], "First"),
            ([{"type": "text", "text": "A"}, {"type": "text", "text": "B"}], "A\nB"),
            ([{"type": "image", "url": "http://..."}], ""),
            ([{"type": "text", "text": "Text"}, {"type": "tool_use", "id": "123"}], "Text"),
        ],
    )
    def test_extract_content(self, content, expected):
        """Test extracting content from various formats."""
        assert extract_text_content(content) == expected


class TestExtractPreviewMessage:
    """Test preview message extraction for session list display."""

    def test_basic_message(self):
        """Test extracting a basic user message."""
        payload = {"final_request": {"messages": [{"role": "user", "content": "Hello world"}]}}
        assert _extract_preview_message(payload) == "Hello world"

    def test_multiple_messages_returns_first_user(self):
        """Test that the first user message is returned (captures session intent)."""
        payload = {
            "final_request": {
                "messages": [
                    {"role": "system", "content": "You are helpful"},
                    {"role": "user", "content": "First question"},
                    {"role": "assistant", "content": "Answer"},
                    {"role": "user", "content": "Follow-up question"},
                ]
            }
        }
        assert _extract_preview_message(payload) == "First question"

    def test_truncates_long_messages(self):
        """Test that long messages are truncated to 100 chars."""
        long_message = "x" * 150
        payload = {"final_request": {"messages": [{"role": "user", "content": long_message}]}}
        result = _extract_preview_message(payload)
        assert len(result) == 103  # 100 chars + "..."
        assert result.endswith("...")

    def test_strips_system_reminder_blocks(self):
        content = "<system-reminder>ctx</system-reminder>\n<system-reminder>more</system-reminder>\nReal question"
        payload = {"final_request": {"messages": [{"role": "user", "content": content}]}}
        assert _extract_preview_message(payload) == "Real question"

    def test_normalizes_whitespace(self):
        """Test that newlines and extra whitespace are collapsed."""
        payload = {"final_request": {"messages": [{"role": "user", "content": "Hello\n\nworld\n  test"}]}}
        assert _extract_preview_message(payload) == "Hello world test"

    def test_none_payload(self):
        """Test handling of None payload."""
        assert _extract_preview_message(None) is None

    def test_empty_payload(self):
        """Test handling of empty dict payload."""
        assert _extract_preview_message({}) is None

    def test_no_user_messages(self):
        """Test handling when no user messages present."""
        payload = {"final_request": {"messages": [{"role": "system", "content": "System prompt"}]}}
        assert _extract_preview_message(payload) is None

    def test_json_string_payload(self):
        """Test handling of JSON string payload from asyncpg."""
        import json

        payload_dict = {"final_request": {"messages": [{"role": "user", "content": "From JSON"}]}}
        payload_str = json.dumps(payload_dict)
        assert _extract_preview_message(payload_str) == "From JSON"

    def test_prefers_original_request_over_final_request(self):
        """Preview reflects what the user typed, not gateway-injected content.

        When inject_policy_awareness_anthropic (or any future injection) modifies
        the first user message in final_request, the preview must still show the
        user's original text — otherwise every session looks identical.
        """
        payload = {
            "original_request": {"messages": [{"role": "user", "content": "What is the capital of France?"}]},
            "final_request": {
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            "<policy-context>Your responses may be modified by the following active "
                            "policies before reaching the user: TestPolicy.</policy-context>\n\n"
                            "What is the capital of France?"
                        ),
                    }
                ]
            },
        }
        assert _extract_preview_message(payload) == "What is the capital of France?"

    def test_falls_back_to_final_request_when_original_missing(self):
        """Older payloads (recorded before original_request was stored) still produce a preview."""
        payload = {"final_request": {"messages": [{"role": "user", "content": "Legacy payload"}]}}
        assert _extract_preview_message(payload) == "Legacy payload"

    @pytest.mark.parametrize(
        "probe_content",
        ["count", "quota", "ping", "any-future-probe"],
    )
    def test_skips_probe_requests_with_max_tokens_1(self, probe_content):
        """Test that requests with max_tokens=1 are skipped regardless of content.

        Claude Code sends internal probes (token counting, quota checks) with
        max_tokens=1. This structural signal catches all probes without needing
        a content blocklist.
        """
        payload = {
            "final_request": {
                "max_tokens": 1,
                "messages": [{"role": "user", "content": probe_content}],
            }
        }
        assert _extract_preview_message(payload) is None

    def test_normal_max_tokens_not_skipped(self):
        """Test that requests with normal max_tokens are not skipped."""
        payload = {
            "final_request": {
                "max_tokens": 32000,
                "messages": [{"role": "user", "content": "Hello"}],
            }
        }
        assert _extract_preview_message(payload) == "Hello"

    def test_max_tokens_string_1_skipped(self):
        """Test that max_tokens as string "1" is also caught (JSON parsing)."""
        payload = {
            "final_request": {
                "max_tokens": "1",
                "messages": [{"role": "user", "content": "quota"}],
            }
        }
        assert _extract_preview_message(payload) is None

    def test_missing_max_tokens_not_skipped(self):
        """Test that missing max_tokens doesn't skip (backwards compat)."""
        payload = {
            "final_request": {
                "messages": [{"role": "user", "content": "Hello"}],
            }
        }
        assert _extract_preview_message(payload) == "Hello"


class TestSafeParseJson:
    """Test safe JSON parsing."""

    @pytest.mark.parametrize(
        "input_str,expected",
        [
            ('{"key": "value"}', {"key": "value"}),
            ("{}", {}),
            ('{"nested": {"a": 1}}', {"nested": {"a": 1}}),
            ("invalid", None),
            ("[]", None),  # Not a dict
            ('"string"', None),  # Not a dict
        ],
    )
    def test_parse_json(self, input_str, expected):
        """Test JSON parsing with various inputs."""
        assert _safe_parse_json(input_str) == expected


class TestExtractToolCalls:
    """Test tool call extraction from messages."""

    def test_openai_style_tool_calls(self):
        """Test extracting OpenAI-style tool calls."""
        message = {
            "tool_calls": [
                {
                    "id": "call_123",
                    "function": {"name": "read_file", "arguments": '{"path": "/tmp/test"}'},
                }
            ]
        }

        result = _extract_tool_calls(message)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_CALL
        assert result[0].tool_name == "read_file"
        assert result[0].tool_call_id == "call_123"
        assert result[0].tool_input == {"path": "/tmp/test"}

    def test_anthropic_style_content_blocks(self):
        """Test extracting Anthropic-style tool_use content blocks."""
        message = {
            "content": [
                {"type": "text", "text": "Let me read that file"},
                {"type": "tool_use", "id": "toolu_123", "name": "Read", "input": {"file": "test.py"}},
            ]
        }

        result = _extract_tool_calls(message)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_CALL
        assert result[0].tool_name == "Read"
        assert result[0].tool_call_id == "toolu_123"
        assert result[0].tool_input == {"file": "test.py"}

    def test_no_tool_calls(self):
        """Test message without tool calls."""
        message = {"content": "Hello world"}
        result = _extract_tool_calls(message)
        assert len(result) == 0

    def test_explicit_none_tool_calls(self):
        """Test message with tool_calls explicitly set to None.

        This case occurs in real OpenAI responses where tool_calls is present
        but null, not just missing from the dict.
        """
        message = {"content": "Hello world", "tool_calls": None}
        result = _extract_tool_calls(message)
        assert len(result) == 0


class TestAnthropicToolResultExtraction:
    """Test Anthropic-style tool_result extraction in user messages.

    When a user message contains a list with tool_result blocks, they are
    extracted into separate TOOL_RESULT messages with tool_call_id (from
    tool_use_id), and text blocks are extracted as separate USER messages.
    """

    def test_single_tool_result_in_user_message(self):
        """Test extracting a single tool_result from a user message."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_abc123", "content": "result text"},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_RESULT
        assert result[0].content == "result text"
        assert result[0].tool_call_id == "toolu_abc123"

    def test_mixed_text_and_tool_result(self):
        """Test extracting mixed text + tool_result blocks from a user message."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Here's what I found"},
                        {"type": "tool_result", "tool_use_id": "toolu_xyz", "content": "Tool output"},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 2
        assert result[0].message_type == MessageType.USER
        assert result[0].content == "Here's what I found"
        assert result[1].message_type == MessageType.TOOL_RESULT
        assert result[1].content == "Tool output"
        assert result[1].tool_call_id == "toolu_xyz"

    def test_multiple_tool_result_blocks(self):
        """Test extracting multiple tool_result blocks from a user message."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "First result"},
                        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "Second result"},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 2
        assert result[0].message_type == MessageType.TOOL_RESULT
        assert result[0].content == "First result"
        assert result[0].tool_call_id == "toolu_1"
        assert result[1].message_type == MessageType.TOOL_RESULT
        assert result[1].content == "Second result"
        assert result[1].tool_call_id == "toolu_2"

    def test_tool_result_with_none_content(self):
        """Test that tool_result with None content becomes empty string."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_empty", "content": None},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_RESULT
        assert result[0].content == ""
        assert result[0].tool_call_id == "toolu_empty"

    def test_tool_result_with_string_content(self):
        """Test that tool_result with string content (not list) is extracted."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_str", "content": "Plain string result"},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_RESULT
        assert result[0].content == "Plain string result"
        assert result[0].tool_call_id == "toolu_str"

    def test_tool_result_missing_tool_use_id(self):
        """Test that tool_result without tool_use_id gets tool_call_id=None.

        The frontend cannot pair such results with tool calls, but parsing
        must not crash.
        """
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "content": "orphan result"},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_RESULT
        assert result[0].content == "orphan result"
        assert result[0].tool_call_id is None

    def test_tool_result_with_nested_content_blocks(self):
        """Test tool_result with nested content blocks (list of text blocks)."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_nested",
                            "content": [
                                {"type": "text", "text": "First part"},
                                {"type": "text", "text": "Second part"},
                            ],
                        },
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_RESULT
        # Nested content blocks should be concatenated with newlines
        assert result[0].content == "First part\nSecond part"
        assert result[0].tool_call_id == "toolu_nested"

    def test_text_only_user_message_not_special_path(self):
        """Test that text-only user message (no tool_results) uses normal path."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Just a question"},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].message_type == MessageType.USER
        assert result[0].content == "Just a question"
        assert result[0].tool_call_id is None

    def test_whitespace_only_text_blocks_filtered(self):
        """Test that whitespace-only text blocks are filtered out."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "   \n\t  "},  # Whitespace only
                        {"type": "tool_result", "tool_use_id": "toolu_ws", "content": "Result"},
                        {"type": "text", "text": "Valid text"},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 2
        # Whitespace-only text should be filtered
        assert result[0].message_type == MessageType.TOOL_RESULT
        assert result[0].content == "Result"
        assert result[1].message_type == MessageType.USER
        assert result[1].content == "Valid text"

    def test_tool_result_with_is_error_true(self):
        """Test that tool_result with is_error=True is propagated."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_error",
                            "content": "Error occurred",
                            "is_error": True,
                        },
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_RESULT
        assert result[0].content == "Error occurred"
        assert result[0].tool_call_id == "toolu_error"
        assert result[0].is_error is True

    def test_tool_result_with_is_error_false(self):
        """Test that is_error=False is normalized to None (no error badge)."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_ok",
                            "content": "Success",
                            "is_error": False,
                        },
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].is_error is None

    def test_complex_mixed_blocks(self):
        """Test a complex scenario with multiple text + tool_result blocks."""
        request = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "First observation"},
                        {"type": "tool_result", "tool_use_id": "tool1", "content": "Data from tool 1"},
                        {"type": "text", "text": "Second observation"},
                        {"type": "tool_result", "tool_use_id": "tool2", "content": "Data from tool 2"},
                    ],
                }
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 4
        assert result[0].message_type == MessageType.USER
        assert result[0].content == "First observation"
        assert result[1].message_type == MessageType.TOOL_RESULT
        assert result[1].tool_call_id == "tool1"
        assert result[2].message_type == MessageType.USER
        assert result[2].content == "Second observation"
        assert result[3].message_type == MessageType.TOOL_RESULT
        assert result[3].tool_call_id == "tool2"


class TestParseRequestMessages:
    """Test request message parsing."""

    def test_simple_messages(self):
        """Test parsing simple text messages."""
        request = {
            "messages": [
                {"role": "system", "content": "You are helpful"},
                {"role": "user", "content": "Hello"},
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 2
        assert result[0].message_type == MessageType.SYSTEM
        assert result[0].content == "You are helpful"
        assert result[1].message_type == MessageType.USER
        assert result[1].content == "Hello"

    def test_unrecognized_role_raises_error(self):
        """Test that unrecognized message roles raise ValueError."""
        request = {
            "messages": [
                {"role": "unknown_role", "content": "Hello"},
            ]
        }

        with pytest.raises(ValueError, match="Unrecognized message role: 'unknown_role'"):
            _parse_request_messages(request)

    def test_assistant_message_with_tool_calls(self):
        """Test parsing assistant messages with tool_calls in request.

        When conversation history includes an assistant message that made
        tool calls, those tool calls must be extracted and included.
        """
        request = {
            "messages": [
                {"role": "user", "content": "What's the weather in Tokyo?"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_abc123",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"location": "Tokyo"}',
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_abc123",
                    "content": '{"temperature": 22, "conditions": "sunny"}',
                },
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 3
        # First: user message
        assert result[0].message_type == MessageType.USER
        assert "weather" in result[0].content.lower()
        # Second: tool call from assistant
        assert result[1].message_type == MessageType.TOOL_CALL
        assert result[1].tool_name == "get_weather"
        assert result[1].tool_call_id == "call_abc123"
        # Third: tool result
        assert result[2].message_type == MessageType.TOOL_RESULT
        assert result[2].tool_call_id == "call_abc123"

    def test_tool_result_message(self):
        """Test parsing tool result messages."""
        request = {
            "messages": [
                {"role": "tool", "content": "File contents...", "tool_call_id": "call_123"},
            ]
        }

        result = _parse_request_messages(request)

        assert len(result) == 1
        assert result[0].message_type == MessageType.TOOL_RESULT
        assert result[0].tool_call_id == "call_123"


class TestParseResponseMessages:
    """Test response message parsing."""

    def test_simple_response(self):
        """Test parsing simple text response."""
        response = {"choices": [{"message": {"role": "assistant", "content": "Hello!"}}]}

        result = _parse_response_messages(response)

        assert len(result) == 1
        assert result[0].message_type == MessageType.ASSISTANT
        assert result[0].content == "Hello!"

    def test_response_with_tool_calls(self):
        """Test parsing response with tool calls."""
        response = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Let me check",
                        "tool_calls": [{"id": "call_1", "function": {"name": "read", "arguments": "{}"}}],
                    }
                }
            ]
        }

        result = _parse_response_messages(response)

        assert len(result) == 2
        assert result[0].message_type == MessageType.ASSISTANT
        assert result[1].message_type == MessageType.TOOL_CALL

    def test_anthropic_text_response(self):
        """Test parsing Anthropic-format response with text content."""
        response = {
            "id": "msg_test123",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Hello from Claude!"}],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "end_turn",
        }

        result = _parse_response_messages(response)

        assert len(result) == 1
        assert result[0].message_type == MessageType.ASSISTANT
        assert result[0].content == "Hello from Claude!"

    def test_anthropic_response_with_tool_use(self):
        """Test parsing Anthropic-format response with tool_use content blocks."""
        response = {
            "id": "msg_test456",
            "type": "message",
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Let me read that file."},
                {"type": "tool_use", "id": "toolu_123", "name": "read_file", "input": {"path": "/foo.py"}},
            ],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "tool_use",
        }

        result = _parse_response_messages(response)

        assert len(result) == 2
        assert result[0].message_type == MessageType.ASSISTANT
        assert result[0].content == "Let me read that file."
        assert result[1].message_type == MessageType.TOOL_CALL
        assert result[1].tool_name == "read_file"
        assert result[1].tool_call_id == "toolu_123"

    def test_anthropic_empty_text_response(self):
        """Test parsing Anthropic response with empty content blocks."""
        response = {
            "id": "msg_test789",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": DEFAULT_TEST_MODEL,
            "stop_reason": "end_turn",
        }

        result = _parse_response_messages(response)

        assert len(result) == 0


class TestBuildTurn:
    """Test building conversation turns from events."""

    def test_simple_turn(self):
        """Test building a simple request/response turn."""
        events = [
            {
                "event_type": "transaction.request_recorded",
                "payload": {
                    "final_model": "gpt-4",
                    "original_request": {"messages": [{"role": "user", "content": "Hello"}]},
                    "final_request": {"messages": [{"role": "user", "content": "Hello"}]},
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
            {
                "event_type": "transaction.streaming_response_recorded",
                "payload": {
                    "original_response": {"choices": [{"message": {"content": "Hi!"}}]},
                    "final_response": {"choices": [{"message": {"content": "Hi!"}}]},
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 1),
            },
        ]

        turn = _build_turn("call-123", events)

        assert turn.call_id == "call-123"
        assert turn.model == "gpt-4"
        assert len(turn.request_messages) == 1
        assert len(turn.response_messages) == 1
        assert not turn.had_policy_intervention

    def test_request_params_allowlist(self):
        """Test that request_params only includes allowlisted fields."""
        events = [
            {
                "event_type": "transaction.request_recorded",
                "payload": {
                    "final_model": "gpt-4",
                    "original_request": {
                        "messages": [{"role": "user", "content": "Hi"}],
                        "max_tokens": 1024,
                        "model": "gpt-4",
                        "stream": True,
                        "metadata": {"api_key": "secret"},
                        "system": "You are helpful",
                        "tools": [{"name": "tool1"}, {"name": "tool2"}],
                    },
                    "final_request": {
                        "messages": [{"role": "user", "content": "Hi"}],
                        "max_tokens": 1024,
                        "model": "gpt-4",
                        "stream": True,
                        "metadata": {"api_key": "secret"},
                        "system": "You are helpful",
                        "tools": [{"name": "tool1"}, {"name": "tool2"}],
                    },
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
        ]

        turn = _build_turn("call-123", events)

        assert turn.request_params is not None
        assert turn.request_params["max_tokens"] == 1024
        assert turn.request_params["model"] == "gpt-4"
        assert turn.request_params["stream"] is True
        assert turn.request_params["tools_count"] == 2
        # Sensitive/unknown fields must NOT leak
        assert "metadata" not in turn.request_params
        assert "system" not in turn.request_params
        assert "messages" not in turn.request_params
        assert "tools" not in turn.request_params

    def test_turn_with_policy_intervention(self):
        """Test turn with policy modification."""
        events = [
            {
                "event_type": "transaction.request_recorded",
                "payload": {
                    "final_model": "gpt-4",
                    "original_request": {"messages": [{"role": "user", "content": "Original"}]},
                    "final_request": {"messages": [{"role": "user", "content": "Modified"}]},
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
            {
                "event_type": "policy.judge.tool_call_blocked",
                "payload": {"summary": "Tool call blocked for safety"},
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
        ]

        turn = _build_turn("call-123", events)

        assert turn.had_policy_intervention
        assert turn.request_was_modified
        assert turn.original_request_messages is not None
        assert turn.original_request_messages[0].content == "Original"
        assert len(turn.annotations) == 1
        assert turn.annotations[0].policy_name == "judge"

    def test_missing_final_request_raises_error(self):
        """Test that missing final_request raises KeyError."""
        events = [
            {
                "event_type": "transaction.request_recorded",
                "payload": {
                    "final_model": "gpt-4",
                    "original_request": {"messages": [{"role": "user", "content": "Hello"}]},
                    # final_request is missing
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
        ]

        with pytest.raises(KeyError, match="final_request"):
            _build_turn("call-123", events)

    def test_missing_final_response_raises_error(self):
        """Test that missing final_response raises KeyError."""
        events = [
            {
                "event_type": "transaction.request_recorded",
                "payload": {
                    "final_model": "gpt-4",
                    "original_request": {"messages": [{"role": "user", "content": "Hello"}]},
                    "final_request": {"messages": [{"role": "user", "content": "Hello"}]},
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
            {
                "event_type": "transaction.streaming_response_recorded",
                "payload": {
                    "original_response": {"choices": [{"message": {"content": "Hi!"}}]},
                    # final_response is missing
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 1),
            },
        ]

        with pytest.raises(KeyError, match="final_response"):
            _build_turn("call-123", events)

    def test_anthropic_turn_with_text_response(self):
        """Test building a turn from Anthropic-format request and response events."""
        events = [
            {
                "event_type": "transaction.request_recorded",
                "payload": {
                    "final_model": DEFAULT_TEST_MODEL,
                    "original_request": {
                        "model": DEFAULT_TEST_MODEL,
                        "messages": [{"role": "user", "content": "Hello Claude"}],
                        "max_tokens": 1024,
                    },
                    "final_request": {
                        "model": DEFAULT_TEST_MODEL,
                        "messages": [{"role": "user", "content": "Hello Claude"}],
                        "max_tokens": 1024,
                    },
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
            {
                "event_type": "transaction.non_streaming_response_recorded",
                "payload": {
                    "original_response": {
                        "id": "msg_123",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Hello! How can I help?"}],
                        "model": DEFAULT_TEST_MODEL,
                        "stop_reason": "end_turn",
                    },
                    "final_response": {
                        "id": "msg_123",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Hello! How can I help?"}],
                        "model": DEFAULT_TEST_MODEL,
                        "stop_reason": "end_turn",
                    },
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 1),
            },
        ]

        turn = _build_turn("call-456", events)

        assert turn.call_id == "call-456"
        assert turn.model == DEFAULT_TEST_MODEL
        assert len(turn.request_messages) == 1
        assert turn.request_messages[0].content == "Hello Claude"
        assert len(turn.response_messages) == 1
        assert turn.response_messages[0].content == "Hello! How can I help?"
        assert turn.response_messages[0].message_type == MessageType.ASSISTANT
        assert not turn.had_policy_intervention


class TestFetchSessionList:
    """Test fetching session list from database."""

    @pytest.mark.asyncio
    async def test_successful_fetch(self):
        """Test successful session list fetching."""
        mock_rows = [
            {
                "session_id": "session-1",
                "first_ts": datetime(2025, 1, 15, 10, 0, 0),
                "last_ts": datetime(2025, 1, 15, 11, 0, 0),
                "total_events": 10,
                "turn_count": 3,
                "policy_interventions": 1,
            },
        ]
        mock_model_rows = [
            {"session_id": "session-1", "model": "gpt-4"},
            {"session_id": "session-1", "model": "claude-3"},
        ]
        mock_preview_rows = [
            {
                "session_id": "session-1",
                "request_payload": {"final_request": {"messages": [{"role": "user", "content": "Hello world"}]}},
            },
        ]

        mock_conn = AsyncMock()
        mock_conn.fetchval.return_value = 1  # Total count
        # Fetches: main aggregation, then models / previews / user_ids lookups.
        mock_conn.fetch.side_effect = [mock_rows, mock_model_rows, mock_preview_rows, []]

        mock_pool = MagicMock()
        mock_pool.is_sqlite = False
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        result = await fetch_session_list(limit=10, db_pool=mock_pool)

        assert result.total == 1
        assert result.offset == 0
        assert result.has_more is False
        assert len(result.sessions) == 1
        assert result.sessions[0].session_id == "session-1"
        assert result.sessions[0].turn_count == 3
        assert result.sessions[0].policy_interventions == 1
        assert "gpt-4" in result.sessions[0].models_used
        assert result.sessions[0].preview_message == "Hello world"
        assert result.sessions[0].user_ids == []

    @pytest.mark.asyncio
    async def test_fetch_with_offset(self):
        """Test fetching with offset for pagination."""
        mock_rows = [
            {
                "session_id": "session-2",
                "first_ts": datetime(2025, 1, 15, 10, 0, 0),
                "last_ts": datetime(2025, 1, 15, 11, 0, 0),
                "total_events": 5,
                "turn_count": 2,
                "policy_interventions": 0,
            },
        ]
        mock_model_rows = [{"session_id": "session-2", "model": "gpt-4"}]

        mock_conn = AsyncMock()
        mock_conn.fetchval.return_value = 100  # Total count
        # No preview row for this session (no qualifying first message).
        mock_conn.fetch.side_effect = [mock_rows, mock_model_rows, [], []]

        mock_pool = MagicMock()
        mock_pool.is_sqlite = False
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        result = await fetch_session_list(limit=10, db_pool=mock_pool, offset=50)

        assert result.total == 100
        assert result.offset == 50
        assert result.has_more is True  # 50 + 1 < 100
        assert len(result.sessions) == 1
        assert result.sessions[0].preview_message is None

    @pytest.mark.asyncio
    async def test_empty_result(self):
        """Test when no sessions found."""
        mock_conn = AsyncMock()
        mock_conn.fetchval.return_value = 0  # Total count
        mock_conn.fetch.return_value = []

        mock_pool = MagicMock()
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        result = await fetch_session_list(limit=10, db_pool=mock_pool)

        assert result.total == 0
        assert result.offset == 0
        assert result.has_more is False
        assert result.sessions == []


class TestFetchSessionDetail:
    """Test fetching session detail from database."""

    @pytest.mark.asyncio
    async def test_successful_fetch(self):
        """Test successful session detail fetching."""
        mock_rows = [
            {
                "call_id": "call-1",
                "event_type": "transaction.request_recorded",
                "payload": {
                    "final_model": "gpt-4",
                    "original_request": {"messages": [{"role": "user", "content": "Hi"}]},
                    "final_request": {"messages": [{"role": "user", "content": "Hi"}]},
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
            {
                "call_id": "call-1",
                "event_type": "transaction.streaming_response_recorded",
                "payload": {
                    "original_response": {"choices": [{"message": {"content": "Hello!"}}]},
                    "final_response": {"choices": [{"message": {"content": "Hello!"}}]},
                },
                "created_at": datetime(2025, 1, 15, 10, 0, 1),
            },
        ]

        mock_conn = AsyncMock()
        mock_conn.fetch.return_value = mock_rows

        mock_pool = MagicMock()
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        result = await fetch_session_detail("session-1", mock_pool)

        assert result.session_id == "session-1"
        assert len(result.turns) == 1
        assert result.turns[0].model == "gpt-4"

    @pytest.mark.asyncio
    async def test_no_events_found(self):
        """Test error when no events found."""
        mock_conn = AsyncMock()
        mock_conn.fetch.return_value = []

        mock_pool = MagicMock()
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        with pytest.raises(ValueError, match="No events found"):
            await fetch_session_detail("nonexistent", mock_pool)

    @pytest.mark.asyncio
    async def test_unexpected_payload_type_raises_error(self):
        """Test that unexpected payload type raises TypeError."""
        mock_rows = [
            {
                "call_id": "call-1",
                "event_type": "transaction.request_recorded",
                "payload": 12345,  # Unexpected type (not dict or str)
                "created_at": datetime(2025, 1, 15, 10, 0, 0),
            },
        ]

        mock_conn = AsyncMock()
        mock_conn.fetch.return_value = mock_rows

        mock_pool = MagicMock()
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        with pytest.raises(TypeError, match="Unexpected payload type: int"):
            await fetch_session_detail("session-1", mock_pool)

    @pytest.mark.asyncio
    async def test_string_created_at_is_parsed(self):
        """Test that string created_at (from SQLite) is parsed into datetime."""
        mock_rows = [
            {
                "call_id": "call-1",
                "event_type": "transaction.request_recorded",
                "payload": {"final_model": "gpt-4", "final_request": {"messages": []}},
                "created_at": "2025-01-15T10:00:00",
            },
        ]

        mock_conn = AsyncMock()
        mock_conn.fetch.return_value = mock_rows

        mock_pool = MagicMock()
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        result = await fetch_session_detail("session-1", mock_pool)
        assert result.first_timestamp == "2025-01-15T10:00:00"

    @pytest.mark.asyncio
    async def test_unexpected_created_at_type_raises_error(self):
        """Test that unexpected created_at type raises TypeError."""
        mock_rows = [
            {
                "call_id": "call-1",
                "event_type": "transaction.request_recorded",
                "payload": {"final_model": "gpt-4", "final_request": {"messages": []}},
                "created_at": 12345,  # Unexpected type (not datetime or str)
            },
        ]

        mock_conn = AsyncMock()
        mock_conn.fetch.return_value = mock_rows

        mock_pool = MagicMock()
        mock_pool.connection.return_value.__aenter__.return_value = mock_conn

        with pytest.raises(TypeError, match="got int"):
            await fetch_session_detail("session-1", mock_pool)


class TestExportSessionMarkdown:
    """Test markdown export functionality."""

    def test_basic_export(self):
        """Test basic markdown export."""
        session = SessionDetail(
            session_id="test-session",
            first_timestamp="2025-01-15T10:00:00",
            last_timestamp="2025-01-15T11:00:00",
            turns=[
                ConversationTurn(
                    call_id="call-1",
                    timestamp="2025-01-15T10:00:00",
                    model="gpt-4",
                    request_messages=[ConversationMessage(message_type=MessageType.USER, content="Hello")],
                    response_messages=[ConversationMessage(message_type=MessageType.ASSISTANT, content="Hi there!")],
                    annotations=[],
                    had_policy_intervention=False,
                )
            ],
            total_policy_interventions=0,
            models_used=["gpt-4"],
        )

        markdown = export_session_markdown(session)

        assert "# Conversation History: test-session" in markdown
        assert "## Turn 1" in markdown
        assert "### User" in markdown
        assert "Hello" in markdown
        assert "### Assistant" in markdown
        assert "Hi there!" in markdown

    def test_export_with_tool_call(self):
        """Test markdown export with tool calls."""
        session = SessionDetail(
            session_id="test-session",
            first_timestamp="2025-01-15T10:00:00",
            last_timestamp="2025-01-15T11:00:00",
            turns=[
                ConversationTurn(
                    call_id="call-1",
                    timestamp="2025-01-15T10:00:00",
                    model="gpt-4",
                    request_messages=[],
                    response_messages=[
                        ConversationMessage(
                            message_type=MessageType.TOOL_CALL,
                            content="{}",
                            tool_name="read_file",
                            tool_input={"path": "/tmp/test"},
                        )
                    ],
                    annotations=[],
                    had_policy_intervention=False,
                )
            ],
            total_policy_interventions=0,
            models_used=["gpt-4"],
        )

        markdown = export_session_markdown(session)

        assert "### Tool Call" in markdown
        assert "`read_file`" in markdown
        assert '"/tmp/test"' in markdown

    def test_export_with_policy_annotations(self):
        """Test markdown export with policy annotations."""
        session = SessionDetail(
            session_id="test-session",
            first_timestamp="2025-01-15T10:00:00",
            last_timestamp="2025-01-15T11:00:00",
            turns=[
                ConversationTurn(
                    call_id="call-1",
                    timestamp="2025-01-15T10:00:00",
                    model="gpt-4",
                    request_messages=[],
                    response_messages=[],
                    annotations=[
                        PolicyAnnotation(
                            policy_name="judge",
                            event_type="policy.judge.tool_call_blocked",
                            summary="Dangerous operation blocked",
                        )
                    ],
                    had_policy_intervention=True,
                )
            ],
            total_policy_interventions=1,
            models_used=["gpt-4"],
        )

        markdown = export_session_markdown(session)

        assert "### Policy Annotations" in markdown
        assert "**judge**" in markdown
        assert "Dangerous operation blocked" in markdown
        assert "**Policy Interventions:** 1" in markdown


class TestExportSessionJsonl:
    def test_exports_turns_as_jsonl(self):
        session = SessionDetail(
            session_id="sess-1",
            first_timestamp="2026-03-31T10:00:00",
            last_timestamp="2026-03-31T10:01:00",
            turns=[
                ConversationTurn(
                    call_id="call-1",
                    timestamp="2026-03-31T10:00:00",
                    model="claude-3-opus",
                    request_messages=[
                        ConversationMessage(message_type=MessageType.USER, content="Hello"),
                    ],
                    response_messages=[
                        ConversationMessage(message_type=MessageType.ASSISTANT, content="Hi"),
                    ],
                    annotations=[],
                ),
                ConversationTurn(
                    call_id="call-2",
                    timestamp="2026-03-31T10:00:30",
                    model="claude-3-opus",
                    request_messages=[
                        ConversationMessage(message_type=MessageType.USER, content="Help"),
                    ],
                    response_messages=[
                        ConversationMessage(
                            message_type=MessageType.TOOL_CALL,
                            content="{}",
                            tool_name="read_file",
                            tool_call_id="tc-1",
                            tool_input={"path": "/tmp/x"},
                        ),
                    ],
                    annotations=[],
                ),
            ],
            total_policy_interventions=0,
            models_used=["claude-3-opus"],
        )

        result = export_session_jsonl(session)
        lines = result.strip().split("\n")
        assert len(lines) == 2

        line1 = json.loads(lines[0])
        assert line1["call_id"] == "call-1"
        assert line1["session_id"] == "sess-1"
        assert line1["model"] == "claude-3-opus"
        assert len(line1["request_messages"]) == 1
        assert len(line1["response_messages"]) == 1

        line2 = json.loads(lines[1])
        assert line2["call_id"] == "call-2"
        assert line2["response_messages"][0]["tool_name"] == "read_file"

    def test_empty_session_returns_empty_string(self):
        session = SessionDetail(
            session_id="sess-empty",
            first_timestamp="2026-03-31T10:00:00",
            last_timestamp="2026-03-31T10:00:00",
            turns=[],
            total_policy_interventions=0,
            models_used=[],
        )
        result = export_session_jsonl(session)
        assert result == ""

    def test_includes_original_messages_when_modified(self):
        session = SessionDetail(
            session_id="sess-mod",
            first_timestamp="2026-03-31T10:00:00",
            last_timestamp="2026-03-31T10:01:00",
            turns=[
                ConversationTurn(
                    call_id="call-mod",
                    timestamp="2026-03-31T10:00:00",
                    model="claude-3-opus",
                    request_messages=[
                        ConversationMessage(message_type=MessageType.USER, content="Hello"),
                    ],
                    response_messages=[
                        ConversationMessage(message_type=MessageType.ASSISTANT, content="[Link]\n\nHi"),
                    ],
                    original_response_messages=[
                        ConversationMessage(message_type=MessageType.ASSISTANT, content="Hi"),
                    ],
                    annotations=[],
                    had_policy_intervention=True,
                    response_was_modified=True,
                ),
            ],
            total_policy_interventions=1,
            models_used=["claude-3-opus"],
        )

        result = export_session_jsonl(session)
        record = json.loads(result)

        assert record["response_was_modified"] is True
        assert record["request_was_modified"] is False
        assert record["original_response_messages"][0]["content"] == "Hi"
        assert "original_request_messages" not in record


def _mock_detail_pool(rows: list[dict]) -> MagicMock:
    """Build a mock DatabasePool whose single fetch returns the given event rows."""
    mock_conn = AsyncMock()
    mock_conn.fetch.return_value = rows
    mock_pool = MagicMock()
    mock_pool.connection.return_value.__aenter__.return_value = mock_conn
    return mock_pool


def _request_event(call_id: str, minute: int, messages: list[dict], **payload_extra) -> dict:
    """Build a transaction.request_recorded event row for a cumulative session."""
    payload = {
        "final_model": "claude-3-opus",
        "final_request": {"messages": messages, "max_tokens": 4096},
    }
    payload.update(payload_extra)
    return {
        "call_id": call_id,
        "event_type": "transaction.request_recorded",
        "payload": payload,
        "created_at": datetime(2025, 1, 15, 10, minute, 0),
    }


def _response_event(call_id: str, minute: int, text: str) -> dict:
    return {
        "call_id": call_id,
        "event_type": "transaction.streaming_response_recorded",
        "payload": {"final_response": {"role": "assistant", "content": [{"type": "text", "text": text}]}},
        "created_at": datetime(2025, 1, 15, 10, minute, 30),
    }


class TestCumulativeRequestDedup:
    """Session detail strips the re-sent conversation prefix from each turn.

    Agent clients (Claude Code) re-send the full conversation history on
    every request, so raw per-turn request payloads are cumulative and the
    detail response used to grow O(turns^2). The service now returns only
    each turn's new messages (request_delta_start marks the boundary for
    turns that must keep full arrays).
    """

    @pytest.mark.asyncio
    async def test_unmodified_turns_return_only_new_messages(self):
        turn1_messages = [{"role": "user", "content": "Q1"}]
        turn2_messages = [
            {"role": "user", "content": "Q1"},
            {"role": "assistant", "content": "A1"},
            {"role": "user", "content": "Q2"},
        ]
        turn3_messages = turn2_messages + [
            {"role": "assistant", "content": "A2"},
            {"role": "user", "content": "Q3"},
        ]
        rows = [
            _request_event("call-1", 0, turn1_messages),
            _response_event("call-1", 0, "A1"),
            _request_event("call-2", 1, turn2_messages),
            _response_event("call-2", 1, "A2"),
            _request_event("call-3", 2, turn3_messages),
            _response_event("call-3", 2, "A3"),
        ]

        result = await fetch_session_detail("session-1", _mock_detail_pool(rows))

        assert [m.content for m in result.turns[0].request_messages] == ["Q1"]
        assert [m.content for m in result.turns[1].request_messages] == ["A1", "Q2"]
        assert [m.content for m in result.turns[2].request_messages] == ["A2", "Q3"]
        assert all(turn.request_delta_start == 0 for turn in result.turns)
        # Response messages are per-turn already and must be untouched.
        assert [m.content for m in result.turns[0].response_messages] == ["A1"]
        assert [m.content for m in result.turns[2].response_messages] == ["A3"]

    @pytest.mark.asyncio
    async def test_payload_size_grows_linearly_not_quadratically(self):
        """Total messages across turns equals the conversation length, not its square."""
        n_turns = 10
        rows = []
        cumulative: list[dict] = []
        for i in range(n_turns):
            cumulative = cumulative + [
                {"role": "user", "content": f"Q{i}"},
            ]
            rows.append(_request_event(f"call-{i}", i, list(cumulative)))
            rows.append(_response_event(f"call-{i}", i, f"A{i}"))
            cumulative = cumulative + [{"role": "assistant", "content": f"A{i}"}]

        result = await fetch_session_detail("session-1", _mock_detail_pool(rows))

        total_request_messages = sum(len(t.request_messages) for t in result.turns)
        # Each turn contributes exactly its new messages (user + prior assistant),
        # so the total is 2*n - 1, not sum(1..2n) ~ n^2.
        assert total_request_messages == 2 * n_turns - 1

    @pytest.mark.asyncio
    async def test_modified_turn_keeps_full_arrays_with_delta_start(self):
        turn1_messages = [{"role": "user", "content": "Q1"}]
        turn2_original = [
            {"role": "user", "content": "Q1"},
            {"role": "assistant", "content": "A1"},
            {"role": "user", "content": "Q2"},
        ]
        turn2_final = [
            {"role": "user", "content": "Q1"},
            {"role": "assistant", "content": "A1"},
            {"role": "user", "content": "Q2 [redacted]"},
        ]
        turn3_messages = turn2_final + [
            {"role": "assistant", "content": "A2"},
            {"role": "user", "content": "Q3"},
        ]
        rows = [
            _request_event("call-1", 0, turn1_messages),
            _request_event("call-2", 1, turn2_final, original_request={"messages": turn2_original}),
            _request_event("call-3", 2, turn3_messages),
        ]

        result = await fetch_session_detail("session-1", _mock_detail_pool(rows))

        modified_turn = result.turns[1]
        assert modified_turn.request_was_modified is True
        # Full arrays preserved so original-vs-final diff lines up index-by-index.
        assert len(modified_turn.request_messages) == 3
        assert modified_turn.original_request_messages is not None
        assert len(modified_turn.original_request_messages) == 3
        # Delta boundary points at this turn's new messages.
        assert modified_turn.request_delta_start == 1
        assert [m.content for m in modified_turn.request_messages[modified_turn.request_delta_start :]] == [
            "A1",
            "Q2 [redacted]",
        ]
        # Following turn dedups against the modified turn's full length.
        assert [m.content for m in result.turns[2].request_messages] == ["A2", "Q3"]

    @pytest.mark.asyncio
    async def test_preflight_turns_kept_whole_and_do_not_advance_baseline(self):
        turn1_messages = [{"role": "user", "content": "Q1"}]
        probe_messages = [{"role": "user", "content": "quota"}]
        turn2_messages = [
            {"role": "user", "content": "Q1"},
            {"role": "assistant", "content": "A1"},
            {"role": "user", "content": "Q2"},
        ]
        probe = _request_event("call-probe", 1, probe_messages)
        probe["payload"]["final_request"]["max_tokens"] = 1
        rows = [
            _request_event("call-1", 0, turn1_messages),
            probe,
            _request_event("call-2", 2, turn2_messages),
        ]

        result = await fetch_session_detail("session-1", _mock_detail_pool(rows))

        # Probe turn untouched.
        assert [m.content for m in result.turns[1].request_messages] == ["quota"]
        assert result.turns[1].request_delta_start == 0
        # Turn after the probe still dedups against turn 1, not the probe.
        assert [m.content for m in result.turns[2].request_messages] == ["A1", "Q2"]

    @pytest.mark.asyncio
    async def test_title_generation_preflight_kept_whole(self):
        turn1_messages = [{"role": "user", "content": "Q1"}]
        title_messages = [{"role": "user", "content": "Summarize this session"}]
        title = _request_event("call-title", 1, title_messages)
        title["payload"]["final_request"]["max_tokens"] = 128
        title["payload"]["final_request"]["output_config"] = {"format": {"type": "json_schema", "schema": {}}}
        rows = [
            _request_event("call-1", 0, turn1_messages),
            title,
        ]

        result = await fetch_session_detail("session-1", _mock_detail_pool(rows))

        assert [m.content for m in result.turns[1].request_messages] == ["Summarize this session"]
        assert result.turns[1].request_delta_start == 0

    @pytest.mark.asyncio
    async def test_shrinking_history_resets_baseline(self):
        """Context compaction (shorter request than the previous turn) keeps the turn whole."""
        turn1_messages = [
            {"role": "user", "content": "Q1"},
            {"role": "assistant", "content": "A1"},
            {"role": "user", "content": "Q2"},
        ]
        compacted_messages = [{"role": "user", "content": "Summary of Q1/Q2"}]
        turn3_messages = compacted_messages + [
            {"role": "assistant", "content": "A3"},
            {"role": "user", "content": "Q4"},
        ]
        rows = [
            _request_event("call-1", 0, turn1_messages),
            _request_event("call-2", 1, compacted_messages),
            _request_event("call-3", 2, turn3_messages),
        ]

        result = await fetch_session_detail("session-1", _mock_detail_pool(rows))

        # Compacted turn kept whole (previous behavior dropped it entirely).
        assert [m.content for m in result.turns[1].request_messages] == ["Summary of Q1/Q2"]
        assert result.turns[1].request_delta_start == 0
        # Baseline restarts from the compacted turn.
        assert [m.content for m in result.turns[2].request_messages] == ["A3", "Q4"]

    def test_markdown_export_does_not_repeat_history(self):
        turns = [
            ConversationTurn(
                call_id="call-1",
                timestamp="2026-03-31T10:00:00",
                model="claude-3-opus",
                request_messages=[ConversationMessage(message_type=MessageType.USER, content="UNIQUE-Q1")],
                response_messages=[ConversationMessage(message_type=MessageType.ASSISTANT, content="A1")],
                annotations=[],
            ),
            # Modified turn: full cumulative array with delta boundary.
            ConversationTurn(
                call_id="call-2",
                timestamp="2026-03-31T10:01:00",
                model="claude-3-opus",
                request_messages=[
                    ConversationMessage(message_type=MessageType.USER, content="UNIQUE-Q1"),
                    ConversationMessage(message_type=MessageType.ASSISTANT, content="A1"),
                    ConversationMessage(message_type=MessageType.USER, content="Q2"),
                ],
                response_messages=[],
                annotations=[],
                request_was_modified=True,
                request_delta_start=1,
            ),
        ]
        session = SessionDetail(
            session_id="sess-1",
            first_timestamp="2026-03-31T10:00:00",
            last_timestamp="2026-03-31T10:01:00",
            turns=turns,
            total_policy_interventions=0,
            models_used=["claude-3-opus"],
        )

        markdown = export_session_markdown(session)

        assert markdown.count("UNIQUE-Q1") == 1

    def test_jsonl_export_respects_delta_start(self):
        turn = ConversationTurn(
            call_id="call-2",
            timestamp="2026-03-31T10:01:00",
            model="claude-3-opus",
            request_messages=[
                ConversationMessage(message_type=MessageType.USER, content="Q1"),
                ConversationMessage(message_type=MessageType.ASSISTANT, content="A1"),
                ConversationMessage(message_type=MessageType.USER, content="Q2"),
            ],
            response_messages=[],
            annotations=[],
            request_was_modified=True,
            request_delta_start=1,
        )
        session = SessionDetail(
            session_id="sess-1",
            first_timestamp="2026-03-31T10:01:00",
            last_timestamp="2026-03-31T10:01:00",
            turns=[turn],
            total_policy_interventions=0,
            models_used=["claude-3-opus"],
        )

        record = json.loads(export_session_jsonl(session))

        assert [m["content"] for m in record["request_messages"]] == ["A1", "Q2"]
