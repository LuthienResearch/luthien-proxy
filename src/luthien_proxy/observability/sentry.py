"""Sentry SDK integration — initialization and two-layer data scrubbing.

Layer 1 (EventScrubber): strips values by key name (api_key, token, etc.)
Layer 2 (before_send hook): summarizes LLM content variables with type+length,
strips cookies/server_name, redacts non-safe headers, and drops always-benign
exception types (e.g. a client disconnecting mid-request).
"""

from __future__ import annotations

import logging
from itertools import islice
from typing import Any

import sentry_sdk
from sentry_sdk.integrations.logging import ignore_logger
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber
from sentry_sdk.types import Event, Hint

from luthien_proxy.settings import Settings, get_settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Scrubbing constants and helpers (always importable for tests)
# ---------------------------------------------------------------------------

# IMPORTANT: When adding new local variables that carry LLM content (prompts,
# messages, responses) to pipeline code, add their names here so Sentry
# summarizes them instead of capturing the raw content.
# See dev/context/sentry.md for the full scrubbing design.
_LLM_CONTENT_VARS = {
    "body",
    "messages",
    "prompt",
    "request_message",
    "final_request",
    "final_request_dict",
    "anthropic_request",
    "initial_request",
    "backend_response",
    "final_response",
    "emitted",
    "accumulated_events",
    "raw_http_request",
}

_SAFE_REQUEST_KEYS = {"model", "stream", "max_tokens", "temperature", "top_p", "top_k"}
_SAFE_HEADERS = {"content-type", "accept", "user-agent", "x-request-id"}

_EXTRA_DENYLIST: list[str] = [
    "anthropic_api_key",
    "openai_api_key",
    "client_api_key",
    "admin_api_key",
    "resolved_api_key",
    "explicit_key",
    "bearer_token",
    "api_key_header",
]

# Exceptions that always mean "the client went away," never a proxy defect,
# identified by (module, type name) so an unrelated same-named class doesn't
# match by accident. Matched against the *built* event's exception list
# rather than hint["exc_info"]: a client disconnecting mid-body-read surfaces
# through an anyio TaskGroup as an ExceptionGroup, and by the time before_send
# runs the SDK has already flattened the group's members into
# event["exception"]["values"] — hint["exc_info"][1] would still be the
# outer ExceptionGroup, not the ClientDisconnect itself.
_DROPPED_EXCEPTION_TYPES = frozenset({("starlette.requests", "ClientDisconnect")})

# The (module, type) an ExceptionGroup/BaseExceptionGroup wrapper entry
# carries in the flattened list — never a real failure by itself, just the
# container for its members. Excluded when deciding whether "every exception
# in this event is a dropped one": a mixed group like
# ExceptionGroup(ClientDisconnect, RuntimeError) must still report, since
# RuntimeError is a genuine proxy-side failure riding alongside the
# disconnect, not something the carve-out should hide.
_EXCEPTION_GROUP_TYPES = frozenset({"ExceptionGroup", "BaseExceptionGroup"})


def _summarize(value: Any) -> Any:
    """Replace a value with its type and size, preserving debuggability."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return f"<str len={len(value)}>"
    if isinstance(value, bytes):
        return f"<bytes len={len(value)}>"
    if isinstance(value, list):
        return f"<list len={len(value)}>"
    if isinstance(value, dict):
        keys = list(islice(value.keys(), 8))
        suffix = ", ..." if len(value) > 8 else ""
        return f"<dict keys={keys}{suffix}>"
    return f"<{type(value).__name__}>"


def _sentry_before_send(event: Event, hint: Hint) -> Event | None:
    """Selectively redact sensitive data while preserving debugging context.

    Keeps variable names, types, and safe values (call_id, model, chunk_count).
    Strips: LLM content values, request bodies (keeps keys), cookies.
    The built-in EventScrubber handles API key/token/auth scrubbing by key name.

    Mutates event in-place per Sentry's before_send contract. Return None to
    drop the event entirely, or the (mutated) event to send it.
    """
    exc_info = hint.get("exc_info")
    if isinstance(exc_info, tuple) and exc_info[0] in {KeyboardInterrupt, SystemExit}:
        return None

    exception_values = event.get("exception", {}).get("values", [])
    leaf_exceptions = [e for e in exception_values if e.get("type") not in _EXCEPTION_GROUP_TYPES]
    if leaf_exceptions and all(
        (exc_entry.get("module"), exc_entry.get("type")) in _DROPPED_EXCEPTION_TYPES for exc_entry in leaf_exceptions
    ):
        return None

    event.pop("server_name", None)

    request = event.get("request", {})
    request.pop("cookies", None)
    if "headers" in request and isinstance(request["headers"], dict):
        request["headers"] = {
            k: v if k.lower() in _SAFE_HEADERS else "[REDACTED]" for k, v in request["headers"].items()
        }
    if "data" in request:
        if isinstance(request["data"], dict):
            request["data"] = {k: v if k in _SAFE_REQUEST_KEYS else _summarize(v) for k, v in request["data"].items()}
        elif isinstance(request["data"], (str, list)):
            request["data"] = _summarize(request["data"])

    for exc_entry in exception_values:
        for frame in exc_entry.get("stacktrace", {}).get("frames", []):
            frame_vars = frame.get("vars")
            if not frame_vars:
                continue
            for var_name in list(frame_vars.keys()):
                if var_name in _LLM_CONTENT_VARS:
                    frame_vars[var_name] = _summarize(frame_vars[var_name])

    return event


def init_sentry(settings: Settings | None = None) -> None:
    """Initialize Sentry SDK if enabled. No-op when disabled or DSN is missing."""
    if settings is None:
        settings = get_settings()

    if not settings.sentry_enabled:
        return

    if not settings.sentry_dsn:
        logger.warning("SENTRY_ENABLED=true but SENTRY_DSN is empty — Sentry is NOT active")
        return

    if not settings.sentry_dsn.startswith(("https://", "http://")):
        logger.warning(
            "SENTRY_ENABLED=true but SENTRY_DSN=%r is not a valid URL — Sentry is NOT active",
            settings.sentry_dsn,
        )
        return

    # OTel logs at ERROR for conditions that are its own concern, not ours:
    # exporter/collector reachability (Tempo down in local dev, or the
    # collector rejecting a batch — see LUTHIEN-C/F, which were `opentelemetry
    # .exporter.otlp.proto.http.{trace,metric}_exporter` reporting HTTP 403
    # from the OTel collector), and context-detach races on cross-task token
    # resets during streaming (a ValueError OTel already catches and logs
    # itself; the request is unaffected — this alone fired on ~every proxied
    # request, ~86k events in 13h on 2026-08-05, and exhausted the org error
    # quota). Telemetry-pipeline health is the collector's own monitors'
    # job (see the Datadog monitor for luthien-proxy errors, which excludes
    # `@logger:opentelemetry.*` for the same reason) — ignore the whole
    # `opentelemetry.*` logger namespace here rather than chasing each
    # sub-logger individually as new exporters/instrumentations add more.
    ignore_logger("opentelemetry.*")

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        send_default_pii=False,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        environment=settings.environment,
        release=f"{settings.service_name}@{settings.service_version}",
        server_name=settings.sentry_server_name or None,
        before_send=_sentry_before_send,
        in_app_include=["luthien_proxy"],
        event_scrubber=EventScrubber(denylist=DEFAULT_DENYLIST + _EXTRA_DENYLIST),
    )
    logger.info("Sentry initialized (env=%s)", settings.environment)
