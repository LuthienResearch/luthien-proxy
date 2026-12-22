"""Unit tests for gateway routes - auth modes and client resolution."""

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from tests.constants import DEFAULT_TEST_MODEL

from luthien_proxy.credential_manager import AuthConfig, AuthMode, CredentialManager
from luthien_proxy.gateway_routes import is_passthrough_allowed
from luthien_proxy.llm.anthropic_client import GATEWAY_HOP_HEADER, GATEWAY_INSTANCE_ID, AnthropicClient


class TestAnthropicClientWithApiKey:
    """Test AnthropicClient.with_api_key() method."""

    def test_creates_new_instance(self):
        original = AnthropicClient(api_key="original-key")
        new_client = original.with_api_key("new-key")
        assert new_client is not original
        assert isinstance(new_client, AnthropicClient)

    def test_preserves_base_url(self):
        original = AnthropicClient(api_key="original-key", base_url="https://custom.api.com")
        new_client = original.with_api_key("new-key")
        assert new_client._base_url == "https://custom.api.com"

    def test_no_base_url(self):
        original = AnthropicClient(api_key="original-key")
        new_client = original.with_api_key("new-key")
        assert new_client._base_url is None


class TestAnthropicClientWithAuthToken:
    """Test AnthropicClient.with_auth_token() method."""

    def test_creates_new_instance(self):
        original = AnthropicClient(api_key="original-key")
        new_client = original.with_auth_token("oauth-token")
        assert new_client is not original
        assert isinstance(new_client, AnthropicClient)

    def test_preserves_base_url(self):
        original = AnthropicClient(api_key="original-key", base_url="https://custom.api.com")
        new_client = original.with_auth_token("oauth-token")
        assert new_client._base_url == "https://custom.api.com"


class TestGatewayAuthAndClientResolution:
    """Test auth modes and Anthropic client resolution via resolve_anthropic_client."""

    @pytest.fixture
    def mock_app(self):
        """Create a minimal FastAPI app with gateway routes for testing."""
        from luthien_proxy.dependencies import Dependencies
        from luthien_proxy.gateway_routes import router
        from luthien_proxy.policy_core import AnthropicExecutionInterface

        app = FastAPI()
        app.include_router(router)

        mock_policy_manager = MagicMock()
        mock_policy = MagicMock()
        mock_policy.__class__.__name__ = "TestPolicy"
        mock_policy_manager.current_policy = mock_policy

        mock_anthropic_client = MagicMock(spec=AnthropicClient)
        mock_anthropic_client._base_url = None

        mock_credential_manager = MagicMock(spec=CredentialManager)
        mock_credential_manager.config = AuthConfig(
            auth_mode=AuthMode.CLIENT_KEY,
            validate_credentials=True,
            valid_cache_ttl_seconds=3600,
            invalid_cache_ttl_seconds=300,
        )
        mock_credential_manager.validate_credential = AsyncMock(return_value=True)
        mock_credential_manager._redis = AsyncMock()
        mock_credential_manager._redis.setex = AsyncMock()

        mock_anthropic_policy = MagicMock(spec=AnthropicExecutionInterface)

        deps = MagicMock(spec=Dependencies)
        deps.api_key = "test-proxy-key"
        deps.anthropic_client = mock_anthropic_client
        deps.credential_manager = mock_credential_manager
        deps.policy = mock_policy
        deps.emitter = MagicMock()
        deps.db_pool = None
        deps.enable_request_logging = False
        deps.rate_limiter = None
        deps.get_anthropic_policy.return_value = mock_anthropic_policy

        app.state.dependencies = deps
        return app, mock_anthropic_client, mock_credential_manager, deps

    def test_client_key_mode_accepts_correct_key(self, mock_app):
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.CLIENT_KEY)

        with patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process:
            mock_process.return_value = MagicMock()
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer test-proxy-key"},
            )
            assert response.status_code == 200

    def test_request_sent_by_this_gateway_is_refused_with_508(self, mock_app):
        """A request carrying this process's own id came back from its own upstream call: a loop."""
        app, _, _, _ = mock_app

        with patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process:
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/v1/messages",
                json={"model": DEFAULT_TEST_MODEL, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 10},
                headers={"Authorization": "Bearer test-proxy-key", GATEWAY_HOP_HEADER: GATEWAY_INSTANCE_ID},
            )

        assert response.status_code == 508
        mock_process.assert_not_called()

    def test_request_sent_by_another_gateway_is_served(self, mock_app):
        """Chaining two gateways stays possible: only this process's own id is refused."""
        app, _, _, _ = mock_app

        with patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process:
            mock_process.return_value = MagicMock()
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/v1/messages",
                json={"model": DEFAULT_TEST_MODEL, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 10},
                headers={"Authorization": "Bearer test-proxy-key", GATEWAY_HOP_HEADER: "another-gateway"},
            )

        assert response.status_code == 200
        mock_process.assert_called_once()

    def test_client_key_mode_rejects_wrong_key(self, mock_app):
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.CLIENT_KEY)

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            "/v1/messages",
            json={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 10,
            },
            headers={"Authorization": "Bearer wrong-key"},
        )
        assert response.status_code == 401

    def test_passthrough_mode_validates_credential(self, mock_app):
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)

        with patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process:
            mock_process.return_value = MagicMock()
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer some-anthropic-token"},
            )
            assert response.status_code == 200
            credential_manager.validate_credential.assert_called_once_with("some-anthropic-token", is_bearer=True)

    def test_passthrough_mode_rejects_invalid(self, mock_app):
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)
        credential_manager.validate_credential = AsyncMock(return_value=False)

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            "/v1/messages",
            json={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 10,
            },
            headers={"Authorization": "Bearer bad-token"},
        )
        assert response.status_code == 401

    def test_both_mode_accepts_client_key(self, mock_app):
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.BOTH)

        with patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process:
            mock_process.return_value = MagicMock()
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer test-proxy-key"},
            )
            assert response.status_code == 200
            credential_manager.validate_credential.assert_not_called()

    def test_both_mode_falls_through_to_passthrough(self, mock_app):
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.BOTH)

        with patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process:
            mock_process.return_value = MagicMock()
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer some-anthropic-token"},
            )
            assert response.status_code == 200
            credential_manager.validate_credential.assert_called_once_with("some-anthropic-token", is_bearer=True)

    def test_missing_key_returns_401(self, mock_app):
        app, _, _, _ = mock_app

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            "/v1/messages",
            json={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 10,
            },
        )
        assert response.status_code == 401

    def test_x_anthropic_api_key_header_takes_precedence(self, mock_app):
        app, mock_anthropic_client, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.CLIENT_KEY)

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.anthropic_client_cache") as mock_cache,
        ):
            mock_cache.get_client = AsyncMock(return_value=MagicMock())
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={
                    "Authorization": "Bearer test-proxy-key",
                    "x-anthropic-api-key": "sk-ant-client-key-123",
                },
            )
            mock_cache.get_client.assert_called_once_with("sk-ant-client-key-123", auth_type="api_key", base_url=None)

    def test_empty_x_anthropic_api_key_returns_401(self, mock_app):
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.CLIENT_KEY)

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            "/v1/messages",
            json={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 10,
            },
            headers={
                "Authorization": "Bearer test-proxy-key",
                "x-anthropic-api-key": "",
            },
        )
        assert response.status_code == 401

    def test_both_mode_no_validation_forwards_passthrough(self, mock_app):
        """In BOTH mode with validate_credentials=False, non-proxy tokens pass through."""
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.BOTH)
        credential_manager.config = replace(credential_manager.config, validate_credentials=False)

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.anthropic_client_cache") as mock_cache,
        ):
            mock_cache.get_client = AsyncMock(return_value=MagicMock())
            mock_process.return_value = MagicMock()
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer some-anthropic-token"},
            )
            assert response.status_code == 200
            credential_manager.validate_credential.assert_not_called()
            mock_cache.get_client.assert_called_once_with("some-anthropic-token", auth_type="auth_token", base_url=None)

    def test_passthrough_bearer_creates_auth_token_client(self, mock_app):
        """In passthrough mode, a Bearer credential creates an auth_token client."""
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.anthropic_client_cache") as mock_cache,
        ):
            mock_cache.get_client = AsyncMock(return_value=MagicMock())
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer my-anthropic-token"},
            )
            mock_cache.get_client.assert_called_once_with("my-anthropic-token", auth_type="auth_token", base_url=None)

    def test_passthrough_bearer_with_api_key_prefix_creates_auth_token_client(self, mock_app):
        """In passthrough mode, Bearer transport is authoritative — even if the token
        looks like an API key, it's treated as auth_token because Bearer said so."""
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.anthropic_client_cache") as mock_cache,
        ):
            mock_cache.get_client = AsyncMock(return_value=MagicMock())
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer sk-ant-api03-test-key"},
            )
            mock_cache.get_client.assert_called_once_with(
                "sk-ant-api03-test-key", auth_type="auth_token", base_url=None
            )

    def test_passthrough_api_key_creates_api_key_client(self, mock_app):
        """In passthrough mode, an x-api-key credential creates an api_key client."""
        app, _, credential_manager, _ = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.anthropic_client_cache") as mock_cache,
        ):
            mock_cache.get_client = AsyncMock(return_value=MagicMock())
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"x-api-key": "sk-ant-my-key"},
            )
            mock_cache.get_client.assert_called_once_with("sk-ant-my-key", auth_type="api_key", base_url=None)

    def test_no_anthropic_client_returns_500_for_client_key(self, mock_app):
        """Proxy key auth with no ANTHROPIC_API_KEY configured returns 500."""
        app, _, credential_manager, deps = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.CLIENT_KEY)
        deps.anthropic_client = None

        client = TestClient(app, raise_server_exceptions=False)
        response = client.post(
            "/v1/messages",
            json={
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 10,
            },
            headers={"Authorization": "Bearer test-proxy-key"},
        )
        assert response.status_code == 500

    def test_passthrough_bearer_records_oauth_credential_type(self, mock_app):
        """In passthrough mode with bearer token, deps.last_credential_info updated with oauth type."""
        app, _, credential_manager, deps = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)
        deps.last_credential_info = {}

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.AnthropicClient") as MockClient,
        ):
            MockClient.return_value = MagicMock()
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer my-oauth-token"},
            )
            assert deps.last_credential_info["type"] == "oauth"
            assert "timestamp" in deps.last_credential_info

    def test_client_key_mode_does_not_record_credential_type(self, mock_app):
        """In client_key mode, last_credential_info is NOT updated (recording skipped)."""
        app, _, credential_manager, deps = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.CLIENT_KEY)
        deps.last_credential_info = {}

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.AnthropicClient") as MockClient,
        ):
            MockClient.return_value = MagicMock()
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer test-proxy-key"},
            )
            assert deps.last_credential_info == {}

    def test_x_anthropic_api_key_records_user_api_key_type(self, mock_app):
        """When x-anthropic-api-key header provided, deps.last_credential_info updated with user_api_key type."""
        app, _, credential_manager, deps = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)
        deps.last_credential_info = {}

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.AnthropicClient") as MockClient,
        ):
            MockClient.return_value = MagicMock()
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            response = client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={
                    "Authorization": "Bearer test-proxy-key",
                    "x-anthropic-api-key": "sk-ant-client-key-123",
                },
            )
            assert response.status_code == 200
            assert deps.last_credential_info["type"] == "user_api_key"
            assert "timestamp" in deps.last_credential_info

    def test_passthrough_x_api_key_non_anthropic_records_user_api_key(self, mock_app):
        """In passthrough mode, any x-api-key token records user_api_key (transport header is authoritative)."""
        app, _, credential_manager, deps = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)
        deps.last_credential_info = {}

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.AnthropicClient") as MockClient,
        ):
            MockClient.return_value = MagicMock()
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"x-api-key": "oauth-token-not-sk-ant"},
            )
            assert deps.last_credential_info["type"] == "user_api_key"
            assert "timestamp" in deps.last_credential_info

    def test_passthrough_x_api_key_anthropic_records_user_api_key(self, mock_app):
        """In passthrough mode, x-api-key with sk-ant-* token records user_api_key."""
        app, _, credential_manager, deps = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)
        deps.last_credential_info = {}

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.AnthropicClient") as MockClient,
        ):
            MockClient.return_value = MagicMock()
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"x-api-key": "sk-ant-api-key-123"},
            )
            assert deps.last_credential_info["type"] == "user_api_key"
            assert "timestamp" in deps.last_credential_info

    def test_passthrough_bearer_sk_ant_oat_records_oauth(self, mock_app):
        """Bearer token with sk-ant-oat prefix (Anthropic OAuth) records oauth, not user_api_key."""
        app, _, credential_manager, deps = mock_app
        credential_manager.config = replace(credential_manager.config, auth_mode=AuthMode.PASSTHROUGH)
        deps.last_credential_info = {}

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.gateway_routes.AnthropicClient") as MockClient,
        ):
            MockClient.return_value = MagicMock()
            mock_process.return_value = MagicMock()
            client = TestClient(app)
            client.post(
                "/v1/messages",
                json={
                    "model": DEFAULT_TEST_MODEL,
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers={"Authorization": "Bearer sk-ant-oat01-fake-oauth-token"},
            )
            assert deps.last_credential_info["type"] == "oauth"
            assert "timestamp" in deps.last_credential_info


class TestProxyPassthrough:
    """Test catch-all /v1/* proxy passthrough route."""

    @pytest.fixture
    def mock_app(self):
        """Create a minimal FastAPI app with gateway routes."""
        from luthien_proxy.dependencies import Dependencies
        from luthien_proxy.gateway_routes import router

        app = FastAPI()
        app.include_router(router)

        deps = MagicMock(spec=Dependencies)
        deps.api_key = "test-proxy-key"
        deps.credential_manager = None
        deps.anthropic_client = None
        deps.db_pool = None
        deps.enable_request_logging = False
        deps.rate_limiter = None
        app.state.dependencies = deps
        return app

    def test_passthrough_forwards_to_anthropic(self, mock_app):
        """Test that /v1/models is forwarded to Anthropic API."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.content = b'{"data": []}'
        mock_response.headers = {"content-type": "application/json"}

        with patch("luthien_proxy.gateway_routes._passthrough_client") as mock_client:
            mock_client.request = AsyncMock(return_value=mock_response)

            client = TestClient(mock_app, raise_server_exceptions=False)
            response = client.get(
                "/v1/models",
                headers={"Authorization": "Bearer test-proxy-key"},
            )

            assert response.status_code == 200
            mock_client.request.assert_called_once()
            call_kwargs = mock_client.request.call_args.kwargs
            assert call_kwargs["url"] == "https://api.anthropic.com/v1/models"

    def test_passthrough_requires_auth(self, mock_app):
        """Test that passthrough route requires authentication."""
        client = TestClient(mock_app, raise_server_exceptions=False)
        response = client.get("/v1/models")
        assert response.status_code == 401

    def test_count_tokens_is_forwarded(self, mock_app):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.content = b'{"input_tokens": 3}'
        mock_response.headers = {"content-type": "application/json"}

        with patch("luthien_proxy.gateway_routes._passthrough_client") as mock_client:
            mock_client.request = AsyncMock(return_value=mock_response)
            client = TestClient(mock_app, raise_server_exceptions=False)
            response = client.post(
                "/v1/messages/count_tokens",
                headers={"Authorization": "Bearer test-proxy-key"},
                json={"model": "m", "messages": []},
            )

        assert response.status_code == 200
        assert mock_client.request.call_args.kwargs["url"] == "https://api.anthropic.com/v1/messages/count_tokens"

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/v1/messages/"),
            ("POST", "/v1/unknown"),
            ("GET", "/v1/messages/count_tokens"),
            ("POST", "/v1/models"),
            ("DELETE", "/v1/models"),
            ("GET", "/v1/models/a/b"),
        ],
    )
    def test_unlisted_endpoints_are_refused(self, mock_app, method, path):
        with patch("luthien_proxy.gateway_routes._passthrough_client") as mock_client:
            mock_client.request = AsyncMock()
            client = TestClient(mock_app, raise_server_exceptions=False)
            response = client.request(method, path, headers={"Authorization": "Bearer test-proxy-key"})

        assert response.status_code == 404
        mock_client.request.assert_not_called()


class TestNonAsciiHeaders:
    """Header values the HTTP client can't send are refused before auth, validation or forwarding."""

    NON_ASCII = "caf\u00e9".encode("latin-1")

    @pytest.fixture
    def credential_manager(self):
        credential_manager = MagicMock(spec=CredentialManager)
        credential_manager.config = AuthConfig(
            auth_mode=AuthMode.BOTH,
            validate_credentials=True,
            valid_cache_ttl_seconds=3600,
            invalid_cache_ttl_seconds=300,
        )
        credential_manager.validate_credential = AsyncMock(return_value=True)
        return credential_manager

    @pytest.fixture
    def mock_app(self, credential_manager):
        from luthien_proxy.dependencies import Dependencies
        from luthien_proxy.gateway_routes import router

        app = FastAPI()
        app.include_router(router)
        deps = MagicMock(spec=Dependencies)
        deps.api_key = "test-proxy-key"
        deps.credential_manager = credential_manager
        deps.anthropic_client = AnthropicClient(api_key="sk-ant-server-key")
        deps.rate_limiter = None
        app.state.dependencies = deps
        return app

    @pytest.mark.parametrize("auth_mode", [AuthMode.CLIENT_KEY, AuthMode.PASSTHROUGH, AuthMode.BOTH])
    @pytest.mark.parametrize(
        ("headers", "expected_status"),
        [
            ({"Authorization": b"Bearer " + NON_ASCII}, 401),
            ({"x-api-key": NON_ASCII}, 401),
            ({"Authorization": b"Bearer test-proxy-key", "x-api-key": NON_ASCII}, 401),
            ({"Authorization": b"Bearer test-proxy-key", "x-anthropic-api-key": NON_ASCII}, 401),
            ({"Authorization": b"Bearer test-proxy-key", "anthropic-beta": NON_ASCII}, 400),
            ({"Authorization": b"Bearer test-proxy-key", "anthropic-version": NON_ASCII}, 400),
            ({"Authorization": b"Bearer test-proxy-key", "content-type": b"application/json; x=" + NON_ASCII}, 400),
        ],
    )
    @pytest.mark.parametrize(("method", "path"), [("POST", "/v1/messages"), ("GET", "/v1/models")])
    def test_non_ascii_header_is_refused_before_anything_runs(
        self, mock_app, credential_manager, auth_mode, headers, expected_status, method, path
    ):
        credential_manager.config = replace(credential_manager.config, auth_mode=auth_mode)

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request") as process,
            patch("luthien_proxy.gateway_routes._passthrough_client") as passthrough_client,
        ):
            passthrough_client.request = AsyncMock()
            response = TestClient(mock_app, raise_server_exceptions=False).request(method, path, headers=headers)

        assert response.status_code == expected_status
        process.assert_not_called()
        passthrough_client.request.assert_not_called()
        credential_manager.validate_credential.assert_not_awaited()

    @pytest.mark.parametrize(
        ("raw_headers", "expected_status"),
        [
            ([("authorization", b"Bearer test-proxy-key"), ("authorization", b"Bearer " + NON_ASCII)], 401),
            ([("x-api-key", b"user-key"), ("x-api-key", NON_ASCII)], 401),
            ([("x-api-key", NON_ASCII), ("x-api-key", b"user-key")], 401),
            (
                [("authorization", b"Bearer test-proxy-key"), ("anthropic-beta", b"x"), ("anthropic-beta", NON_ASCII)],
                400,
            ),
            (
                [("authorization", b"Bearer test-proxy-key"), ("anthropic-beta", NON_ASCII), ("anthropic-beta", b"x")],
                400,
            ),
        ],
    )
    @pytest.mark.parametrize(("method", "path"), [("POST", "/v1/messages"), ("GET", "/v1/models")])
    def test_repeated_header_with_a_non_ascii_value_is_refused(
        self, mock_app, raw_headers, expected_status, method, path
    ):
        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request") as process,
            patch("luthien_proxy.gateway_routes._passthrough_client") as passthrough_client,
        ):
            passthrough_client.request = AsyncMock()
            response = TestClient(mock_app, raise_server_exceptions=False).request(method, path, headers=raw_headers)

        assert response.status_code == expected_status
        process.assert_not_called()
        passthrough_client.request.assert_not_called()


class TestIsPassthroughAllowed:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "messages/count_tokens"),
            ("GET", "models"),
            ("GET", "models/claude-sonnet-4-5-20250929"),
        ],
    )
    def test_allowed(self, method, path):
        assert is_passthrough_allowed(method, path) is True

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "messages"),
            ("POST", "messages/"),
            ("POST", "Messages/count_tokens"),
            ("POST", "messages/count_tokens/"),
            ("POST", "unknown"),
            ("GET", "models/"),
            ("GET", "models/a/b"),
            ("GET", "messages/count_tokens"),
            ("PUT", "models"),
            ("GET", ""),
        ],
    )
    def test_refused(self, method, path):
        assert is_passthrough_allowed(method, path) is False


class TestRateLimitingRouteIntegration:
    """Test that rate limiting 429s surface correctly through the FastAPI route."""

    @pytest.fixture
    def rate_limited_app(self):
        from luthien_proxy.dependencies import Dependencies
        from luthien_proxy.gateway_routes import router
        from luthien_proxy.main import http_exception_handler
        from luthien_proxy.policy_core import AnthropicExecutionInterface
        from luthien_proxy.rate_limit import TokenBucketRateLimiter

        app = FastAPI()
        app.include_router(router)
        app.add_exception_handler(HTTPException, http_exception_handler)

        mock_policy_manager = MagicMock()
        mock_policy = MagicMock()
        mock_policy.__class__.__name__ = "TestPolicy"
        mock_policy_manager.current_policy = mock_policy

        mock_anthropic_client = MagicMock(spec=AnthropicClient)
        mock_anthropic_client._base_url = None

        mock_credential_manager = MagicMock(spec=CredentialManager)
        mock_credential_manager.config = AuthConfig(
            auth_mode=AuthMode.CLIENT_KEY,
            validate_credentials=True,
            valid_cache_ttl_seconds=3600,
            invalid_cache_ttl_seconds=300,
        )
        mock_credential_manager.validate_credential = AsyncMock(return_value=True)

        mock_anthropic_policy = MagicMock(spec=AnthropicExecutionInterface)

        deps = MagicMock(spec=Dependencies)
        deps.api_key = "test-proxy-key"
        deps.anthropic_client = mock_anthropic_client
        deps.credential_manager = mock_credential_manager
        deps.emitter = MagicMock()
        deps.db_pool = None
        deps.enable_request_logging = False
        deps.rate_limiter = TokenBucketRateLimiter(rpm=60, burst=1)
        deps.get_anthropic_policy.return_value = mock_anthropic_policy

        app.state.dependencies = deps
        return app

    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
    def test_rate_limited_request_returns_429_with_headers(self, rate_limited_app, path):
        from tests.constants import DEFAULT_TEST_MODEL

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.rate_limit.time.monotonic", return_value=1000.0),
        ):
            mock_process.return_value = MagicMock()
            client = TestClient(rate_limited_app, raise_server_exceptions=False)
            payload = {
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 10,
            }
            headers = {"Authorization": "Bearer test-proxy-key"}
            first_response = client.post("/v1/messages", json=payload, headers=headers)
            response = client.post(path, json=payload, headers=headers)

        assert first_response.status_code == 200
        assert response.status_code == 429
        assert response.json() == {
            "type": "error",
            "error": {"type": "rate_limit_error", "message": "Rate limit exceeded"},
        }
        assert response.headers["retry-after"] == "1"
        assert response.headers["x-ratelimit-limit"] == "60"
        assert response.headers["x-ratelimit-remaining"] == "0"
        assert response.headers["x-ratelimit-reset"].isdigit()

    def test_rate_limit_short_circuits_before_process_anthropic_request(self, rate_limited_app):
        from tests.constants import DEFAULT_TEST_MODEL

        with (
            patch("luthien_proxy.gateway_routes.process_anthropic_request", new_callable=AsyncMock) as mock_process,
            patch("luthien_proxy.rate_limit.time.monotonic", return_value=1000.0),
        ):
            mock_process.return_value = MagicMock()
            client = TestClient(rate_limited_app, raise_server_exceptions=False)
            payload = {
                "model": DEFAULT_TEST_MODEL,
                "messages": [{"role": "user", "content": "Hi"}],
                "max_tokens": 10,
            }
            headers = {"Authorization": "Bearer test-proxy-key"}
            client.post("/v1/messages", json=payload, headers=headers)
            mock_process.reset_mock()

            response = client.post("/v1/messages", json=payload, headers=headers)
            assert response.status_code == 429
            mock_process.assert_not_called()

    def test_proxy_passthrough_rate_limited(self, rate_limited_app):
        with (
            patch("luthien_proxy.gateway_routes._passthrough_client") as mock_client,
            patch("luthien_proxy.rate_limit.time.monotonic", return_value=1000.0),
        ):
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.content = b"{}"
            mock_response.headers = {}
            mock_client.request = AsyncMock(return_value=mock_response)

            client = TestClient(rate_limited_app, raise_server_exceptions=False)
            headers = {"Authorization": "Bearer test-proxy-key"}
            response1 = client.get("/v1/models", headers=headers)
            assert response1.status_code == 200

            response2 = client.get("/v1/models", headers=headers)
            assert response2.status_code == 429
