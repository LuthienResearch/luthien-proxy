"""LLM gateway API routes with unified request processing."""

from __future__ import annotations

import hashlib
import logging
import re
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from luthien_proxy.credential_manager import AuthMode, CredentialManager
from luthien_proxy.credentials import Credential, CredentialType
from luthien_proxy.dependencies import (
    get_anthropic_client,
    get_anthropic_policy,
    get_api_key,
    get_credential_manager,
    get_db_pool,
    get_dependencies,
    get_emitter,
    get_rate_limiter,
    get_usage_collector,
    get_webhook_sender,
)
from luthien_proxy.llm import anthropic_client_cache
from luthien_proxy.llm.anthropic_client import GATEWAY_HOP_HEADER, GATEWAY_INSTANCE_ID, AnthropicClient
from luthien_proxy.observability.emitter import EventEmitterProtocol
from luthien_proxy.pipeline import process_anthropic_request
from luthien_proxy.policy_core.anthropic_execution_interface import (
    AnthropicExecutionInterface,
)
from luthien_proxy.rate_limit import TokenBucketRateLimiter
from luthien_proxy.usage_telemetry.collector import UsageCollector
from luthien_proxy.utils import db
from luthien_proxy.utils.secret_compare import matches_secret
from luthien_proxy.webhook.sender import WebhookSender

router = APIRouter(tags=["gateway"])
security = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)

ANTHROPIC_API_BASE = "https://api.anthropic.com"

# Shared httpx client for the passthrough proxy.  Reusing a single client
# avoids creating and tearing down a connection pool on every request.
_passthrough_client = httpx.AsyncClient(timeout=30.0)

# Endpoints the /v1/{path} passthrough forwards without the policy pipeline.
# Only non-generation endpoints belong here. Everything else is refused, so
# generation requests can only reach upstream through the policy pipeline.
_PASSTHROUGH_ALLOWLIST: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"messages/count_tokens")),
    ("GET", re.compile(r"models")),
    ("GET", re.compile(r"models/[A-Za-z0-9][A-Za-z0-9._:-]*")),
)


def is_passthrough_allowed(method: str, path: str) -> bool:
    """Return True if ``method /v1/{path}`` may skip the policy pipeline."""
    return any(method == allowed and pattern.fullmatch(path) for allowed, pattern in _PASSTHROUGH_ALLOWLIST)


# === AUTH ===

_CREDENTIAL_HEADERS = ("authorization", "x-api-key", "x-anthropic-api-key")
_FORWARDED_CLIENT_HEADERS = ("anthropic-beta", "anthropic-version", "content-type")


async def require_ascii_headers(request: Request) -> None:
    """Refuse non-ASCII values in the headers /v1 routes compare or forward upstream.

    The HTTP client can only send ASCII header values, so such a request could
    never be forwarded; refusing it up front gives a 401/400 instead of a 500.
    """
    if not _all_values_ascii(request, _CREDENTIAL_HEADERS):
        raise HTTPException(status_code=401, detail="Invalid API key")
    if not _all_values_ascii(request, _FORWARDED_CLIENT_HEADERS):
        raise HTTPException(status_code=400, detail="Header values must be ASCII")


async def reject_own_upstream_call(request: Request) -> None:
    """Refuse a request this gateway sent upstream itself, which means its upstream URL points back at it.

    Without this, every such request is forwarded to the gateway again, without end.
    """
    if any(matches_secret(value, GATEWAY_INSTANCE_ID) for value in request.headers.getlist(GATEWAY_HOP_HEADER)):
        logger.error(
            "Refused a request this gateway sent upstream itself: the upstream URL (ANTHROPIC_BASE_URL or a "
            "policy's api_base) points back at this gateway"
        )
        raise HTTPException(
            status_code=508,
            detail="Loop detected: the gateway's upstream URL points back at the gateway",
        )


def _all_values_ascii(request: Request, names: tuple[str, ...]) -> bool:
    """Check every occurrence of each header, since a repeated header may be read as its first or its last value."""
    return all(value.isascii() for name in names for value in request.headers.getlist(name))


async def get_request_credential(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Credential:
    """Extract credential from request headers. Runs once per request.

    This is the bottom of the dependency chain — verify_token depends on it,
    and resolve_anthropic_client depends on verify_token. Each runs once
    because of the linear chain.
    """
    bearer_token = credentials.credentials if credentials else None
    api_key_header = request.headers.get("x-api-key")
    token = bearer_token or api_key_header
    if not token:
        raise HTTPException(status_code=401, detail="Missing API key")

    is_bearer = bearer_token is not None
    return Credential(
        value=token,
        credential_type=CredentialType.AUTH_TOKEN if is_bearer else CredentialType.API_KEY,
        platform="anthropic",
    )


async def verify_token(
    credential: Credential = Depends(get_request_credential),
    api_key: str | None = Depends(get_api_key),
    credential_manager: CredentialManager | None = Depends(get_credential_manager),
) -> Credential:
    """Validate the extracted credential. Returns it if valid."""
    token = credential.value
    is_bearer = credential.credential_type == CredentialType.AUTH_TOKEN

    if credential_manager is None:
        if api_key is not None and matches_secret(token, api_key):
            return credential
        raise HTTPException(status_code=401, detail="Invalid API key")

    auth_mode = credential_manager.config.auth_mode

    if auth_mode == AuthMode.CLIENT_KEY:
        if api_key is not None and matches_secret(token, api_key):
            return credential
        raise HTTPException(status_code=401, detail="Invalid API key")

    if auth_mode == AuthMode.PASSTHROUGH:
        if credential_manager.config.validate_credentials:
            if not await credential_manager.validate_credential(token, is_bearer=is_bearer):
                raise HTTPException(status_code=401, detail="Invalid credential")
        return credential

    # BOTH mode: try the shared client key first, fall through to passthrough
    if api_key is not None and matches_secret(token, api_key):
        return credential
    if credential_manager.config.validate_credentials:
        if not await credential_manager.validate_credential(token, is_bearer=is_bearer):
            raise HTTPException(status_code=401, detail="Invalid API key or credential")
    return credential


async def resolve_anthropic_client(
    request: Request,
    credential: Credential = Depends(verify_token),
    api_key: str | None = Depends(get_api_key),
    credential_manager: CredentialManager | None = Depends(get_credential_manager),
    base_client: AnthropicClient | None = Depends(get_anthropic_client),
) -> tuple[AnthropicClient, Credential | None]:
    """Build an AnthropicClient from the validated credential.

    Returns both the client and the forwarding credential. These may differ
    if x-anthropic-api-key is present (client authenticates with one key
    but forwards with another).
    """
    token = credential.value
    is_bearer = credential.credential_type == CredentialType.AUTH_TOKEN
    auth_mode = credential_manager.config.auth_mode if credential_manager else AuthMode.CLIENT_KEY
    base_url = base_client._base_url if base_client else None

    async def _record_credential_type(cred_type: str) -> None:
        """Best-effort write of observed credential type for /api/admin/billing-status visibility."""
        if auth_mode == AuthMode.CLIENT_KEY:
            return
        deps = getattr(request.app.state, "dependencies", None)
        if deps:
            deps.last_credential_info = {"type": cred_type, "timestamp": time.time()}

    # x-anthropic-api-key overrides the forwarding credential only.
    # The auth credential (from get_request_credential) was used for
    # validation. The override key is a separate identity for the backend.
    explicit_key = request.headers.get("x-anthropic-api-key")
    if explicit_key is not None:
        if not explicit_key.strip():
            raise HTTPException(status_code=401, detail="x-anthropic-api-key header is empty")
        await _record_credential_type("user_api_key")
        forwarding_cred = Credential(
            value=explicit_key,
            credential_type=CredentialType.API_KEY,
            platform="anthropic",
        )
        client = await anthropic_client_cache.get_client(explicit_key, auth_type="api_key", base_url=base_url)
        return client, forwarding_cred

    # Passthrough: forward the request credential to Anthropic.
    # The transport header is authoritative: Bearer = OAuth, x-api-key = API key.
    matches_client_key = api_key is not None and matches_secret(token, api_key)
    use_passthrough = not matches_client_key or auth_mode == AuthMode.PASSTHROUGH
    if use_passthrough:
        if is_bearer:
            await _record_credential_type("oauth")
            client = await anthropic_client_cache.get_client(token, auth_type="auth_token", base_url=base_url)
            return client, credential
        await _record_credential_type("user_api_key")
        client = await anthropic_client_cache.get_client(token, auth_type="api_key", base_url=base_url)
        return client, credential

    # Client-key match: use the server's configured upstream client.
    # user_credential is None here — the shared client key authenticated the
    # request but the backend uses the server's ANTHROPIC_API_KEY.
    if base_client is None:
        raise HTTPException(
            status_code=500,
            detail="No Anthropic credentials available (set ANTHROPIC_API_KEY or use passthrough auth)",
        )
    await _record_credential_type("client_key_match")
    return base_client, None


def _hashed_key_prefix(value: str) -> str:
    """Short SHA-256 prefix of a credential, safe to log (raw value never logged)."""
    return hashlib.sha256(value.encode()).hexdigest()[:12]


async def check_rate_limit(
    request: Request,
    credential: Credential = Depends(verify_token),
    rate_limiter: TokenBucketRateLimiter | None = Depends(get_rate_limiter),
) -> None:
    """Enforce per-key rate limit.

    Translates the limiter's transport-agnostic RateLimitDecision into HTTP:
    raises 429 with Retry-After / X-RateLimit-* headers when denied, and stashes
    the decision on ``request.state`` so ``RateLimitHeaderMiddleware`` can attach
    X-RateLimit-* headers to the successful response. (The headers can't be set on
    an injected ``Response`` here: the /v1 routes return their own
    StreamingResponse/JSONResponse objects, which discard the dependency's
    Response headers — hence the middleware.)
    """
    if rate_limiter is None:
        return

    decision = await rate_limiter.check(credential.value)

    if not decision.allowed:
        logger.warning(
            "Rate limit exceeded for key %s (limit=%d rpm, retry_after=%ds)",
            _hashed_key_prefix(credential.value),
            decision.limit,
            decision.retry_after,
        )
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded",
            headers={
                "Retry-After": str(decision.retry_after),
                "X-RateLimit-Limit": str(decision.limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(decision.reset_unix),
            },
        )

    request.state.rate_limit_decision = decision


# === ROUTES ===


@router.post("/v1/messages")
async def anthropic_messages(
    request: Request,
    _own_upstream_call: None = Depends(reject_own_upstream_call),
    _ascii_headers: None = Depends(require_ascii_headers),
    _rate_limit: None = Depends(check_rate_limit),
    client_and_credential: tuple[AnthropicClient, Credential | None] = Depends(resolve_anthropic_client),
    anthropic_policy: AnthropicExecutionInterface = Depends(get_anthropic_policy),
    emitter: EventEmitterProtocol = Depends(get_emitter),
    db_pool: db.DatabasePool | None = Depends(get_db_pool),
    usage_collector: UsageCollector | None = Depends(get_usage_collector),
    credential_manager: CredentialManager | None = Depends(get_credential_manager),
    webhook_sender: WebhookSender | None = Depends(get_webhook_sender),
):
    """Anthropic Messages API endpoint (native Anthropic path)."""
    anthropic_client, forwarding_credential = client_and_credential
    deps = get_dependencies(request)
    return await process_anthropic_request(
        request=request,
        policy=anthropic_policy,
        anthropic_client=anthropic_client,
        emitter=emitter,
        db_pool=db_pool,
        enable_request_logging=deps.enable_request_logging,
        usage_collector=usage_collector,
        user_credential=forwarding_credential,
        credential_manager=credential_manager,
        webhook_sender=webhook_sender,
        inference_provider_registry=deps.inference_provider_registry,
    )


# IMPORTANT: This catch-all MUST be registered after /v1/messages to avoid
# shadowing it.  FastAPI matches routes in registration order.
@router.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def proxy_passthrough(
    request: Request,
    path: str,
    _ascii_headers: None = Depends(require_ascii_headers),
    _rate_limit: None = Depends(check_rate_limit),
):
    """Proxy the allowlisted non-generation /v1/* endpoints to Anthropic.

    Claude Code uses /v1/messages/count_tokens and /v1/models, which have no
    policy-relevant content. Every other path gets 404, so generation can only
    go through /v1/messages and the policy pipeline.
    """
    if not is_passthrough_allowed(request.method, path):
        logger.warning("Refused passthrough for %s %r", request.method, f"/v1/{path[:200]}")
        raise HTTPException(status_code=404, detail="Not found")

    # Build upstream URL
    upstream_url = f"{ANTHROPIC_API_BASE}/v1/{path}"

    # Forward relevant headers (auth, content-type, anthropic-specific)
    forward_headers: dict[str, str] = {}
    for key in ("authorization", "x-api-key", "content-type", "anthropic-version", "anthropic-beta"):
        if value := request.headers.get(key):
            forward_headers[key] = value

    # Read request body (if any)
    body = await request.body()

    try:
        upstream_response = await _passthrough_client.request(
            method=request.method,
            url=upstream_url,
            headers=forward_headers,
            content=body if body else None,
            params=dict(request.query_params),
        )
    except httpx.RequestError as e:
        logger.warning("Proxy passthrough error for /v1/%s: %s", path, repr(e))
        raise HTTPException(status_code=502, detail="Failed to connect to upstream API")

    # Forward the response back to the client
    response_headers = {}
    for key in ("content-type", "x-request-id", "request-id"):
        if value := upstream_response.headers.get(key):
            response_headers[key] = value

    return Response(
        content=upstream_response.content,
        status_code=upstream_response.status_code,
        headers=response_headers,
    )


__all__ = ["router"]
