"""Streaming block-ordering tests for TextModifierPolicy."""

from __future__ import annotations

import pytest
from anthropic.types import (
    InputJSONDelta,
    Message,
    MessageDeltaUsage,
    RawContentBlockDeltaEvent,
    RawContentBlockStartEvent,
    RawContentBlockStopEvent,
    RawMessageDeltaEvent,
    RawMessageStartEvent,
    RawMessageStopEvent,
    ServerToolUseBlock,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolUseBlock,
    Usage,
    WebSearchToolResultBlock,
)
from anthropic.types.raw_message_delta_event import Delta
from tests.luthien_proxy.fixtures.policy_context import make_policy_context

from luthien_proxy.pipeline.stream_protocol_validator import validate_anthropic_event_ordering
from luthien_proxy.policies.onboarding_policy import OnboardingPolicy
from luthien_proxy.policy_core import TextModifierPolicy

SUFFIX = " [suffix]"


class SuffixPolicy(TextModifierPolicy):
    def extra_text(self) -> str | None:
        return SUFFIX


class PlainPolicy(TextModifierPolicy):
    def modify_text(self, text: str) -> str:
        return text.upper()


def text_block(index: int, text: str) -> list:
    return [
        RawContentBlockStartEvent(
            type="content_block_start", index=index, content_block=TextBlock(type="text", text="")
        ),
        RawContentBlockDeltaEvent(
            type="content_block_delta", index=index, delta=TextDelta(type="text_delta", text=text)
        ),
        RawContentBlockStopEvent(type="content_block_stop", index=index),
    ]


def tool_use_block(index: int) -> list:
    return [
        RawContentBlockStartEvent(
            type="content_block_start",
            index=index,
            content_block=ToolUseBlock(type="tool_use", id="t1", name="Read", input={}),
        ),
        RawContentBlockDeltaEvent(
            type="content_block_delta", index=index, delta=InputJSONDelta(type="input_json_delta", partial_json="{}")
        ),
        RawContentBlockStopEvent(type="content_block_stop", index=index),
    ]


def thinking_block(index: int) -> list:
    return [
        RawContentBlockStartEvent(
            type="content_block_start",
            index=index,
            content_block=ThinkingBlock(type="thinking", thinking="", signature=""),
        ),
        RawContentBlockDeltaEvent(
            type="content_block_delta", index=index, delta=ThinkingDelta(type="thinking_delta", thinking="hmm")
        ),
        RawContentBlockStopEvent(type="content_block_stop", index=index),
    ]


def web_search_blocks(index: int) -> list:
    return [
        RawContentBlockStartEvent(
            type="content_block_start",
            index=index,
            content_block=ServerToolUseBlock(type="server_tool_use", id="s1", name="web_search", input={}),
        ),
        RawContentBlockStopEvent(type="content_block_stop", index=index),
        RawContentBlockStartEvent(
            type="content_block_start",
            index=index + 1,
            content_block=WebSearchToolResultBlock(type="web_search_tool_result", tool_use_id="s1", content=[]),
        ),
        RawContentBlockStopEvent(type="content_block_stop", index=index + 1),
    ]


def message(*blocks: list, stop_reason: str = "end_turn") -> list:
    start = RawMessageStartEvent(
        type="message_start",
        message=Message(
            id="msg_1",
            type="message",
            role="assistant",
            model="claude-test",
            content=[],
            stop_reason=None,
            stop_sequence=None,
            usage=Usage(input_tokens=1, output_tokens=0),
        ),
    )
    end = [
        RawMessageDeltaEvent(
            type="message_delta",
            delta=Delta(stop_reason=stop_reason, stop_sequence=None),
            usage=MessageDeltaUsage(output_tokens=5),
        ),
        RawMessageStopEvent(type="message_stop"),
    ]
    return [start, *[event for block in blocks for event in block], *end]


async def run_stream(policy: TextModifierPolicy, events: list, request: dict | None = None) -> list:
    context = make_policy_context()
    await policy.on_anthropic_request(request or {"messages": [{"role": "user", "content": "hi"}]}, context)
    output = []
    for event in events:
        output.extend(await policy.on_anthropic_stream_event(event, context))
    output.extend(await policy.on_anthropic_stream_complete(context))
    return output


def text_by_block(events: list) -> dict[int, str]:
    texts: dict[int, str] = {}
    for event in events:
        if isinstance(event, RawContentBlockDeltaEvent) and isinstance(event.delta, TextDelta):
            texts[event.index] = texts.get(event.index, "") + event.delta.text
    return texts


def event_shape(events: list) -> list[str]:
    return [f"{event.type}:{getattr(event, 'index', '')}" for event in events if "content_block" in event.type]


class TestBlocksNeverOverlap:
    @pytest.mark.asyncio
    async def test_two_text_blocks_close_in_order_and_suffix_goes_to_the_last(self):
        output = await run_stream(SuffixPolicy(), message(text_block(0, "first"), text_block(1, "second")))

        validate_anthropic_event_ordering(output).assert_valid()
        assert event_shape(output) == [
            "content_block_start:0",
            "content_block_delta:0",
            "content_block_stop:0",
            "content_block_start:1",
            "content_block_delta:1",
            "content_block_delta:1",
            "content_block_stop:1",
        ]
        assert text_by_block(output) == {0: "first", 1: "second" + SUFFIX}

    @pytest.mark.asyncio
    async def test_three_text_blocks(self):
        output = await run_stream(SuffixPolicy(), message(text_block(0, "a"), text_block(1, "b"), text_block(2, "c")))
        validate_anthropic_event_ordering(output).assert_valid()
        assert text_by_block(output) == {0: "a", 1: "b", 2: "c" + SUFFIX}

    @pytest.mark.asyncio
    async def test_server_tool_after_text_gets_the_suffix_flushed_first(self):
        output = await run_stream(
            SuffixPolicy(), message(text_block(0, "searching"), web_search_blocks(1), text_block(3, "found it"))
        )
        validate_anthropic_event_ordering(output).assert_valid()
        assert text_by_block(output) == {0: "searching" + SUFFIX, 3: "found it"}

    @pytest.mark.asyncio
    async def test_thinking_after_text_gets_the_suffix_flushed_first(self):
        output = await run_stream(
            SuffixPolicy(), message(text_block(0, "plan"), thinking_block(1), tool_use_block(2), stop_reason="tool_use")
        )
        validate_anthropic_event_ordering(output).assert_valid()
        assert text_by_block(output) == {0: "plan" + SUFFIX}

    @pytest.mark.asyncio
    async def test_text_text_tool_use_puts_the_suffix_on_the_second_text(self):
        output = await run_stream(
            SuffixPolicy(),
            message(text_block(0, "a"), text_block(1, "b"), tool_use_block(2), stop_reason="tool_use"),
        )
        validate_anthropic_event_ordering(output).assert_valid()
        assert text_by_block(output) == {0: "a", 1: "b" + SUFFIX}

    @pytest.mark.asyncio
    async def test_thinking_then_text(self):
        output = await run_stream(SuffixPolicy(), message(thinking_block(0), text_block(1, "answer")))
        validate_anthropic_event_ordering(output).assert_valid()
        assert text_by_block(output) == {1: "answer" + SUFFIX}

    @pytest.mark.asyncio
    async def test_text_then_tool_use_is_unchanged(self):
        output = await run_stream(
            SuffixPolicy(), message(text_block(0, "check"), tool_use_block(1), stop_reason="tool_use")
        )
        validate_anthropic_event_ordering(output).assert_valid()
        assert text_by_block(output) == {0: "check" + SUFFIX}

    @pytest.mark.asyncio
    async def test_suffix_is_never_written_into_a_non_text_block(self):
        output = await run_stream(SuffixPolicy(), message(thinking_block(0), tool_use_block(1), stop_reason="tool_use"))
        validate_anthropic_event_ordering(output).assert_valid()
        assert text_by_block(output) == {}

    @pytest.mark.asyncio
    async def test_stream_cut_before_message_delta_still_closes_every_block(self):
        events = message(text_block(0, "a"), text_block(1, "b"))[:-2]
        output = await run_stream(SuffixPolicy(), events)
        assert event_shape(output)[-1] == "content_block_stop:1"
        assert text_by_block(output) == {0: "a", 1: "b" + SUFFIX}

    @pytest.mark.asyncio
    async def test_suffix_is_emitted_exactly_once(self):
        output = await run_stream(
            SuffixPolicy(),
            message(text_block(0, "a"), text_block(1, "b"), web_search_blocks(2), text_block(4, "c")),
        )
        validate_anthropic_event_ordering(output).assert_valid()
        assert "".join(text_by_block(output).values()).count(SUFFIX) == 1

    @pytest.mark.asyncio
    async def test_policy_without_extra_text_passes_blocks_straight_through(self):
        events = message(text_block(0, "a"), text_block(1, "b"))
        output = await run_stream(PlainPolicy(), events)
        assert event_shape(output) == event_shape(events)
        assert text_by_block(output) == {0: "A", 1: "B"}


class TestStreamingMatchesNonStreaming:
    @pytest.mark.asyncio
    async def test_two_text_blocks_suffix_lands_on_the_same_block(self):
        policy = SuffixPolicy()
        response = {"content": [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}]}
        await policy.on_anthropic_response(response, make_policy_context())
        streamed = await run_stream(policy, message(text_block(0, "first"), text_block(1, "second")))

        assert [block["text"] for block in response["content"]] == list(text_by_block(streamed).values())


class TestOnboardingPolicyFirstTurn:
    @pytest.mark.asyncio
    async def test_two_text_blocks_on_the_first_turn_stay_valid(self):
        policy = OnboardingPolicy({"gateway_url": "http://localhost:9999"})
        output = await run_stream(policy, message(text_block(0, "Hi."), text_block(1, "More.")))

        validate_anthropic_event_ordering(output).assert_valid()
        texts = text_by_block(output)
        assert texts[0] == "Hi."
        assert texts[1].startswith("More.") and len(texts[1]) > len("More.")
