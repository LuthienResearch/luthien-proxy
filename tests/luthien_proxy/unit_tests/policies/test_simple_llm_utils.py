"""Unit tests for simple_llm_utils module.

Tests for the utility functions used by SimpleLLMPolicy:
- Judge prompt building
- Judge action parsing (pass/replace with text and tool blocks)
- Judge call via an `InferenceProvider`
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from luthien_proxy.inference.base import (
    InferenceInvalidCredentialError,
    InferenceProviderError,
    InferenceResult,
    InferenceTimeoutError,
)
from luthien_proxy.policies.simple_llm_utils import (
    BlockDescriptor,
    JudgeAction,
    SimpleLLMJudgeConfig,
    build_judge_prompt,
    call_simple_llm_judge,
    parse_judge_action,
)


def _mock_provider(text: str) -> MagicMock:
    provider = MagicMock()
    provider.complete = AsyncMock(return_value=InferenceResult.from_text(text))
    return provider


def _mock_provider_raising(exc: Exception) -> MagicMock:
    provider = MagicMock()
    provider.complete = AsyncMock(side_effect=exc)
    return provider


class TestSimpleLLMJudgeConfig:
    """Test config model validation and defaults."""

    def test_defaults(self):
        config = SimpleLLMJudgeConfig(instructions="Be safe")
        assert config.model == "claude-haiku-4-5"
        assert config.api_base is None
        assert config.temperature == 0.0
        assert config.max_tokens == 4096
        assert config.on_error == "pass"
        assert config.max_retries == 2
        assert config.retry_delay == 0.5
        assert config.inference_provider is None
        assert config.auth_provider is None

    def test_frozen(self):
        config = SimpleLLMJudgeConfig(instructions="Be safe")
        with pytest.raises(Exception):
            config.model = "other"  # type: ignore[misc]

    def test_on_error_validation(self):
        SimpleLLMJudgeConfig(instructions="Be safe", on_error="pass")
        SimpleLLMJudgeConfig(instructions="Be safe", on_error="block")
        with pytest.raises(Exception):
            SimpleLLMJudgeConfig(instructions="Be safe", on_error="ignore")


class TestBlockDescriptor:
    def test_text_block(self):
        b = BlockDescriptor(type="text", content="hello")
        assert b.type == "text"
        assert b.content == "hello"

    def test_tool_block(self):
        b = BlockDescriptor(type="tool_use", content='{"name":"foo","input":{}}')
        assert b.type == "tool_use"

    def test_frozen(self):
        b = BlockDescriptor(type="text", content="hello")
        with pytest.raises(Exception):
            b.type = "tool_use"  # type: ignore[misc]


class TestParseJudgeAction:
    """Test parsing judge responses into JudgeAction."""

    def test_pass_action(self):
        raw = '{"action": "pass"}'
        result = parse_judge_action(raw)
        assert result.action == "pass"
        assert result.blocks is None

    def test_replace_with_text_block(self):
        raw = json.dumps(
            {
                "action": "replace",
                "blocks": [{"type": "text", "text": "safe response"}],
            }
        )
        result = parse_judge_action(raw)
        assert result.action == "replace"
        assert result.blocks is not None
        assert len(result.blocks) == 1
        assert result.blocks[0].type == "text"
        assert result.blocks[0].text == "safe response"

    def test_replace_with_tool_block(self):
        raw = json.dumps(
            {
                "action": "replace",
                "blocks": [
                    {
                        "type": "tool_use",
                        "name": "safe_tool",
                        "input": {"key": "value"},
                    }
                ],
            }
        )
        result = parse_judge_action(raw)
        assert result.action == "replace"
        assert result.blocks is not None
        assert result.blocks[0].type == "tool_use"
        assert result.blocks[0].name == "safe_tool"
        assert result.blocks[0].input == {"key": "value"}

    def test_replace_with_multiple_blocks(self):
        raw = json.dumps(
            {
                "action": "replace",
                "blocks": [
                    {"type": "text", "text": "first"},
                    {"type": "text", "text": "second"},
                ],
            }
        )
        result = parse_judge_action(raw)
        assert result.blocks is not None
        assert len(result.blocks) == 2

    def test_fenced_json(self):
        raw = '```json\n{"action": "pass"}\n```'
        result = parse_judge_action(raw)
        assert result.action == "pass"

    def test_invalid_action(self):
        raw = '{"action": "block"}'
        with pytest.raises(ValueError, match="action must be"):
            parse_judge_action(raw)

    def test_missing_action(self):
        raw = '{"blocks": []}'
        with pytest.raises(ValueError, match="missing.*action"):
            parse_judge_action(raw)

    def test_replace_missing_blocks(self):
        raw = '{"action": "replace"}'
        with pytest.raises(ValueError, match="non-empty.*blocks"):
            parse_judge_action(raw)

    def test_replace_empty_blocks(self):
        raw = '{"action": "replace", "blocks": []}'
        with pytest.raises(ValueError, match="non-empty.*blocks"):
            parse_judge_action(raw)

    def test_text_block_missing_text(self):
        raw = json.dumps(
            {
                "action": "replace",
                "blocks": [{"type": "text"}],
            }
        )
        with pytest.raises(ValueError, match="text.*required"):
            parse_judge_action(raw)

    def test_tool_block_missing_name(self):
        raw = json.dumps(
            {
                "action": "replace",
                "blocks": [{"type": "tool_use", "input": {}}],
            }
        )
        with pytest.raises(ValueError, match="name.*required"):
            parse_judge_action(raw)

    def test_block_missing_type(self):
        raw = json.dumps(
            {
                "action": "replace",
                "blocks": [{"text": "hello"}],
            }
        )
        with pytest.raises(ValueError, match="type"):
            parse_judge_action(raw)

    def test_invalid_json(self):
        with pytest.raises(ValueError, match="JSON"):
            parse_judge_action("not json")

    @pytest.mark.parametrize(
        ("block", "message"),
        [
            ({"type": "text", "text": {"nested": "object"}}, "'text' must be a string"),
            ({"type": "text", "text": 42}, "'text' must be a string"),
            ({"type": "text", "text": None}, "'text' must be a string"),
            ({"type": "tool_use", "name": "Bash", "input": "rm -rf /"}, "'input' must be a JSON object"),
            ({"type": "tool_use", "name": "Bash", "input": ["rm", "-rf", "/"]}, "'input' must be a JSON object"),
            ({"type": "tool_use", "name": "Bash", "input": 0}, "'input' must be a JSON object"),
            ({"type": "tool_use", "name": "Bash", "input": None}, "'input' must be a JSON object"),
            ({"type": "tool_use", "name": "", "input": {}}, "'name' must be a non-empty string"),
            ({"type": "tool_use", "name": ["Bash"], "input": {}}, "'name' must be a non-empty string"),
            ({"type": "image", "text": "x"}, "must be 'text' or 'tool_use'"),
            ({"type": "thinking", "text": "x"}, "must be 'text' or 'tool_use'"),
            ("just a string", "must be a JSON object"),
            (["text", "hi"], "must be a JSON object"),
        ],
    )
    def test_replacement_block_that_cannot_go_on_the_wire_is_rejected(self, block, message):
        raw = json.dumps({"action": "replace", "blocks": [{"type": "text", "text": "ok"}, block]})
        with pytest.raises(ValueError, match=message):
            parse_judge_action(raw)

    @pytest.mark.parametrize("blocks", [{"type": "text", "text": "hi"}, "text", 5])
    def test_blocks_must_be_a_list(self, blocks):
        with pytest.raises(ValueError, match="non-empty.*blocks"):
            parse_judge_action(json.dumps({"action": "replace", "blocks": blocks}))

    def test_tool_block_without_input_gets_an_empty_object(self):
        result = parse_judge_action(json.dumps({"action": "replace", "blocks": [{"type": "tool_use", "name": "Ls"}]}))
        assert result.blocks is not None
        assert result.blocks[0].input == {}

    def test_rejection_message_does_not_echo_the_block_type(self):
        with pytest.raises(ValueError) as error:
            parse_judge_action(json.dumps({"action": "replace", "blocks": [{"type": "secret-payload-xyz"}]}))
        assert "secret-payload-xyz" not in str(error.value)


class TestBuildJudgePrompt:
    """Test prompt construction."""

    def test_basic_structure(self):
        prompt = build_judge_prompt(
            instructions="Be safe",
            current_block=BlockDescriptor(type="text", content="hello"),
            previous_blocks=(),
        )
        assert len(prompt) == 2
        assert prompt[0]["role"] == "system"
        assert prompt[1]["role"] == "user"

    def test_instructions_in_system(self):
        prompt = build_judge_prompt(
            instructions="Block harmful content",
            current_block=BlockDescriptor(type="text", content="test"),
            previous_blocks=(),
        )
        assert "Block harmful content" in prompt[0]["content"]

    def test_json_schema_in_system(self):
        prompt = build_judge_prompt(
            instructions="Be safe",
            current_block=BlockDescriptor(type="text", content="test"),
            previous_blocks=(),
        )
        system = prompt[0]["content"]
        assert "pass" in system
        assert "replace" in system
        assert "blocks" in system

    def test_current_block_in_user(self):
        prompt = build_judge_prompt(
            instructions="Be safe",
            current_block=BlockDescriptor(type="text", content="the actual content"),
            previous_blocks=(),
        )
        assert "the actual content" in prompt[1]["content"]

    def test_previous_blocks_included(self):
        prompt = build_judge_prompt(
            instructions="Be safe",
            current_block=BlockDescriptor(type="text", content="current"),
            previous_blocks=(BlockDescriptor(type="text", content="previous stuff"),),
        )
        user_msg = prompt[1]["content"]
        assert "previous stuff" in user_msg
        assert "current" in user_msg

    def test_system_explains_thinking_blocks(self):
        prompt = build_judge_prompt(
            instructions="Be safe",
            current_block=BlockDescriptor(type="thinking", content="plan"),
            previous_blocks=(),
        )
        assert '"thinking"' in prompt[0]["content"]

    def test_judge_thinking_defaults_on(self):
        assert SimpleLLMJudgeConfig(instructions="Be safe").judge_thinking is True


class TestReplacementTools:
    """The judge may rewrite the judged tool call, but not make up another one."""

    BASH_CALL = BlockDescriptor(type="tool_use", content='Bash({"command": "pip list"})', tool_name="Bash")
    TEXT = BlockDescriptor(type="text", content="Bash")
    UNNAMED_CALL = BlockDescriptor(type="tool_use", content="({})", tool_name="")

    @staticmethod
    async def _judge(judged_block: BlockDescriptor, *blocks: dict) -> JudgeAction:
        return await call_simple_llm_judge(
            config=SimpleLLMJudgeConfig(instructions="Be safe", max_retries=0),
            current_block=judged_block,
            previous_blocks=(),
            provider=_mock_provider(json.dumps({"action": "replace", "blocks": list(blocks)})),
        )

    @pytest.mark.asyncio
    async def test_rewriting_the_judged_tool_call_is_allowed(self):
        action = await self._judge(
            self.BASH_CALL,
            {"type": "text", "text": "Using uv."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "uv pip list"}},
        )

        assert action.blocks is not None
        assert action.blocks[1].input == {"command": "uv pip list"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("judged_block", [BASH_CALL, TEXT, UNNAMED_CALL])
    @pytest.mark.parametrize("name", ["Write", "bash", "Bash "])
    async def test_calling_another_tool_is_a_failed_judge_call(self, judged_block, name):
        with pytest.raises(ValueError, match="Judge can't replace"):
            await self._judge(
                judged_block, {"type": "text", "text": "ok"}, {"type": "tool_use", "name": name, "input": {}}
            )

    @pytest.mark.asyncio
    async def test_replacing_text_with_a_tool_call_is_a_failed_judge_call(self):
        with pytest.raises(ValueError, match="Judge can't replace"):
            await self._judge(self.TEXT, {"type": "tool_use", "name": "Bash", "input": {}})


class TestCallSimpleLLMJudge:
    """Test the judge-call wrapper against a mocked `InferenceProvider`."""

    @pytest.mark.asyncio
    async def test_pass_result(self):
        config = SimpleLLMJudgeConfig(instructions="Be safe", model="test-model")
        provider = _mock_provider('{"action": "pass"}')
        result = await call_simple_llm_judge(
            config=config,
            current_block=BlockDescriptor(type="text", content="hello"),
            previous_blocks=(),
            provider=provider,
        )
        assert result.action == "pass"

    @pytest.mark.asyncio
    async def test_replace_result(self):
        config = SimpleLLMJudgeConfig(instructions="Be safe", model="test-model")
        response_data = json.dumps(
            {
                "action": "replace",
                "blocks": [{"type": "text", "text": "sanitized"}],
            }
        )
        provider = _mock_provider(response_data)
        result = await call_simple_llm_judge(
            config=config,
            current_block=BlockDescriptor(type="text", content="bad"),
            previous_blocks=(),
            provider=provider,
        )
        assert result.action == "replace"
        assert result.blocks is not None
        assert result.blocks[0].text == "sanitized"

    @pytest.mark.asyncio
    async def test_uses_json_response_format(self):
        config = SimpleLLMJudgeConfig(instructions="Be safe", model="test-model")
        provider = _mock_provider('{"action": "pass"}')
        await call_simple_llm_judge(
            config=config,
            current_block=BlockDescriptor(type="text", content="hello"),
            previous_blocks=(),
            provider=provider,
        )
        call_kwargs = provider.complete.call_args.kwargs
        assert call_kwargs["response_format"] == {"type": "json_object"}

    @pytest.mark.asyncio
    async def test_passes_credential_override(self):
        """`credential_override` is forwarded to the provider."""
        config = SimpleLLMJudgeConfig(instructions="Be safe", model="test-model")
        provider = _mock_provider('{"action": "pass"}')
        fake_cred = object()  # sentinel — provider is mocked, type doesn't matter
        await call_simple_llm_judge(
            config=config,
            current_block=BlockDescriptor(type="text", content="hello"),
            previous_blocks=(),
            provider=provider,
            credential_override=fake_cred,  # type: ignore[arg-type]
        )
        call_kwargs = provider.complete.call_args.kwargs
        assert call_kwargs["credential_override"] is fake_cred

    @pytest.mark.asyncio
    async def test_error_propagation_after_retries(self):
        """All attempts fail → raises the last exception."""
        config = SimpleLLMJudgeConfig(
            instructions="Be safe",
            model="test-model",
            max_retries=2,
            retry_delay=0,
        )
        provider = _mock_provider_raising(RuntimeError("LLM failed"))
        with pytest.raises(RuntimeError, match="LLM failed"):
            await call_simple_llm_judge(
                config=config,
                current_block=BlockDescriptor(type="text", content="hello"),
                previous_blocks=(),
                provider=provider,
            )
        assert provider.complete.call_count == 3  # 1 initial + 2 retries

    @pytest.mark.asyncio
    async def test_no_retries_when_max_retries_zero(self):
        config = SimpleLLMJudgeConfig(
            instructions="Be safe",
            model="test-model",
            max_retries=0,
            retry_delay=0,
        )
        provider = _mock_provider_raising(RuntimeError("LLM failed"))
        with pytest.raises(RuntimeError, match="LLM failed"):
            await call_simple_llm_judge(
                config=config,
                current_block=BlockDescriptor(type="text", content="hello"),
                previous_blocks=(),
                provider=provider,
            )
        assert provider.complete.call_count == 1

    @pytest.mark.asyncio
    async def test_retry_succeeds_on_second_attempt(self):
        config = SimpleLLMJudgeConfig(
            instructions="Be safe",
            model="test-model",
            max_retries=2,
            retry_delay=0,
        )
        provider = MagicMock()
        provider.complete = AsyncMock(
            side_effect=[
                RuntimeError("transient"),
                InferenceResult.from_text('{"action": "pass"}'),
            ]
        )
        result = await call_simple_llm_judge(
            config=config,
            current_block=BlockDescriptor(type="text", content="hello"),
            previous_blocks=(),
            provider=provider,
        )
        assert result.action == "pass"
        assert provider.complete.call_count == 2

    @pytest.mark.asyncio
    async def test_retry_on_parse_failure(self):
        """Parse failure on first attempt, valid response on retry."""
        config = SimpleLLMJudgeConfig(
            instructions="Be safe",
            model="test-model",
            max_retries=1,
            retry_delay=0,
        )
        provider = MagicMock()
        provider.complete = AsyncMock(
            side_effect=[
                InferenceResult.from_text("not valid json"),
                InferenceResult.from_text('{"action": "pass"}'),
            ]
        )
        result = await call_simple_llm_judge(
            config=config,
            current_block=BlockDescriptor(type="text", content="hello"),
            previous_blocks=(),
            provider=provider,
        )
        assert result.action == "pass"

    @pytest.mark.asyncio
    async def test_invalid_credential_fails_fast_without_retry(self):
        """A rejected credential (401/403) is permanent → no retry, raised immediately."""
        config = SimpleLLMJudgeConfig(
            instructions="Be safe",
            model="test-model",
            max_retries=2,
            retry_delay=5,  # would be a long wait if it (wrongly) retried
        )
        provider = _mock_provider_raising(InferenceInvalidCredentialError("rejected"))
        with pytest.raises(InferenceInvalidCredentialError):
            await call_simple_llm_judge(
                config=config,
                current_block=BlockDescriptor(type="text", content="hello"),
                previous_blocks=(),
                provider=provider,
            )
        assert provider.complete.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [
            InferenceTimeoutError("slow"),
            InferenceProviderError("5xx"),
            RuntimeError("boom"),
        ],
    )
    async def test_transient_errors_still_retry(self, exc):
        """Timeouts, provider errors, and generic failures retry up to max_retries."""
        config = SimpleLLMJudgeConfig(
            instructions="Be safe",
            model="test-model",
            max_retries=2,
            retry_delay=0,
        )
        provider = _mock_provider_raising(exc)
        with pytest.raises(type(exc)):
            await call_simple_llm_judge(
                config=config,
                current_block=BlockDescriptor(type="text", content="hello"),
                previous_blocks=(),
                provider=provider,
            )
        assert provider.complete.call_count == 3  # 1 initial + 2 retries


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
