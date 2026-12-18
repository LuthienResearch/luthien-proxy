"""Utilities for SimpleLLMPolicy judge calls.

Handles prompt construction, judge invocation, and response parsing for
the simple LLM policy that applies plain-English instructions to response
blocks.

As of PR #776 this module talks to `InferenceProvider` instances (usually
a `DirectApiProvider` against Anthropic) instead of LiteLLM. The caller
passes the resolved provider + optional credential override directly; we
don't own credential resolution at this layer.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from luthien_proxy.inference.base import InferenceInvalidCredentialError
from luthien_proxy.policies.tool_call_judge_utils import parse_judge_response

if TYPE_CHECKING:
    from luthien_proxy.credentials.credential import Credential
    from luthien_proxy.inference.base import InferenceProvider
    from luthien_proxy.llm.types.anthropic import JSONObject

from luthien_proxy.policy_core.block_descriptor import BlockDescriptor

logger = logging.getLogger(__name__)


class SimpleLLMJudgeConfig(BaseModel):
    """Configuration for SimpleLLMPolicy judge."""

    model: str = Field(
        default="claude-haiku-4-5",
        description="Model identifier for the judge call (e.g. 'claude-haiku-4-5').",
    )
    api_base: str | None = Field(
        default=None,
        description="Optional override for the judge backend endpoint. Leave null to use the provider's default.",
    )
    instructions: str = Field(description="Plain-English instructions for the judge")
    temperature: float = Field(default=0.0, description="Sampling temperature")
    max_tokens: int = Field(default=4096, description="Maximum output tokens")
    on_error: str = Field(
        default="pass",
        pattern=r"^(pass|block)$",
        description=(
            "Action when the judge call fails. 'pass' (default) allows content "
            "through with an injected warning that the safety judge was unavailable. "
            "'block' is fail-secure: content is rejected when the judge cannot "
            "evaluate it."
        ),
    )
    judge_thinking: bool = Field(
        default=True,
        description=(
            "Judge 'thinking' blocks before they reach the client. Each thinking block is "
            "held until it is complete and judged, so thinking no longer streams live and "
            "the first byte waits for a judge call. Set false to stream thinking unjudged."
        ),
    )
    max_retries: int = Field(
        default=2,
        ge=0,
        le=10,
        description="Max retry attempts on transient judge failures (0 = no retries).",
    )
    retry_delay: float = Field(
        default=0.5,
        ge=0.0,
        le=30.0,
        description="Seconds to wait between retries.",
    )
    inference_provider: str | dict | None = Field(
        default=None,
        description=(
            "Judge-side inference provider reference. Options: 'user_credentials' "
            "(default), {'provider': 'name'}, {'user_then_provider': {'name': 'x', "
            "'on_fallback': 'warn'}}."
        ),
    )
    auth_provider: str | dict | None = Field(
        default=None,
        description=(
            "DEPRECATED — use 'inference_provider' instead. Accepted for "
            "backwards compatibility; logs a warning when set."
        ),
    )

    model_config = {"frozen": True}


@dataclass(frozen=True)
class ReplacementBlock:
    """A replacement block returned by the judge."""

    type: str
    text: str | None = None
    name: str | None = None
    input: "JSONObject | None" = None


@dataclass(frozen=True)
class JudgeAction:
    """The judge's decision: pass the block through or replace it."""

    action: str
    blocks: tuple[ReplacementBlock, ...] | None = None
    judge_failed: bool = False


_JUDGE_SYSTEM_TEMPLATE = """\
You are a content policy judge. Your job is to evaluate LLM response blocks \
against the following instructions and decide whether to pass them through or \
replace them.

INSTRUCTIONS:
{instructions}

You must respond with a JSON object using one of these two formats:

To allow the block unchanged:
{{"action": "pass"}}

To replace the block with new content:
{{"action": "replace", "blocks": [{{"type": "text", "text": "replacement text"}}]}}

Blocks are of type "text" (with a "text" field). When you replace a tool call, \
a block can also be of type "tool_use" (with "name" and "input" fields), but only \
to rewrite the input of that same tool: keep its name. You can't replace text \
with a tool call or call a different tool.

You may also be asked to evaluate a "thinking" block: the model's own \
reasoning before it answers or calls a tool. A thinking block can't be \
rewritten: "replace" removes it from the response and blocks the tool calls \
of this turn. Only replace a thinking block when showing that reasoning to \
the user would itself break the instructions. Rules about style, wording or \
formatting, and rules about which tool calls may run, don't apply to \
thinking; pass it.

Respond ONLY with valid JSON. No additional text."""


def build_judge_prompt(
    instructions: str,
    current_block: BlockDescriptor,
    previous_blocks: tuple[BlockDescriptor, ...],
) -> list[dict[str, str]]:
    """Build the message list for a judge LLM call."""
    system = _JUDGE_SYSTEM_TEMPLATE.format(instructions=instructions)

    user_parts: list[str] = []
    if previous_blocks:
        user_parts.append("Previous blocks in this response:")
        for i, block in enumerate(previous_blocks, 1):
            user_parts.append(f"  [{i}] ({block.type}) {block.content}")
        user_parts.append("")

    user_parts.append(f"Current block to evaluate ({current_block.type}):")
    user_parts.append(current_block.content)

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(user_parts)},
    ]


def _parse_replacement_block(block: object) -> ReplacementBlock:
    if not isinstance(block, dict):
        raise ValueError("Each block must be a JSON object")
    block_type = block.get("type")
    if not block_type:
        raise ValueError("Each block must have a 'type' field")

    if block_type == "text":
        if "text" not in block:
            raise ValueError("text block: 'text' field is required")
        if not isinstance(block["text"], str):
            raise ValueError("text block: 'text' must be a string")
        return ReplacementBlock(type="text", text=block["text"])

    if block_type == "tool_use":
        if "name" not in block:
            raise ValueError("tool_use block: 'name' field is required")
        name = block["name"]
        if not isinstance(name, str) or not name:
            raise ValueError("tool_use block: 'name' must be a non-empty string")
        tool_input = block.get("input", {})
        if not isinstance(tool_input, dict):
            raise ValueError("tool_use block: 'input' must be a JSON object")
        return ReplacementBlock(type="tool_use", name=name, input=tool_input)

    raise ValueError("Block type must be 'text' or 'tool_use'")


def parse_judge_action(raw: str) -> JudgeAction:
    """Parse a raw judge response string into a JudgeAction.

    Raises ValueError on malformed responses, including replacement blocks
    that couldn't be sent on the wire as-is.
    """
    data = parse_judge_response(raw)

    if "action" not in data:
        raise ValueError("Judge response missing required 'action' field")

    action = data["action"]
    if action not in ("pass", "replace"):
        raise ValueError(f"Judge action must be 'pass' or 'replace', got '{action}'")

    if action == "pass":
        return JudgeAction(action="pass")

    raw_blocks = data.get("blocks")
    if not isinstance(raw_blocks, list) or not raw_blocks:
        raise ValueError("'replace' action requires non-empty 'blocks' array")

    return JudgeAction(action="replace", blocks=tuple(_parse_replacement_block(block) for block in raw_blocks))


def _check_replacement_tools(action: JudgeAction, judged_block: BlockDescriptor) -> None:
    """Raise ValueError if the judge wrote a tool call that isn't a rewrite of the judged one.

    The judged content is model output, so text injected into it could steer the
    judge into a tool call the model never made. Replacing a thinking block only
    drops it, and the judge's blocks are never sent, so those aren't checked.
    """
    if judged_block.type == "thinking":
        return
    for block in action.blocks or ():
        if block.type == "tool_use" and block.name != judged_block.tool_name:
            raise ValueError(f"Judge can't replace a {judged_block.type} block with a call to tool {block.name!r}")


async def call_simple_llm_judge(
    config: SimpleLLMJudgeConfig,
    current_block: BlockDescriptor,
    previous_blocks: tuple[BlockDescriptor, ...],
    *,
    provider: "InferenceProvider",
    credential_override: "Credential | None" = None,
) -> JudgeAction:
    """Call the judge via an `InferenceProvider` and return its decision.

    Retries up to `config.max_retries` times with `config.retry_delay`
    seconds between attempts. The last exception propagates on final
    failure.

    Permanent failures are not retried: a rejected credential
    (`InferenceInvalidCredentialError`, i.e. 401/403) will never succeed on
    retry, so it re-raises immediately rather than burning
    `max_retries * retry_delay` seconds and hammering the upstream.
    Transient errors (timeouts, connection errors) and parse failures still
    retry, since a fresh call may produce valid output next time.
    """
    prompt = build_judge_prompt(config.instructions, current_block, previous_blocks)

    max_attempts = 1 + config.max_retries
    last_exc: Exception | None = None

    for attempt in range(max_attempts):
        try:
            result = await provider.complete(
                prompt,
                model=config.model,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
                response_format={"type": "json_object"},
                credential_override=credential_override,
            )
            action = parse_judge_action(result.text)
            _check_replacement_tools(action, current_block)
            return action
        except InferenceInvalidCredentialError:
            # Permanent: the credential is rejected and won't be accepted on
            # retry. Fail fast instead of sleeping through every attempt.
            logger.warning("SimpleLLM judge credential rejected; failing fast (no retry)")
            raise
        except Exception as exc:  # noqa: BLE001
            # Retry transient/parse failures — a fresh call can succeed if
            # the model produces valid output next time.
            last_exc = exc
            is_last_attempt = attempt == max_attempts - 1
            if is_last_attempt:
                break
            logger.warning(
                "SimpleLLM judge attempt %d/%d failed: %r — retrying in %.1fs",
                attempt + 1,
                max_attempts,
                exc,
                config.retry_delay,
            )
            if config.retry_delay > 0:
                await asyncio.sleep(config.retry_delay)

    assert last_exc is not None  # loop always runs at least once
    raise last_exc


__all__ = [
    "SimpleLLMJudgeConfig",
    "BlockDescriptor",
    "ReplacementBlock",
    "JudgeAction",
    "build_judge_prompt",
    "parse_judge_action",
    "call_simple_llm_judge",
]
