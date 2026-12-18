"""Unit tests for in-process event publisher."""

import asyncio
import json
import logging

import pytest

from luthien_proxy.observability.event_publisher import SUBSCRIBER_QUEUE_SIZE, InProcessEventPublisher


class TestInProcessEventPublisher:
    @pytest.mark.asyncio
    async def test_publish_delivers_to_subscriber(self):
        publisher = InProcessEventPublisher()
        received: list[str] = []

        async def consume():
            async for event in publisher.stream_events(heartbeat_seconds=999):
                received.append(event)
                break  # stop after first event

        consumer_task = asyncio.create_task(consume())
        await asyncio.sleep(0.01)  # let consumer register

        await publisher.publish_event("call-1", "test.event", {"key": "value"})
        await asyncio.wait_for(consumer_task, timeout=1.0)

        assert len(received) == 1
        assert "call-1" in received[0]
        assert "test.event" in received[0]

    @pytest.mark.asyncio
    async def test_publish_delivers_to_multiple_subscribers(self):
        publisher = InProcessEventPublisher()
        received_a: list[str] = []
        received_b: list[str] = []

        async def consume(target: list[str]):
            async for event in publisher.stream_events(heartbeat_seconds=999):
                target.append(event)
                break

        task_a = asyncio.create_task(consume(received_a))
        task_b = asyncio.create_task(consume(received_b))
        await asyncio.sleep(0.01)

        await publisher.publish_event("call-1", "test.event")
        await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=1.0)

        assert len(received_a) == 1
        assert len(received_b) == 1

    @pytest.mark.asyncio
    async def test_end_streams_ends_open_and_later_streams(self):
        publisher = InProcessEventPublisher()

        async def consume() -> list[str]:
            return [event async for event in publisher.stream_events(heartbeat_seconds=999)]

        open_streams = [asyncio.create_task(consume()) for _ in range(2)]
        await asyncio.sleep(0.01)

        publisher.end_streams()

        assert await asyncio.wait_for(asyncio.gather(*open_streams), timeout=2.0) == [[], []]
        assert await asyncio.wait_for(consume(), timeout=0.5) == []
        assert not publisher._subscribers

    @pytest.mark.asyncio
    async def test_no_subscribers_does_not_error(self):
        publisher = InProcessEventPublisher()
        await publisher.publish_event("call-1", "test.event")  # should not raise

    @pytest.mark.asyncio
    async def test_cancelled_subscriber_does_not_receive_events(self):
        """After cancellation, new events are not delivered to the cancelled consumer."""
        publisher = InProcessEventPublisher()
        received: list[str] = []

        async def consume():
            async for event in publisher.stream_events(heartbeat_seconds=999):
                received.append(event)

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.01)

        # Deliver one event, then cancel
        await publisher.publish_event("call-1", "before.cancel")
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Publish after cancel — should not raise, should not deliver
        await publisher.publish_event("call-2", "after.cancel")
        assert len(received) == 1
        assert "before.cancel" in received[0]

    @pytest.mark.asyncio
    async def test_stream_events_produces_sse_format(self):
        publisher = InProcessEventPublisher()
        received: list[str] = []

        async def consume():
            async for event in publisher.stream_events(heartbeat_seconds=999):
                received.append(event)
                break

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.01)

        await publisher.publish_event("call-1", "test.event")
        await asyncio.wait_for(task, timeout=1.0)

        assert received[0].startswith("data: ")
        assert received[0].endswith("\n\n")
        payload = json.loads(received[0].removeprefix("data: ").strip())
        assert payload["call_id"] == "call-1"
        assert payload["event_type"] == "test.event"


async def _start_slow_consumer(publisher: InProcessEventPublisher) -> tuple[asyncio.Task, list[str], asyncio.Event]:
    """Consumer that reads one event, then stalls until the gate opens, then reads everything else."""
    received: list[str] = []
    gate = asyncio.Event()

    async def consume():
        async for event in publisher.stream_events(heartbeat_seconds=999):
            received.append(event)
            if len(received) == 1:
                await gate.wait()

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    await publisher.publish_event("first", "test.event")
    await asyncio.sleep(0.01)
    return task, received, gate


class TestDroppedSubscriber:
    @pytest.mark.asyncio
    async def test_dropped_subscriber_gets_its_backlog_then_the_stream_ends(self):
        publisher = InProcessEventPublisher()
        task, received, gate = await _start_slow_consumer(publisher)

        for i in range(SUBSCRIBER_QUEUE_SIZE + 1):
            await publisher.publish_event(f"burst-{i}", "test.event")
        for i in range(5):
            await publisher.publish_event(f"after-drop-{i}", "test.event")
        gate.set()
        await asyncio.wait_for(task, timeout=2.0)

        assert len(received) == 1 + SUBSCRIBER_QUEUE_SIZE
        assert f"burst-{SUBSCRIBER_QUEUE_SIZE - 1}" in received[-1]
        assert not any("after-drop" in event for event in received)

    @pytest.mark.asyncio
    async def test_subscriber_is_dropped_once_and_gets_nothing_published_afterwards(self, caplog):
        publisher = InProcessEventPublisher()
        task, received, gate = await _start_slow_consumer(publisher)

        with caplog.at_level(logging.WARNING, logger="luthien_proxy.observability.event_publisher"):
            for i in range(SUBSCRIBER_QUEUE_SIZE + 1):
                await publisher.publish_event(f"burst-{i}", "test.event")
            gate.set()
            for i in range(50):
                await publisher.publish_event(f"while-draining-{i}", "test.event")
                await asyncio.sleep(0)
            await asyncio.wait_for(task, timeout=2.0)

        assert [r.getMessage() for r in caplog.records].count("Dropping slow event subscriber") == 1
        assert not any("while-draining" in event for event in received)

    @pytest.mark.asyncio
    async def test_subscriber_that_keeps_up_is_not_affected(self):
        publisher = InProcessEventPublisher()
        slow_task, _, gate = await _start_slow_consumer(publisher)
        fast_received: list[str] = []

        async def consume_fast():
            async for event in publisher.stream_events(heartbeat_seconds=999):
                fast_received.append(event)

        fast_task = asyncio.create_task(consume_fast())
        await asyncio.sleep(0.01)
        for i in range(SUBSCRIBER_QUEUE_SIZE + 10):
            await publisher.publish_event(f"burst-{i}", "test.event")
            if i % 100 == 0:
                await asyncio.sleep(0)
        await asyncio.sleep(0.05)

        assert len(fast_received) == SUBSCRIBER_QUEUE_SIZE + 10
        assert not fast_task.done()
        gate.set()
        await asyncio.wait_for(slow_task, timeout=2.0)
        fast_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await fast_task

    @pytest.mark.asyncio
    async def test_reconnecting_after_a_drop_receives_new_events(self):
        publisher = InProcessEventPublisher()
        task, _, gate = await _start_slow_consumer(publisher)
        for i in range(SUBSCRIBER_QUEUE_SIZE + 1):
            await publisher.publish_event(f"burst-{i}", "test.event")
        gate.set()
        await asyncio.wait_for(task, timeout=2.0)

        received: list[str] = []

        async def reconnect():
            async for event in publisher.stream_events(heartbeat_seconds=999):
                received.append(event)
                break

        reconnect_task = asyncio.create_task(reconnect())
        await asyncio.sleep(0.01)
        await publisher.publish_event("after-reconnect", "test.event")
        await asyncio.wait_for(reconnect_task, timeout=1.0)
        assert "after-reconnect" in received[0]
