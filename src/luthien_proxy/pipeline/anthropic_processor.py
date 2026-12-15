"""Anthropic-native request processing pipeline.

This module provides a dedicated processing pipeline for Anthropic API requests,
using the native Anthropic types throughout without converting to OpenAI format.
This preserves Anthropic-specific features like extended thinking, tool use patterns,
and prompt caching.

Span Hierarchy
--------------
The pipeline creates a structured span hierarchy for observability:

    anthropic_transaction_processing (root)
    +-- process_request
    +-- process_response
    |   +-- policy_execute
    |   +-- send_upstream (zero or more backend calls)
    +-- send_to_client (non-streaming)
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Literal, TypedDict, TypeGuard, cast

from anthropic import APIConnectionError as AnthropicConnectionError
from anthropic import APIStatusError as AnthropicStatusError
from anthropic.lib.streaming import MessageStreamEvent
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.responses import StreamingResponse as FastAPIStreamingResponse
from opentelemetry import trace
from opentelemetry.context import get_current
from opentelemetry.trace import Span

from luthien_proxy.credential_manager import CredentialManager
from luthien_proxy.credentials import Credential, CredentialError
from luthien_proxy.exceptions import BackendAPIError
from luthien_proxy.inference.registry import InferenceProviderRegistry
from luthien_proxy.llm.anthropic_client import AnthropicClient, AnthropicUpstreamTransportError
from luthien_proxy.llm.types.anthropic import (
    AnthropicContentBlock,
    AnthropicRequest,
    AnthropicResponse,
    build_usage,
)
from luthien_proxy.observability.emitter import EventEmitterProtocol
from luthien_proxy.pipeline.client_format import ClientFormat
from luthien_proxy.pipeline.policy_context_injection import inject_policy_awareness_anthropic
from luthien_proxy.pipeline.session import (
    extract_session_id_from_anthropic_body,
    extract_session_id_from_headers,
    extract_user_id_from_authorization_header,
    extract_user_id_from_headers,
)
from luthien_proxy.pipeline.stream_protocol_validator import (
    StreamingProtocolValidator,
    StreamViolation,
)
from luthien_proxy.pipeline.upstream_headers import expand_upstream_headers, merge_forwarded_headers
from luthien_proxy.policy_core.anthropic_execution_interface import (
    AnthropicExecutionInterface,
    AnthropicPolicyEmission,
    AnthropicPolicyIOProtocol,
)
from luthien_proxy.policy_core.base_policy import BasePolicy
from luthien_proxy.policy_core.policy_context import PolicyContext
from luthien_proxy.request_log.recorder import RequestLogRecorder, create_recorder
from luthien_proxy.settings import client_error_detail, get_settings
from luthien_proxy.telemetry import restore_context
from luthien_proxy.types import RawHttpRequest
from luthien_proxy.usage_telemetry.collector import UsageCollector
from luthien_proxy.utils import db
from luthien_proxy.utils import policy_cache as policy_cache_utils
from luthien_proxy.utils.constants import MAX_REQUEST_PAYLOAD_BYTES
from luthien_proxy.webhook.sender import WebhookSender


class _ErrorDetail(TypedDict):
    """Error detail structure for mid-stream error events."""

    type: str
    message: str


class _StreamErrorEvent(TypedDict):
    """Error event for mid-stream failures (when HTTP headers already sent)."""

    type: str
    error: _ErrorDetail


logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


# Upstream status codes eligible for passthrough fallback: failures plausibly
# caused by the *content* of the request body (which a policy modification can
# break). Deliberately excludes:
#   401/403 — credential/permission scoped; re-sending a different body with
#             the same credential won't change the outcome,
#   429     — rate limited; an immediate retry amplifies load and the original
#             request would be throttled identically,
#   5xx/529 — server-side; the Anthropic SDK already retries these itself.
_PASSTHROUGH_FALLBACK_STATUS_CODES: frozenset[int] = frozenset({400, 404, 413, 422})


class _AnthropicPolicyIO(AnthropicPolicyIOProtocol):
    """Request-scoped I/O helpers for execution-oriented Anthropic policies."""

    def __init__(
        self,
        *,
        initial_request: AnthropicRequest,
        anthropic_client: AnthropicClient,
        emitter: EventEmitterProtocol,
        call_id: str,
        session_id: str | None,
        user_id: str | None,
        request_log_recorder: RequestLogRecorder,
        is_streaming: bool,
        extra_headers: dict[str, str] | None = None,
        passthrough_fallback_enabled: bool = False,
    ) -> None:
        self._request = initial_request
        self._initial_request = initial_request
        self._anthropic_client = anthropic_client
        self._emitter = emitter
        self._call_id = call_id
        self._session_id = session_id
        self._user_id = user_id
        self._request_log_recorder = request_log_recorder
        self._is_streaming = is_streaming
        self._extra_headers = extra_headers
        self._request_recorded = False
        self._first_backend_response: AnthropicResponse | None = None
        # Pristine snapshot of the request as it entered the policy, used by
        # passthrough fallback. deepcopy (not dict()) because policies may
        # mutate nested message structures in place, which would corrupt a
        # shallow copy. Taken only when fallback is allowed for this request
        # (global flag on AND the active policy opted in) so the default path
        # stays copy-free (no-op stays no-op).
        self._fallback_original_request: AnthropicRequest | None = (
            copy.deepcopy(initial_request) if passthrough_fallback_enabled else None
        )
        # Set when the fallback fires, so the transaction record states which
        # request actually went upstream and why.
        self._passthrough_fallback_info: dict[str, object] | None = None
        # Raw backend events are only buffered when needed for non-streaming
        # response reconstruction (e.g., diff recording). Streaming responses
        # can reconstruct from the post-policy accumulated_events instead,
        # avoiding duplicate event buffering that doubles memory usage.
        self._buffer_raw_events = not is_streaming
        self._raw_backend_events: list[MessageStreamEvent] = []

    @property
    def request(self) -> AnthropicRequest:
        """Current request payload."""
        return self._request

    @property
    def first_backend_response(self) -> AnthropicResponse | None:
        """First backend response observed during this request execution."""
        return self._first_backend_response

    def set_request(self, request: AnthropicRequest) -> None:
        """Replace the current request payload used by backend helper methods."""
        self._request = request

    def ensure_request_recorded(self, final_request: AnthropicRequest | None = None) -> None:
        """Record transaction.request_recorded once for this request lifecycle."""
        if self._request_recorded:
            return

        effective_request = final_request or self._request
        payload: dict[str, object] = {
            "original_model": self._initial_request["model"],
            "final_model": effective_request["model"],
            "original_request": dict(self._initial_request),
            "final_request": dict(effective_request),
            "session_id": self._session_id,
            "user_id": self._user_id,
        }
        if self._passthrough_fallback_info is not None:
            # final_request above is the request the upstream actually accepted
            # (the original); this block records that the policy's version was
            # sent first, rejected, and discarded by the fallback.
            payload["passthrough_fallback"] = self._passthrough_fallback_info
        self._emitter.record(self._call_id, "transaction.request_recorded", payload)
        self._request_recorded = True

    def _fallback_armed(self, sent_request: AnthropicRequest) -> bool:
        """True if an upstream 4xx on ``sent_request`` could trigger a fallback.

        Armed means fallback is allowed for this request (flag on + policy
        opted in) and the policy actually changed the request. While armed,
        ``transaction.request_recorded`` is deferred until the first attempt's
        outcome is known, so it names the request that was really sent.
        """
        original = self._fallback_original_request
        return original is not None and sent_request != original

    def _record_backend_request(self, request: AnthropicRequest, *, defer_transaction_record: bool = False) -> None:
        """Record backend request events.

        ``pipeline.backend_request`` and the request log are written for every
        upstream attempt. ``transaction.request_recorded`` (one per transaction)
        is skipped when ``defer_transaction_record`` is set; the caller must
        then call ``ensure_request_recorded`` once the outcome is known.
        """
        if not defer_transaction_record:
            self.ensure_request_recorded(request)

        request_payload = dict(request)
        self._emitter.record(
            self._call_id,
            "pipeline.backend_request",
            {"payload": request_payload, "session_id": self._session_id, "user_id": self._user_id},
        )
        self._request_log_recorder.record_outbound_request(
            body=request_payload,
            model=request["model"],
            is_streaming=self._is_streaming,
            endpoint="/v1/messages",
        )

    def _passthrough_fallback_request(
        self, sent_request: AnthropicRequest, exc: AnthropicStatusError
    ) -> AnthropicRequest | None:
        """Return the original request to retry with, or None if fallback doesn't apply.

        Fallback applies only when ALL of:
        - the feature is enabled (PASSTHROUGH_FALLBACK_ENABLED) AND the active
          policy opted in (``passthrough_fallback_safe``); otherwise no snapshot
          exists. The opt-in is what stops a client from provoking a 4xx on a
          redacted/restricted request to get the unredacted original resent,
        - the upstream failure is request-shaped (400/404/413/422), and
        - the policy actually changed the request — if the request is
          byte-identical to what entered the policy, direct API access would
          have failed identically and a retry is pure waste.

        This deliberately lives at the backend-call site: response-side blocks
        (response rewrites, synthetic block messages) and policy-raised errors
        never surface as an upstream AnthropicStatusError from this call, so
        fallback cannot override them. Request-side edits CAN be discarded,
        which is why the policy opt-in is required.
        """
        original = self._fallback_original_request
        if original is None:  # feature disabled, or active policy not opted in
            return None
        if exc.status_code not in _PASSTHROUGH_FALLBACK_STATUS_CODES:
            return None
        if sent_request == original:
            return None
        return original

    def _record_passthrough_fallback(
        self, exc: AnthropicStatusError, rejected_request: AnthropicRequest, fallback_request: AnthropicRequest
    ) -> None:
        """Make the fallback observable and keep the audit trail truthful.

        Recorded BEFORE the retry is attempted so the policy failure is never
        silently masked, even if the retry itself then succeeds or fails:
        - WARNING log + ``pipeline.passthrough_fallback`` event,
        - ``pipeline.backend_request`` / request log for the resent original,
        - ``transaction.request_recorded`` with ``final_request`` = the original
          (what was actually sent) and a ``passthrough_fallback`` block.
        """
        logger.warning(
            "[%s] Policy-modified request rejected upstream (%s: %s); falling back to the original unmodified request",
            self._call_id,
            exc.status_code,
            exc.message,
        )
        self._emitter.record(
            self._call_id,
            "pipeline.passthrough_fallback",
            {
                "summary": "Policy-modified request failed upstream; retrying with original unmodified request",
                "status_code": exc.status_code,
                "error_message": str(exc.message),
                "session_id": self._session_id,
                "user_id": self._user_id,
            },
        )
        self._passthrough_fallback_info = {
            "status_code": exc.status_code,
            "error_message": str(exc.message),
            "rejected_request": dict(rejected_request),
        }
        self._record_backend_request(fallback_request)

    async def complete(self, request: AnthropicRequest | None = None) -> AnthropicResponse:
        """Execute a non-streaming backend request."""
        final_request = request or self._request
        armed = self._fallback_armed(final_request)
        self._record_backend_request(final_request, defer_transaction_record=armed)

        with tracer.start_as_current_span("send_upstream") as span:
            span.set_attribute("luthien.phase", "send_upstream")
            try:
                try:
                    response = await self._anthropic_client.complete(final_request, extra_headers=self._extra_headers)
                except AnthropicStatusError as exc:
                    fallback_request = self._passthrough_fallback_request(final_request, exc)
                    if fallback_request is None:
                        raise
                    self._record_passthrough_fallback(exc, final_request, fallback_request)
                    span.set_attribute("luthien.passthrough_fallback", True)
                    # If this retry also fails, the error propagates normally —
                    # the client sees exactly what direct API access would return.
                    response = await self._anthropic_client.complete(
                        fallback_request, extra_headers=self._extra_headers
                    )
            finally:
                # No-op unless the record was deferred and no fallback fired:
                # then the policy's request is what was sent.
                self.ensure_request_recorded(final_request)

        if self._first_backend_response is None:
            # Deep-copy to preserve pre-policy content (policies may mutate in-place)
            self._first_backend_response = copy.deepcopy(response)
        return response

    def stream(self, request: AnthropicRequest | None = None) -> AsyncIterator[MessageStreamEvent]:
        """Execute a streaming backend request."""
        final_request = request or self._request
        armed = self._fallback_armed(final_request)
        self._record_backend_request(final_request, defer_transaction_record=armed)

        extra_headers = self._extra_headers

        async def _iterate(req: AnthropicRequest) -> AsyncIterator[MessageStreamEvent]:
            async for event in self._anthropic_client.stream(req, extra_headers=extra_headers):
                # RawMessageStreamEvent members are a subset of MessageStreamEvent;
                # cast bridges Pyright's strict union checking.
                mse = cast(MessageStreamEvent, event)
                if self._buffer_raw_events:
                    self._raw_backend_events.append(mse)
                yield mse

        async def _stream() -> AsyncIterator[MessageStreamEvent]:
            with tracer.start_as_current_span("send_upstream") as span:
                span.set_attribute("luthien.phase", "send_upstream")
                events_yielded = 0
                fallback_fired = False
                try:
                    async for mse in _iterate(final_request):
                        if not events_yielded:
                            # First event: upstream accepted the policy's
                            # request, so record it as the one sent (no-op
                            # unless the record was deferred).
                            self.ensure_request_recorded(final_request)
                        events_yielded += 1
                        yield mse
                except AnthropicStatusError as exc:
                    # Fallback only if the failure happened at stream connect.
                    # After events have flowed, the policy (and possibly the
                    # client) already consumed part of the stream — re-sending
                    # would duplicate or interleave content. No mid-stream
                    # recovery, matching the PR #204 design discussion.
                    if events_yielded:
                        raise
                    fallback_request = self._passthrough_fallback_request(final_request, exc)
                    if fallback_request is None:
                        raise
                    fallback_fired = True
                    self._record_passthrough_fallback(exc, final_request, fallback_request)
                    span.set_attribute("luthien.passthrough_fallback", True)
                    # If this retry also fails, the error propagates normally —
                    # the client sees exactly what direct API access would return.
                    async for mse in _iterate(fallback_request):
                        yield mse
                finally:
                    # No-op unless the record was deferred and neither an event
                    # nor a fallback recorded it (e.g. connect failure that is
                    # not fallback-eligible).
                    if not fallback_fired:
                        self.ensure_request_recorded(final_request)

        return _stream()


def _reconstruct_response_from_stream_events(
    events: list[MessageStreamEvent],
) -> AnthropicResponse | None:
    """Reconstruct a complete AnthropicResponse from Anthropic SDK streaming events.

    Accumulates message_start, content_block_*, and message_delta events to rebuild
    the full response for storage in conversation history.

    Returns None if the stream lacked sufficient events to reconstruct (e.g., errored
    before message_start).
    """
    message_id: str | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    stop_reason: str | None = None
    stop_sequence: str | None = None

    # Index-keyed content block accumulation (handles multiple blocks / tool use)
    blocks_by_index: dict[int, dict] = {}
    json_bufs: dict[int, str] = {}  # partial JSON accumulator for tool_use inputs

    for event in events:
        t = event.type  # type: ignore[union-attr]

        if t == "message_start":
            msg = event.message  # type: ignore[union-attr]
            message_id = msg.id
            model = msg.model
            if msg.usage:
                input_tokens = msg.usage.input_tokens
                cache_creation_input_tokens = msg.usage.cache_creation_input_tokens
                cache_read_input_tokens = msg.usage.cache_read_input_tokens

        elif t == "content_block_start":
            idx: int = event.index  # type: ignore[union-attr]
            cb = event.content_block  # type: ignore[union-attr]
            if cb.type == "text":
                blocks_by_index[idx] = {"type": "text", "text": ""}
            elif cb.type == "tool_use":
                blocks_by_index[idx] = {"type": "tool_use", "id": cb.id, "name": cb.name, "input": {}}
                json_bufs[idx] = ""
            elif cb.type == "thinking":
                blocks_by_index[idx] = {"type": "thinking", "thinking": "", "signature": ""}
            elif cb.type == "redacted_thinking":
                # Opaque server-encrypted payload; kept verbatim because dropping it
                # loses the only record that a reasoning block was present at all.
                blocks_by_index[idx] = {"type": "redacted_thinking", "data": cb.data}

        elif t == "content_block_delta":
            idx = event.index  # type: ignore[union-attr]
            delta = event.delta  # type: ignore[union-attr]
            if idx in blocks_by_index:
                block = blocks_by_index[idx]
                if delta.type == "text_delta" and block["type"] == "text":  # type: ignore[union-attr]
                    block["text"] += delta.text  # type: ignore[union-attr]
                elif delta.type == "input_json_delta" and block["type"] == "tool_use":  # type: ignore[union-attr]
                    json_bufs[idx] = json_bufs.get(idx, "") + delta.partial_json  # type: ignore[union-attr]
                elif delta.type == "thinking_delta" and block["type"] == "thinking":  # type: ignore[union-attr]
                    block["thinking"] += delta.thinking  # type: ignore[union-attr]
                elif delta.type == "signature_delta" and block["type"] == "thinking":  # type: ignore[union-attr]
                    block["signature"] = delta.signature  # type: ignore[union-attr]

        elif t == "content_block_stop":
            idx = event.index  # type: ignore[union-attr]
            if idx in json_bufs and idx in blocks_by_index:
                try:
                    blocks_by_index[idx]["input"] = json.loads(json_bufs[idx])
                except (json.JSONDecodeError, ValueError) as e:
                    logger.warning(f"Failed to parse tool input JSON for block {idx}: {repr(e)}")
                del json_bufs[idx]

        elif t == "message_delta":
            delta = event.delta  # type: ignore[union-attr]
            stop_reason = getattr(delta, "stop_reason", None)
            stop_sequence = getattr(delta, "stop_sequence", None)
            usage = getattr(event, "usage", None)
            if usage:
                output_tokens = getattr(usage, "output_tokens", 0)
                _cache_create = getattr(usage, "cache_creation_input_tokens", None)
                _cache_read = getattr(usage, "cache_read_input_tokens", None)
                if _cache_create is not None:
                    cache_creation_input_tokens = _cache_create
                if _cache_read is not None:
                    cache_read_input_tokens = _cache_read

    if message_id is None or model is None:
        return None

    content = cast(
        "list[AnthropicContentBlock]",
        [blocks_by_index[i] for i in sorted(blocks_by_index.keys())],
    )
    return AnthropicResponse(
        id=message_id,
        type="message",
        role="assistant",
        content=content,
        model=model,
        stop_reason=cast(
            "Literal['end_turn', 'max_tokens', 'stop_sequence', 'tool_use', 'pause_turn', 'refusal'] | None",
            stop_reason,
        ),
        stop_sequence=stop_sequence,
        usage=build_usage(input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens),
    )


def _is_anthropic_response_emission(emitted: AnthropicPolicyEmission) -> TypeGuard[AnthropicResponse]:
    """Detect whether an emission is a non-streaming Anthropic response payload."""
    return (
        isinstance(emitted, dict)
        and emitted.get("type") == "message"
        and isinstance(emitted.get("id"), str)
        and emitted["id"].startswith("msg_")
        and "role" in emitted
        and "content" in emitted
    )


async def process_anthropic_request(
    request: Request,
    policy: AnthropicExecutionInterface,
    anthropic_client: AnthropicClient,
    emitter: EventEmitterProtocol,
    db_pool: db.DatabasePool | None = None,
    enable_request_logging: bool = False,
    usage_collector: UsageCollector | None = None,
    user_credential: Credential | None = None,
    credential_manager: CredentialManager | None = None,
    webhook_sender: WebhookSender | None = None,
    inference_provider_registry: InferenceProviderRegistry | None = None,
) -> FastAPIStreamingResponse | JSONResponse:
    """Process an Anthropic API request through the native pipeline.

    Supports execution-oriented Anthropic policies.

    Args:
        request: FastAPI request object
        policy: Anthropic execution policy
        anthropic_client: Client for calling Anthropic API
        emitter: Event emitter for observability
        db_pool: Database connection pool for request logging
        enable_request_logging: Whether to record HTTP-level request/response logs
        usage_collector: Optional usage telemetry collector for counting requests
        user_credential: The credential extracted from the incoming request
        credential_manager: Shared credential manager for auth provider resolution
        webhook_sender: Optional webhook sender for conversation completion events
        inference_provider_registry: Registry of named inference providers
            used by judge policies that declare an inference_provider reference

    Returns:
        StreamingResponse or JSONResponse depending on stream parameter

    Raises:
        HTTPException: On request size exceeded or validation errors
        TypeError: If policy does not implement AnthropicExecutionInterface
    """
    if not isinstance(policy, AnthropicExecutionInterface):
        raise TypeError(f"Policy must implement AnthropicExecutionInterface, got {type(policy).__name__}.")

    call_id = str(uuid.uuid4())
    request_start_time = time.monotonic()
    request_log_recorder = create_recorder(db_pool, call_id, enable_request_logging)

    if usage_collector:
        usage_collector.record_accepted()

    with tracer.start_as_current_span("anthropic_transaction_processing") as root_span:
        root_span.set_attribute("luthien.transaction_id", call_id)
        root_span.set_attribute("luthien.client_format", "anthropic_native")
        root_span.set_attribute("luthien.endpoint", "/v1/messages")

        # Phase 1: Process incoming request
        anthropic_request, raw_http_request, session_id, user_id = await _process_request(
            request=request,
            call_id=call_id,
            emitter=emitter,
        )

        if get_settings().inject_policy_context and isinstance(policy, BasePolicy):
            anthropic_request = inject_policy_awareness_anthropic(anthropic_request, policy.active_policy_names())

        is_streaming = anthropic_request.get("stream", False)
        model = anthropic_request["model"]
        root_span.set_attribute("luthien.model", model)
        root_span.set_attribute("luthien.stream", is_streaming)
        if session_id:
            root_span.set_attribute("luthien.session_id", session_id)
        if user_id:
            root_span.set_attribute("luthien.user_id", user_id)
        if usage_collector:
            usage_collector.record_session(session_id)

        request_log_recorder.record_inbound_request(
            method=raw_http_request.method,
            url=raw_http_request.path,
            headers=raw_http_request.headers,
            body=dict(raw_http_request.body),
            session_id=session_id,
            user_id=user_id,
            model=model,
            is_streaming=is_streaming,
            endpoint="/v1/messages",
        )

        # Forward anthropic-beta header from client so beta features (e.g. prompt
        # caching with scope) aren't rejected by the upstream API.
        forwarded_headers: dict[str, str] | None = None
        if beta := raw_http_request.headers.get("anthropic-beta"):
            forwarded_headers = {"anthropic-beta": beta}

        # Expand configurable upstream headers (e.g. Helicone session/auth headers).
        # Templates in UPSTREAM_HEADERS env var are expanded with per-request context.
        forwarded_headers = merge_forwarded_headers(
            base=forwarded_headers,
            upstream=expand_upstream_headers(
                session_id=session_id,
                request_path=raw_http_request.path,
            ),
        )

        # Create policy cache factory if database is available. The cap is
        # configured once here so every policy's cache honors the same limit;
        # 0-or-negative in settings means "unbounded" (pass None to the cache).
        # Shared with the admin policy-test endpoint via utils.policy_cache so
        # both call sites stay in lockstep on the cap-resolution rule.
        policy_cache_factory = policy_cache_utils.build_factory(db_pool)

        # Create policy context
        policy_ctx = PolicyContext(
            transaction_id=call_id,
            request=None,  # No OpenAI-format request for native Anthropic path
            emitter=emitter,
            raw_http_request=raw_http_request,
            session_id=session_id,
            user_id=user_id,
            user_credential=user_credential,
            credential_manager=credential_manager,
            inference_provider_registry=inference_provider_registry,
            policy_cache_factory=policy_cache_factory,
        )

        # Set policy name on root span for easy identification
        root_span.set_attribute("luthien.policy.name", policy.__class__.__name__)

        response = await _execute_anthropic_policy(
            execution_policy=policy,
            initial_request=anthropic_request,
            policy_ctx=policy_ctx,
            anthropic_client=anthropic_client,
            emitter=emitter,
            call_id=call_id,
            is_streaming=is_streaming,
            root_span=root_span,
            request_log_recorder=request_log_recorder,
            extra_headers=forwarded_headers,
            usage_collector=usage_collector,
            webhook_sender=webhook_sender,
            request_start_time=request_start_time,
        )

        # Propagate policy summaries if set
        if policy_ctx.request_summary:
            root_span.set_attribute("luthien.policy.request_summary", policy_ctx.request_summary)
        if policy_ctx.response_summary:
            root_span.set_attribute("luthien.policy.response_summary", policy_ctx.response_summary)

        return response


def _reject_values_json_cannot_carry(body: object) -> None:
    json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")


async def _process_request(
    request: Request,
    call_id: str,
    emitter: EventEmitterProtocol,
) -> tuple[AnthropicRequest, RawHttpRequest, str | None, str | None]:
    """Process and validate incoming Anthropic request.

    Args:
        request: FastAPI request object
        call_id: Transaction ID
        emitter: Event emitter

    Returns:
        Tuple of (AnthropicRequest, RawHttpRequest with original data, session_id, user_id)

    Raises:
        HTTPException: On request size exceeded or invalid format
    """
    with tracer.start_as_current_span("process_request") as span:
        span.set_attribute("luthien.phase", "process_request")

        # Check request size
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > MAX_REQUEST_PAYLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Request payload too large")

        try:
            body = await request.json()
            _reject_values_json_cannot_carry(body)
        except ValueError as e:
            # Client sent invalid JSON — not a proxy defect (LUTHIEN-7/9); the
            # 400 below is the actionable response to the client.
            logger.warning(f"[{call_id}] Malformed JSON in Anthropic request: {type(e).__name__}: {e}")
            raise HTTPException(status_code=400, detail="Invalid JSON in request body")
        headers = {k.lower(): v for k, v in request.headers.items()}

        # Capture raw HTTP request before any processing
        raw_http_request = RawHttpRequest(
            body=body,
            headers=headers,
            method=request.method,
            path=request.url.path,
        )

        # Extract session ID: try metadata.user_id first (API key mode),
        # fall back to x-session-id header (OAuth passthrough mode)
        session_id = extract_session_id_from_anthropic_body(body) or extract_session_id_from_headers(headers)

        # Extract user identity (attribution-only, NOT authenticated):
        # 1. X-Luthien-User-Id header (only when TRUST_USER_ID_HEADER=true)
        # 2. fall back to JWT Bearer token sub claim — signature is not verified;
        #    treat as user-asserted attribution, never as access control.
        #
        # PRECEDENCE (load-bearing): the trusted header wins over the JWT sub
        # when both are present. Operators who set TRUST_USER_ID_HEADER=true
        # have made an explicit decision to trust their proxy's attribution;
        # the JWT sub is implicit and unauthenticated, so it's the weaker
        # source. Don't reorder this `... or ...` chain without changing the
        # threat model.
        #
        # NOTE: JWT extraction only fires for OAuth-passthrough clients; clients
        # using `x-api-key` (the standard Anthropic SDK auth) carry no Bearer
        # token, so user_id is None unless TRUST_USER_ID_HEADER and the header
        # are both set.
        user_id = extract_user_id_from_headers(
            headers, trust_header=get_settings().trust_user_id_header
        ) or extract_user_id_from_authorization_header(headers.get("authorization"))

        # LOAD-BEARING ORDERING: this record() must come AFTER user_id
        # extraction. Otherwise the first event row of every call has
        # user_id = NULL and `WHERE user_id = X` queries silently miss the
        # raw client_request payload — which is the most security-relevant
        # event in the trail. Do not reorder without re-evaluating the
        # column-population semantics.
        emitter.record(
            call_id, "pipeline.client_request", {"payload": body, "session_id": session_id, "user_id": user_id}
        )

        # Validate required fields
        if "model" not in body:
            raise HTTPException(status_code=400, detail="Missing required field: model")
        if not isinstance(body["model"], str) or not body["model"]:
            raise HTTPException(status_code=400, detail="Invalid field: model must be a non-empty string")
        if "messages" not in body:
            raise HTTPException(status_code=400, detail="Missing required field: messages")
        if "max_tokens" not in body:
            raise HTTPException(status_code=400, detail="Missing required field: max_tokens")

        # Create typed request
        anthropic_request: AnthropicRequest = body

        if session_id:
            span.set_attribute("luthien.session_id", session_id)
            logger.debug(f"[{call_id}] Extracted session_id: {session_id}")

        if user_id:
            span.set_attribute("luthien.user_id", user_id)
            logger.debug(f"[{call_id}] Extracted user_id: {user_id}")

        logger.info(
            f"[{call_id}] /v1/messages (native): model={anthropic_request['model']}, "
            f"stream={anthropic_request.get('stream', False)}"
        )

        return anthropic_request, raw_http_request, session_id, user_id


async def _run_policy_hooks(
    policy: AnthropicExecutionInterface,
    io: AnthropicPolicyIOProtocol,
    ctx: PolicyContext,
) -> AsyncGenerator[AnthropicPolicyEmission, None]:
    """Call policy hooks around backend I/O.

    The executor owns the stream-vs-complete branching and calls hooks at each
    lifecycle point. This replaces the per-policy execution loops that were
    previously duplicated across multiple policy classes.
    """
    request = await policy.on_anthropic_request(io.request, ctx)
    io.set_request(request)

    if request.get("stream", False):
        async for event in io.stream(request):
            for emitted in await policy.on_anthropic_stream_event(event, ctx):
                yield emitted
        for emitted in await policy.on_anthropic_stream_complete(ctx):
            yield emitted
        return

    response = await io.complete(request)
    yield await policy.on_anthropic_response(response, ctx)


def _passthrough_fallback_allowed(policy: AnthropicExecutionInterface) -> bool:
    """Gate for passthrough fallback: global flag on AND the policy opted in.

    The fallback resends the pre-policy request, discarding the policy's
    request edits. Policies must opt in (``BasePolicy.passthrough_fallback_safe``)
    so the fallback can never undo a redaction, model restriction, or other
    request-side safety edit. Policies not derived from BasePolicy cannot
    declare safety and are treated as fail-closed.
    """
    if not get_settings().passthrough_fallback_enabled:
        return False
    return isinstance(policy, BasePolicy) and policy.allows_passthrough_fallback()


async def _execute_anthropic_policy(
    execution_policy: AnthropicExecutionInterface,
    initial_request: AnthropicRequest,
    policy_ctx: PolicyContext,
    anthropic_client: AnthropicClient,
    emitter: EventEmitterProtocol,
    call_id: str,
    is_streaming: bool,
    root_span: Span,
    request_log_recorder: RequestLogRecorder,
    request_start_time: float,
    extra_headers: dict[str, str] | None = None,
    usage_collector: UsageCollector | None = None,
    webhook_sender: WebhookSender | None = None,
) -> FastAPIStreamingResponse | JSONResponse:
    """Execute an Anthropic policy using the hook-based runtime."""
    io = _AnthropicPolicyIO(
        initial_request=initial_request,
        anthropic_client=anthropic_client,
        emitter=emitter,
        call_id=call_id,
        session_id=policy_ctx.session_id,
        user_id=policy_ctx.user_id,
        request_log_recorder=request_log_recorder,
        is_streaming=is_streaming,
        extra_headers=extra_headers,
        passthrough_fallback_enabled=_passthrough_fallback_allowed(execution_policy),
    )
    emissions = _run_policy_hooks(execution_policy, io, policy_ctx)

    if is_streaming:
        return await _handle_execution_streaming(
            emissions=emissions,
            io=io,
            call_id=call_id,
            root_span=root_span,
            policy_ctx=policy_ctx,
            request_log_recorder=request_log_recorder,
            emitter=emitter,
            usage_collector=usage_collector,
            webhook_sender=webhook_sender,
            request_start_time=request_start_time,
        )

    return await _handle_execution_non_streaming(
        emissions=emissions,
        io=io,
        emitter=emitter,
        policy_ctx=policy_ctx,
        call_id=call_id,
        request_log_recorder=request_log_recorder,
        usage_collector=usage_collector,
        webhook_sender=webhook_sender,
        request_start_time=request_start_time,
    )


def _fire_webhook_for_completion(
    *,
    webhook_sender: WebhookSender | None,
    policy_ctx: PolicyContext,
    call_id: str,
    request_model_field: str | None,
    response: AnthropicResponse | None,
    duration_ms: int,
    is_streaming: bool,
    success: bool,
    http_status: int,
) -> None:
    """Fire the conversation-completion webhook with defensive fallbacks.

    Centralises the payload construction and the try/except so the call sites
    in streaming/non-streaming finally blocks don't duplicate logic and any
    fire-time error doesn't propagate into the surrounding cleanup.

    Defensive ``or`` fallbacks (instead of ``dict.get(k, default)``) so an
    explicit ``None`` value in the source dict still gets defaulted (real
    Anthropic responses always have these, but harmless to harden).
    """
    if webhook_sender is None or not webhook_sender.enabled:
        return
    try:
        usage = (response.get("usage") if response else None) or {}
        model = (response.get("model") if response else None) or request_model_field or "unknown"
        # `dict.get(k) or 0` (vs `dict.get(k, 0)`) defends against an explicit
        # None value in the dict — operator policies can mutate the response
        # and dict.get with a default returns None when the key exists at None.
        # `0 or 0 == 0` so this is correct for valid zero token counts too.
        webhook_sender.fire_and_forget(
            session_id=policy_ctx.session_id,
            transaction_id=call_id,
            model=model,
            input_tokens=usage.get("input_tokens") or 0,
            output_tokens=usage.get("output_tokens") or 0,
            cache_creation_input_tokens=usage.get("cache_creation_input_tokens") or 0,
            cache_read_input_tokens=usage.get("cache_read_input_tokens") or 0,
            duration_ms=duration_ms,
            is_streaming=is_streaming,
            success=success,
            http_status=http_status,
        )
    except Exception:
        logger.exception("[%s] Webhook fire failed (suppressed to protect cleanup path)", call_id)
        # Surface the failure on a counter so operators see it in /api/admin/webhook/stats —
        # otherwise build-side bugs are silent (no `dropped_count` increment, no receiver
        # signal because the webhook never went out).
        webhook_sender.record_payload_build_failure()


async def _handle_execution_streaming(
    emissions: AsyncIterator[AnthropicPolicyEmission],
    io: _AnthropicPolicyIO,
    call_id: str,
    root_span: Span,
    policy_ctx: PolicyContext,
    request_log_recorder: RequestLogRecorder,
    emitter: EventEmitterProtocol,
    request_start_time: float,
    usage_collector: UsageCollector | None = None,
    webhook_sender: WebhookSender | None = None,
) -> FastAPIStreamingResponse:
    """Handle streaming response flow for execution-oriented policies."""
    parent_context = get_current()

    async def streaming_with_spans() -> AsyncIterator[str]:
        """Wrapper that creates proper span hierarchy for streaming."""
        with restore_context(parent_context):
            chunk_count = 0
            emitted_any = False
            stream_completed = False
            cancelled = False
            protocol_aborted = False
            final_status = 200
            accumulated_events: list[MessageStreamEvent] = []
            protocol_validator = StreamingProtocolValidator()
            with tracer.start_as_current_span("process_response") as response_span:
                response_span.set_attribute("luthien.phase", "process_response")
                response_span.set_attribute("luthien.streaming", True)

                caught_exception = False
                try:
                    with tracer.start_as_current_span("policy_execute"):
                        async for emitted in emissions:
                            if _is_anthropic_response_emission(emitted):
                                raise TypeError(
                                    "Streaming Anthropic execution policies must emit streaming events, "
                                    "not full response objects."
                                )
                            io.ensure_request_recorded()
                            cast_emitted = cast(MessageStreamEvent, emitted)
                            # Incremental protocol enforcement: check the event
                            # BEFORE forwarding it. A corrupted outbound stream
                            # (e.g. content blocks after message_delta, the
                            # PR #356 bug class) must never reach the client —
                            # the client would reconstruct a malformed assistant
                            # message, resend it on every subsequent turn, and
                            # brick the session with persistent 400s. Instead we
                            # withhold the corrupting event, emit a structured
                            # error event the client can parse, and end the
                            # stream. The turn fails cleanly; the session
                            # stays usable.
                            violations = protocol_validator.observe(cast_emitted)
                            if violations:
                                protocol_aborted = True
                                final_status = 500
                                violation_details = [
                                    {"rule": v.rule, "message": v.message, "event_index": v.event_index}
                                    for v in violations
                                ]
                                logger.error(
                                    "[%s] Streaming protocol violation detected mid-stream; "
                                    "withholding corrupted event and emitting client error event: %s",
                                    call_id,
                                    violation_details,
                                )
                                policy_ctx.record_event(
                                    "streaming.protocol_violation",
                                    {
                                        "summary": (
                                            "Outbound stream violates Anthropic event ordering; "
                                            "stream aborted with structured client error event"
                                        ),
                                        "violations": violation_details,
                                        "aborted": True,
                                    },
                                )
                                response_span.set_attribute("streaming.protocol_valid", False)
                                yield _format_sse_event(_build_protocol_violation_error_event(violations, call_id))
                                break
                            emitted_any = True
                            accumulated_events.append(cast_emitted)
                            chunk_count += 1
                            yield _format_sse_event(cast_emitted)
                    stream_completed = not protocol_aborted
                    if protocol_aborted:
                        # Close the policy emission generator promptly so the
                        # policy/backend stops producing; otherwise it stays
                        # suspended until garbage collection. getattr guard:
                        # emissions is typed AsyncIterator, which does not
                        # guarantee aclose (a manually-implemented __aiter__
                        # object would lack it); async generators always have it.
                        aclose = getattr(emissions, "aclose", None)
                        if aclose is not None:
                            try:
                                await aclose()
                            except Exception:
                                logger.exception(
                                    "[%s] Failed to close policy emission stream after protocol abort",
                                    call_id,
                                )
                except asyncio.CancelledError:
                    # CancelledError is BaseException; without this branch
                    # cancelled-before-emit would mis-classify as empty-stream
                    # and report success=False, http_status=500. 499 = Client
                    # Closed Request (matches the non-streaming behavior).
                    #
                    # GeneratorExit (also BaseException) is intentionally NOT
                    # caught here. FastAPI raises it on client disconnect via
                    # generator.aclose(); catching it here would either re-yield
                    # to a closed writer or violate the GeneratorExit contract.
                    # The bare-disconnect path falls through to the gate with
                    # cancelled=False (and emitted_any=True after first event)
                    # which correctly suppresses the webhook (no false success).
                    #
                    # The `cancelled` flag set here is read in the finally
                    # block's `is_empty_stream` calculation below — without
                    # it we'd yield an empty-stream error event into a stream
                    # whose client is gone.
                    cancelled = True
                    final_status = 499
                    raise
                except Exception as e:
                    caught_exception = True
                    # Headers may already be sent, so emit an in-stream error event.
                    policy_ctx.record_event(
                        "policy.execution.streaming_error",
                        {"summary": "Execution policy raised during streaming", "error": repr(e)},
                    )
                    if isinstance(e, AnthropicStatusError):
                        final_status = e.status_code or 500
                    elif isinstance(e, AnthropicConnectionError | AnthropicUpstreamTransportError):
                        # AnthropicUpstreamTransportError is AnthropicClient's own
                        # wrapper around a network-level transport failure talking
                        # to Anthropic (see llm/anthropic_client.py) — same
                        # upstream-network bucket as AnthropicConnectionError, not
                        # a proxy defect. Without this branch it fell through to
                        # the generic 500 below, misclassifying an upstream outage
                        # as a proxy bug in the completion webhook / request log.
                        final_status = 503
                    else:
                        final_status = 500
                    error_event = _build_error_event(e, call_id)
                    yield _format_sse_event(error_event)
                finally:
                    # Cancellation is distinct from "policy emitted nothing": the
                    # except CancelledError above already set final_status=499 and
                    # we should not yield an error event to a client that's gone.
                    #
                    # Edge case: GeneratorExit raised by FastAPI before the policy
                    # emits any event flows through here too — emitted_any=False,
                    # caught_exception=False, cancelled=False (GeneratorExit is
                    # BaseException but isn't intercepted) → routes through the
                    # empty-stream branch with success=False, http_status=500.
                    # Conflates "client disconnected pre-emission" with "policy
                    # emitted nothing." Both are server-side empty deliveries
                    # from the receiver's POV, so 500 is defensible — flagged
                    # for clarity, not a code change.
                    # protocol_aborted is excluded: the abort path already
                    # yielded its own structured error event; yielding the
                    # empty-stream error too would send the client two error
                    # events for one failure.
                    is_empty_stream = (
                        not emitted_any and not caught_exception and not cancelled and not protocol_aborted
                    )
                    if is_empty_stream:
                        io.ensure_request_recorded()
                        logger.warning(
                            "[%s] Execution policy emitted zero streaming events; yielding error event",
                            call_id,
                        )
                        policy_ctx.record_event(
                            "policy.execution.empty_stream",
                            {"summary": "Execution policy emitted zero streaming events"},
                        )
                        final_status = 500
                        # Yield happens at the END of finally below — if it fails
                        # (closed writer, client disconnected during empty-stream
                        # case), all the cleanup above still runs, including the
                        # webhook fire and recorder flush.
                    response_span.set_attribute("streaming.chunk_count", chunk_count)

                    # Reconstruct first (in-process pure-Python iteration over
                    # already-accumulated events; rare but possible to raise on
                    # SDK shape drift). Wrap so failure → reconstructed=None
                    # and the webhook still fires below.
                    try:
                        reconstructed = _reconstruct_response_from_stream_events(accumulated_events)
                    except Exception:
                        logger.exception("[%s] Stream reconstruction failed", call_id)
                        reconstructed = None

                    # Fire webhook BEFORE protocol validation, recorder, emitter,
                    # and usage_collector calls — any of those raising can't
                    # then skip the webhook. Non-streaming finally has the same
                    # property by being wrapped in its own helper.
                    #
                    # Audit-trail consequence: the webhook is strictly more
                    # reliable than the request_log row for failed/streaming
                    # requests. A request whose recorder.flush() raised will
                    # still have produced a webhook event; consumers building
                    # audit trails should rely on the webhook as the durable
                    # signal, not the request log table.
                    #
                    # Gate: skip on bare client-disconnect AFTER some events
                    # were emitted (no completion flag, no exception, no
                    # empty-stream branch), to avoid reporting a false success
                    # for a partial delivery. Cancelled-before-emit hits
                    # `not emitted_any` and fires with success=False, http_status=499.
                    # protocol_aborted is included: the client received a
                    # well-formed error event (clean delivery of a failed
                    # turn), so the webhook fires with success=False,
                    # http_status=500 — same accounting as the mid-stream
                    # exception path.
                    if stream_completed or caught_exception or protocol_aborted or not emitted_any:
                        # Belt for the load-bearing-comment below: if both
                        # `stream_completed` and `not emitted_any` are true,
                        # `final_status` MUST already be 500 from the
                        # empty-stream branch — otherwise the success-calc
                        # would silently report success=True for a 0-event
                        # stream. Use an explicit if+log instead of assert
                        # so the safety survives `python -O` (which strips
                        # asserts). Coerce to 500 on the failure path so the
                        # webhook still fires with coherent payload.
                        if stream_completed and not emitted_any and final_status == 200:
                            logger.error(
                                "[%s] invariant violated: empty-stream-after-completion did not set "
                                "final_status=500. Forcing 500 to keep webhook payload coherent.",
                                call_id,
                            )
                            final_status = 500
                        _duration_ms = int((time.monotonic() - request_start_time) * 1000)
                        _fire_webhook_for_completion(
                            webhook_sender=webhook_sender,
                            policy_ctx=policy_ctx,
                            call_id=call_id,
                            request_model_field=io.request.get("model"),
                            response=reconstructed,
                            duration_ms=_duration_ms,
                            is_streaming=True,
                            # Both checks load-bearing: stream_completed=True with
                            # emitted_any=False hits the empty-stream branch above
                            # which sets final_status=500.
                            success=stream_completed and final_status == 200,
                            http_status=final_status,
                        )

                    # End-of-stream protocol checks (log-and-warn). Per-event
                    # ordering rules are ENFORCED inline above (corrupted event
                    # withheld, structured error event emitted, stream aborted).
                    # The rules checked here — message_stop last, all blocks
                    # closed — are only decidable once the stream has ended,
                    # when every event has already been forwarded, so they
                    # cannot gate forwarding and stay advisory.
                    #
                    # Only checked for complete streams — partial/error streams
                    # will always fail completeness checks (missing
                    # message_stop, etc.) and produce noisy false positives.
                    #
                    # Advisory means: a stream flagged here was still delivered,
                    # so the webhook keeps `success=True, http_status=200`. The
                    # bytes did get sent; the protocol issue is for
                    # operator/policy debugging, not delivery accounting.
                    # Consumers wanting strict protocol-conformant accounting
                    # should also subscribe to the
                    # `streaming.protocol_violation` event from the emitter.
                    if accumulated_events and final_status == 200:
                        # Wrap so SDK shape drift / a validator regression
                        # can't propagate into the cleanup path and skip
                        # recorder.flush + downstream emitter calls.
                        try:
                            end_of_stream_violations = protocol_validator.finalize()
                            if end_of_stream_violations:
                                violation_details = [
                                    {"rule": v.rule, "message": v.message, "event_index": v.event_index}
                                    for v in end_of_stream_violations
                                ]
                                logger.warning(
                                    "[%s] Streaming protocol violation detected: %s",
                                    call_id,
                                    violation_details,
                                )
                                policy_ctx.record_event(
                                    "streaming.protocol_violation",
                                    {
                                        "summary": "Outbound stream violates Anthropic event ordering",
                                        "violations": violation_details,
                                    },
                                )
                                response_span.set_attribute("streaming.protocol_valid", False)
                            else:
                                response_span.set_attribute("streaming.protocol_valid", True)
                        except Exception:
                            logger.exception("[%s] Stream protocol validation raised", call_id)

                    if policy_ctx.response_summary:
                        root_span.set_attribute("luthien.policy.response_summary", policy_ctx.response_summary)

                    # protocol_aborted excluded: on abort, `reconstructed` is
                    # only the clean prefix of a response that was never
                    # delivered. Recording it as streaming_response_recorded
                    # would let downstream consumers (history, activity
                    # monitor) mistake a partial, undelivered response for a
                    # delivered one; the `streaming.protocol_violation` event
                    # with aborted=true is the authoritative record instead.
                    if reconstructed is not None and not protocol_aborted:
                        # Use raw backend events for original response if buffered,
                        # Trade-off: for streaming requests, raw events are NOT buffered
                        # separately (_AnthropicPolicyIO sets _buffer_raw_events=not is_streaming).
                        # This means the diff viewer will show identical original and final
                        # responses for streaming requests. Non-streaming requests buffer
                        # raw events separately and capture true pre-policy vs post-policy
                        # diffs (handled by _handle_execution_non_streaming, not here).
                        #
                        # Since this branch is streaming-only, raw_events IS accumulated_events
                        # and we reuse `reconstructed` directly. The previous conditional
                        # for the buffered-raw-events case was dead code in this codepath.
                        raw_reconstructed = reconstructed
                        emitter.record(
                            call_id,
                            "transaction.streaming_response_recorded",
                            {
                                "original_response": dict(raw_reconstructed)
                                if raw_reconstructed is not None
                                else dict(reconstructed),
                                "final_response": dict(reconstructed),
                                "session_id": policy_ctx.session_id,
                                "user_id": policy_ctx.user_id,
                            },
                        )
                    # Wrap-and-swallow for symmetry with the non-streaming
                    # path (R29.1). The webhook fires before this block, so
                    # webhook payload coherence isn't at stake here — but a
                    # recorder failure shouldn't crash the response generator
                    # mid-cleanup either.
                    try:
                        request_log_recorder.record_inbound_response(status=final_status)
                        request_log_recorder.record_outbound_response(status=final_status)
                        request_log_recorder.flush()
                    except Exception:
                        logger.exception("[%s] streaming recorder flush failed (non-fatal)", call_id)
                    if usage_collector and final_status == 200:
                        usage_collector.record_completed(is_streaming=True)
                        if reconstructed is not None and "usage" in reconstructed:
                            usage = reconstructed["usage"]
                            usage_collector.record_tokens(
                                input_tokens=usage.get("input_tokens", 0),
                                output_tokens=usage.get("output_tokens", 0),
                            )

                    # Empty-stream error event yields LAST so any failure here
                    # (BrokenResourceError on a closed writer, GeneratorExit on
                    # client disconnect mid-cleanup) doesn't skip the cleanup
                    # above. See review #3 R3.3.
                    if is_empty_stream:
                        empty_stream_error = _StreamErrorEvent(
                            type="error",
                            error=_ErrorDetail(
                                type="api_error",
                                message="Request blocked: policy evaluation unavailable. Contact your administrator.",
                            ),
                        )
                        yield _format_sse_event(empty_stream_error)

    return FastAPIStreamingResponse(
        streaming_with_spans(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Call-ID": call_id,
        },
    )


async def _handle_execution_non_streaming(
    emissions: AsyncIterator[AnthropicPolicyEmission],
    io: _AnthropicPolicyIO,
    emitter: EventEmitterProtocol,
    policy_ctx: PolicyContext,
    call_id: str,
    request_log_recorder: RequestLogRecorder,
    request_start_time: float,
    usage_collector: UsageCollector | None = None,
    webhook_sender: WebhookSender | None = None,
) -> JSONResponse:
    """Handle non-streaming response flow for execution-oriented policies."""
    final_response: AnthropicResponse | None = None
    response_count = 0
    final_status = 200

    try:
        with tracer.start_as_current_span("process_response") as span:
            span.set_attribute("luthien.phase", "process_response")
            try:
                with tracer.start_as_current_span("policy_execute"):
                    async for emitted in emissions:
                        if not _is_anthropic_response_emission(emitted):
                            raise TypeError(
                                "Non-streaming Anthropic execution policies must emit a response object, "
                                "not streaming events."
                            )
                        final_response = emitted
                        response_count += 1
            except Exception as e:
                _handle_anthropic_error(e, call_id)
                # _handle_anthropic_error only raises for Anthropic SDK errors; for
                # anything else (policy logic errors, etc.) convert to a safe 500
                # so internal details are not exposed to the client.
                logger.error("[%s] Unexpected error in non-streaming policy execution: %s", call_id, e)
                raise BackendAPIError(
                    status_code=500,
                    message=client_error_detail(str(e), "An internal error occurred while processing the request."),
                    error_type="api_error",
                    client_format=ClientFormat.ANTHROPIC,
                ) from e

        io.ensure_request_recorded()

        if final_response is None:
            raise RuntimeError(
                "Anthropic execution policy did not emit a non-streaming response. "
                "Emit exactly one response object in non-streaming mode."
            )

        if response_count > 1:
            logger.warning(
                "[%s] Execution policy emitted %d non-streaming responses; using last", call_id, response_count
            )
            policy_ctx.record_event(
                "policy.execution.multiple_non_streaming_responses",
                {"count": response_count, "summary": "Using last emitted response"},
            )

        original_response_payload: dict | None = None
        if io.first_backend_response is not None:
            original_response_payload = dict(io.first_backend_response)

        emitter.record(
            call_id,
            "transaction.non_streaming_response_recorded",
            {
                "original_response": original_response_payload,
                "final_response": dict(final_response),
                "session_id": policy_ctx.session_id,
                "user_id": policy_ctx.user_id,
            },
        )

        with tracer.start_as_current_span("send_to_client") as span:
            span.set_attribute("luthien.phase", "send_to_client")
            final_response_payload = dict(final_response)

            emitter.record(
                call_id,
                "pipeline.client_response",
                {
                    "payload": final_response_payload,
                    "session_id": policy_ctx.session_id,
                    "user_id": policy_ctx.user_id,
                },
            )
            # Wrap recorder calls so a flush failure on the success path
            # doesn't flip control to `except Exception` → set final_status=500
            # → fire webhook with success=False, http_status=500 for what was
            # actually a successful response. The streaming path achieves the
            # same isolation by firing the webhook BEFORE recorder.flush();
            # non-streaming inverts the order, so we wrap-and-swallow instead.
            try:
                request_log_recorder.record_outbound_response(body=final_response_payload, status=200)
                request_log_recorder.record_inbound_response(status=200, body=final_response_payload)
                request_log_recorder.flush()
            except Exception:
                logger.exception("[%s] non-streaming recorder flush failed (response was successful)", call_id)

            if usage_collector:
                usage_collector.record_completed(is_streaming=False)
                usage = final_response.get("usage")
                if usage:
                    usage_collector.record_tokens(
                        input_tokens=usage.get("input_tokens", 0),
                        output_tokens=usage.get("output_tokens", 0),
                    )

            return JSONResponse(
                content=final_response_payload,
                headers={"X-Call-ID": call_id},
            )
    except BackendAPIError as e:
        final_status = e.status_code
        raise
    except asyncio.CancelledError:
        # CancelledError is a BaseException; without this branch the webhook
        # would fire with success=False, http_status=200 (the initializer) — a
        # contradictory pair. 499 = Client Closed Request (nginx convention).
        final_status = 499
        raise
    except Exception:
        final_status = 500
        raise
    except BaseException:
        # Other BaseException subclasses (KeyboardInterrupt, SystemExit) would
        # otherwise fall through with final_status=200 still set, producing the
        # same contradictory `success=False, http_status=200` pair as
        # un-handled CancelledError did. 500 is the closest fit since the
        # request didn't complete. Re-raised so process termination is honored.
        final_status = 500
        raise
    finally:
        # Fire the webhook regardless of success/failure so consumers see
        # streaming AND non-streaming failures symmetrically (R4.2). Usage
        # data is empty on the error path; consumers should filter on success.
        #
        # Ordering note: on the success path the request_log_recorder has
        # already been flushed inside the try block above. On the error path
        # the recorder is NOT flushed (preexisting non-streaming behavior —
        # request log rows for failed non-streaming requests are silently
        # dropped). The webhook fire is independent of recorder state either
        # way; consumers wanting failed-request audit trails should use the
        # webhook itself rather than the request log table.
        _duration_ms = int((time.monotonic() - request_start_time) * 1000)
        _fire_webhook_for_completion(
            webhook_sender=webhook_sender,
            policy_ctx=policy_ctx,
            call_id=call_id,
            request_model_field=io.request.get("model"),
            response=final_response,
            duration_ms=_duration_ms,
            is_streaming=False,
            success=final_status == 200 and final_response is not None,
            http_status=final_status,
        )


def _format_sse_event(event: MessageStreamEvent | _StreamErrorEvent) -> str:
    """Format a streaming event as an SSE string.

    The client uses messages.create(stream=True), which yields only raw
    wire-protocol events — no synthetic SDK convenience events to filter.
    model_dump(mode="json") faithfully reproduces whatever the API sent,
    including any new fields the SDK hasn't added to model_fields yet, making
    the proxy as transparent as a direct connection. JSON mode matters: some
    wire fields are non-primitive in the SDK models (e.g. the code-execution
    container's `expires_at` is a datetime), and python-mode dumps of those
    crash json.dumps mid-stream.
    """
    if isinstance(event, dict):
        event_type = str(event.get("type", "unknown"))
        event_data: dict = dict(event)
    else:
        event_type = event.type
        event_data = event.model_dump(mode="json")

    json_data = json.dumps(event_data)
    return f"event: {event_type}\ndata: {json_data}\n\n"


def _build_error_event(e: Exception, call_id: str) -> _StreamErrorEvent:
    """Build an Anthropic-format error event for mid-stream errors.

    When errors occur after headers are sent, we can't return an HTTP error.
    Instead, emit an error event in the stream so clients can detect the failure.

    Args:
        e: Exception that occurred
        call_id: Transaction ID for logging

    Returns:
        Error event dict with error details
    """
    if isinstance(e, AnthropicStatusError):
        error_type = _ANTHROPIC_STATUS_ERROR_TYPE_MAP.get(e.status_code or 500, "api_error")
        message = str(e.message)
        logger.warning(f"[{call_id}] Mid-stream Anthropic API error: {e.status_code} {message}")
    elif isinstance(e, AnthropicConnectionError):
        error_type = "api_connection_error"
        message = client_error_detail(str(e), "An error occurred while connecting to the API.")
        logger.warning(f"[{call_id}] Mid-stream Anthropic connection error: {repr(e)}")
    elif isinstance(e, AnthropicUpstreamTransportError):
        # Raised by AnthropicClient.complete/stream when the actual upstream
        # connection drops (e.g. RemoteProtocolError, ReadTimeout, ReadError
        # while mid-read of a streaming response body) — the backend's
        # network, not a proxy defect (LUTHIEN-A/B/G). A raw
        # httpx.TransportError raised anywhere else (e.g. a policy's own
        # outbound call) is NOT this type and falls to the generic branch
        # below, where it stays error-level and visible.
        error_type = "api_connection_error"
        message = client_error_detail(str(e), "An error occurred while connecting to the API.")
        logger.warning(f"[{call_id}] Mid-stream transport error: {repr(e)}")
    else:
        error_type = "api_error"
        message = client_error_detail(str(e), "An internal error occurred while processing the request.")
        logger.error(f"[{call_id}] Mid-stream error: {repr(e)}")

    return _StreamErrorEvent(
        type="error",
        error=_ErrorDetail(
            type=error_type,
            message=message,
        ),
    )


def _build_protocol_violation_error_event(violations: list[StreamViolation], call_id: str) -> _StreamErrorEvent:
    """Build a client-parseable error event for a corrupted outbound stream.

    Emitted mid-stream (HTTP headers already sent, so no HTTP error is
    possible) when the incremental protocol validator detects an event that
    violates Anthropic's streaming event ordering. The corrupting event is
    never forwarded; the client receives this error event instead and fails
    the turn cleanly, rather than reconstructing a malformed assistant
    message that bricks the session (the PR #356 failure mode).

    Args:
        violations: Violations detected for the withheld event.
        call_id: Transaction ID, included so users can report the failure
                 and operators can find the matching log/trace records.

    Returns:
        Error event dict in Anthropic's error-event format.
    """
    rules = ", ".join(sorted({v.rule for v in violations}))
    return _StreamErrorEvent(
        type="error",
        error=_ErrorDetail(
            type="api_error",
            message=(
                f"Luthien proxy detected a corrupted response stream (protocol violation: {rules}) "
                "and stopped it before it could corrupt this session. The response was not delivered. "
                f"If retrying hits the same error, report transaction {call_id} to your administrator."
            ),
        ),
    )


# Maps Anthropic HTTP status codes to error type strings.
# Aligns with Anthropic's documented error types for proper client formatting.
_ANTHROPIC_STATUS_ERROR_TYPE_MAP: dict[int, str] = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    409: "conflict_error",
    422: "invalid_request_error",
    429: "rate_limit_error",
    500: "api_error",
    529: "overloaded_error",
}


def _handle_anthropic_error(e: Exception, call_id: str) -> None:
    """Handle Anthropic API errors by raising BackendAPIError.

    Uses BackendAPIError instead of HTTPException so the main.py exception
    handler can format the response properly and handle credential
    invalidation on 401.

    Args:
        e: Exception from Anthropic SDK
        call_id: Transaction ID for logging

    Raises:
        BackendAPIError: If the exception is a known Anthropic API error
    """
    if isinstance(e, CredentialError):
        logger.warning(f"[{call_id}] Credential error during policy execution: {repr(e)}")
        raise BackendAPIError(
            status_code=502,
            message=client_error_detail(
                f"Credential resolution failed: {e}",
                "The proxy could not authenticate to the backend service.",
            ),
            error_type="credential_error",
            client_format=ClientFormat.ANTHROPIC,
            provider="anthropic",
        ) from e
    elif isinstance(e, AnthropicStatusError):
        status_code = e.status_code or 500
        error_type = _ANTHROPIC_STATUS_ERROR_TYPE_MAP.get(status_code, "api_error")
        logger.warning(f"[{call_id}] Anthropic API error: {status_code} {e.message}")
        raise BackendAPIError(
            status_code=status_code,
            message=str(e.message),
            error_type=error_type,
            client_format=ClientFormat.ANTHROPIC,
            provider="anthropic",
        ) from e
    elif isinstance(e, AnthropicConnectionError):
        logger.warning(f"[{call_id}] Anthropic connection error: {repr(e)}")
        raise BackendAPIError(
            status_code=502,
            message=client_error_detail(str(e), "An error occurred while connecting to the API."),
            error_type="api_connection_error",
            client_format=ClientFormat.ANTHROPIC,
            provider="anthropic",
        ) from e
    elif isinstance(e, AnthropicUpstreamTransportError):
        # Same upstream-network carve-out as _build_error_event's mid-stream
        # branch, for the non-streaming path — previously this fell through
        # to "let them propagate" and surfaced as an unclassified 500.
        logger.warning(f"[{call_id}] Anthropic upstream transport error: {repr(e)}")
        raise BackendAPIError(
            status_code=502,
            message=client_error_detail(str(e), "An error occurred while connecting to the API."),
            error_type="api_connection_error",
            client_format=ClientFormat.ANTHROPIC,
            provider="anthropic",
        ) from e
    # For other exceptions, let them propagate


__all__ = ["process_anthropic_request", "_reconstruct_response_from_stream_events"]
