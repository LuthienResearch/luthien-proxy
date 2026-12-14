"""Tests for telemetry sender."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from luthien_proxy.usage_telemetry.collector import UsageCollector
from luthien_proxy.usage_telemetry.config import TelemetryConfig
from luthien_proxy.usage_telemetry.sender import TelemetrySender, build_payload


class TestBuildPayload:
    def test_payload_structure(self):
        config = TelemetryConfig(enabled=True, deployment_id="test-uuid")
        collector = UsageCollector()
        collector.record_accepted()
        collector.record_tokens(input_tokens=100, output_tokens=50)

        metrics = collector.snapshot_and_reset()
        payload = build_payload(config=config, metrics=metrics, interval_seconds=300)

        assert payload["schema_version"] == 1
        assert payload["deployment_id"] == "test-uuid"
        assert payload["interval_seconds"] == 300
        assert payload["metrics"]["requests_accepted"] == 1
        assert payload["metrics"]["input_tokens"] == 100
        assert "proxy_version" in payload
        assert "python_version" in payload
        assert "timestamp" in payload


class TestTelemetrySender:
    @pytest.mark.asyncio
    async def test_send_posts_to_endpoint(self):
        config = TelemetryConfig(enabled=True, deployment_id="test-uuid")
        collector = UsageCollector()
        collector.record_accepted()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        sender = TelemetrySender(
            resolve_config=AsyncMock(return_value=config),
            collector=collector,
            endpoint="https://test.example.com/v1/events",
            interval_seconds=300,
        )

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient", return_value=mock_client):
            await sender.send_once()

        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args
        assert call_args[0][0] == "https://test.example.com/v1/events"
        posted_data = call_args[1]["json"]
        assert posted_data["metrics"]["requests_accepted"] == 1

    @pytest.mark.asyncio
    async def test_send_failure_logs_and_continues(self):
        """Network errors should be logged, not raised."""
        config = TelemetryConfig(enabled=True, deployment_id="test-uuid")
        collector = UsageCollector()
        collector.record_accepted()

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=Exception("network error"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        sender = TelemetrySender(
            resolve_config=AsyncMock(return_value=config),
            collector=collector,
            endpoint="https://test.example.com/v1/events",
            interval_seconds=300,
        )

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient", return_value=mock_client):
            await sender.send_once()  # should not raise

    @pytest.mark.asyncio
    async def test_skips_empty_intervals(self):
        """Don't send if no requests were recorded."""
        config = TelemetryConfig(enabled=True, deployment_id="test-uuid")
        collector = UsageCollector()  # no data recorded

        sender = TelemetrySender(
            resolve_config=AsyncMock(return_value=config),
            collector=collector,
            endpoint="https://test.example.com/v1/events",
            interval_seconds=300,
        )

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient") as mock_cls:
            await sender.send_once()
            mock_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_sends_cross_interval_completions(self):
        """Completions from requests accepted in a prior interval should still be sent."""
        config = TelemetryConfig(enabled=True, deployment_id="test-uuid")
        collector = UsageCollector()

        # Request was accepted in a previous interval (already snapshotted),
        # but completes in this interval
        collector.record_completed(is_streaming=True)
        collector.record_tokens(input_tokens=500, output_tokens=200)

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        sender = TelemetrySender(
            resolve_config=AsyncMock(return_value=config),
            collector=collector,
            endpoint="https://test.example.com/v1/events",
            interval_seconds=300,
        )

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient", return_value=mock_client):
            await sender.send_once()

        mock_client.post.assert_called_once()
        posted_data = mock_client.post.call_args[1]["json"]
        assert posted_data["metrics"]["requests_accepted"] == 0
        assert posted_data["metrics"]["requests_completed"] == 1
        assert posted_data["metrics"]["input_tokens"] == 500
        assert posted_data["metrics"]["output_tokens"] == 200


def _ok_client() -> AsyncMock:
    response = MagicMock()
    response.status_code = 200
    client = AsyncMock()
    client.post = AsyncMock(return_value=response)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


class TestRuntimeOptOut:
    """The sender re-reads the enabled setting before every send."""

    @pytest.mark.asyncio
    async def test_disabled_does_not_send(self):
        collector = UsageCollector()
        collector.record_accepted()
        sender = TelemetrySender(
            resolve_config=AsyncMock(return_value=TelemetryConfig(enabled=False, deployment_id="dep")),
            collector=collector,
            endpoint="https://test.example.com/v1/events",
        )

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient") as mock_cls:
            await sender.send_once()

        mock_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_usage_from_a_disabled_interval_is_never_sent_later(self):
        """Counters are drained while disabled, so turning telemetry back on sends only new usage."""
        collector = UsageCollector()
        resolve_config = AsyncMock(return_value=TelemetryConfig(enabled=False, deployment_id="dep"))
        sender = TelemetrySender(resolve_config=resolve_config, collector=collector, endpoint="https://t.example/v1")
        client = _ok_client()

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient", return_value=client):
            collector.record_accepted()
            collector.record_tokens(input_tokens=900, output_tokens=900)
            await sender.send_once()
            resolve_config.return_value = TelemetryConfig(enabled=True, deployment_id="dep")
            collector.record_accepted()
            await sender.send_once()

        client.post.assert_called_once()
        metrics = client.post.call_args[1]["json"]["metrics"]
        assert metrics["requests_accepted"] == 1
        assert metrics["input_tokens"] == 0

    @pytest.mark.asyncio
    async def test_turning_off_between_sends_stops_the_next_send(self):
        collector = UsageCollector()
        resolve_config = AsyncMock(return_value=TelemetryConfig(enabled=True, deployment_id="dep"))
        sender = TelemetrySender(resolve_config=resolve_config, collector=collector, endpoint="https://t.example/v1")
        client = _ok_client()

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient", return_value=client):
            collector.record_accepted()
            await sender.send_once()
            resolve_config.return_value = TelemetryConfig(enabled=False, deployment_id="dep")
            collector.record_accepted()
            await sender.send_once()

        client.post.assert_called_once()

    @pytest.mark.asyncio
    async def test_payload_uses_the_current_deployment_id(self):
        collector = UsageCollector()
        collector.record_accepted()
        sender = TelemetrySender(
            resolve_config=AsyncMock(return_value=TelemetryConfig(enabled=True, deployment_id="current-id")),
            collector=collector,
            endpoint="https://t.example/v1",
        )
        client = _ok_client()

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient", return_value=client):
            await sender.send_once()

        assert client.post.call_args[1]["json"]["deployment_id"] == "current-id"

    @pytest.mark.asyncio
    async def test_empty_interval_does_not_read_the_setting(self):
        resolve_config = AsyncMock(return_value=TelemetryConfig(enabled=True, deployment_id="dep"))
        sender = TelemetrySender(
            resolve_config=resolve_config, collector=UsageCollector(), endpoint="https://t.example/v1"
        )

        await sender.send_once()

        resolve_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_shutdown_flush_respects_opt_out(self):
        collector = UsageCollector()
        sender = TelemetrySender(
            resolve_config=AsyncMock(return_value=TelemetryConfig(enabled=False, deployment_id="dep")),
            collector=collector,
            endpoint="https://t.example/v1",
        )
        sender.start()
        collector.record_accepted()

        with patch("luthien_proxy.usage_telemetry.sender.httpx.AsyncClient") as mock_cls:
            await sender.stop()

        mock_cls.assert_not_called()
