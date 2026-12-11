"""Reject oversized auth settings without disrupting subsequent conversation history."""

import asyncio
import uuid

import httpx
import pytest
from tests.luthien_proxy.e2e_tests.mock_anthropic.responses import text_response

pytestmark = [pytest.mark.sqlite_e2e, pytest.mark.asyncio]


@pytest.mark.parametrize("field", ["valid_cache_ttl_seconds", "invalid_cache_ttl_seconds"])
async def test_oversized_auth_ttl_rejected_and_history_still_recorded(
    gateway_url, auth_headers, admin_headers, mock_anthropic, field
):
    session_id = f"sqlite-write-recovery-{uuid.uuid4().hex}"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=15.0) as client:
        original_config = await client.get("/api/admin/auth/config", headers=admin_headers)
        assert original_config.status_code == 200

        rejected = await client.post("/api/admin/auth/config", headers=admin_headers, json={field: 2**64})
        assert rejected.status_code == 422

        current_config = await client.get("/api/admin/auth/config", headers=admin_headers)
        assert current_config.status_code == 200
        assert current_config.json() == original_config.json()

        for turn in range(2):
            mock_anthropic.enqueue(text_response(f"Reply {turn}"))
            response = await client.post(
                "/v1/messages",
                headers={**auth_headers, "x-session-id": session_id},
                json={
                    "model": "claude-haiku-4-5",
                    "max_tokens": 100,
                    "messages": [{"role": "user", "content": f"Record request {turn}"}],
                },
            )
            assert response.status_code == 200

        for _ in range(40):
            history = await client.get(f"/api/history/sessions/{session_id}", headers=admin_headers)
            if history.status_code == 200 and len(history.json()["turns"]) == 2:
                break
            await asyncio.sleep(0.05)

        assert history.status_code == 200
        assert len(history.json()["turns"]) == 2
