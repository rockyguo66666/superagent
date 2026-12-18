import asyncio

from app import events
from app.events import EventBus, format_sse, sse_stream


def test_event_bus_publish_and_format():
    bus = EventBus()
    q = bus.subscribe()
    bus.publish({"type": "task.updated", "data": {"id": "t1"}})
    event = q.get_nowait()
    assert event["type"] == "task.updated"
    text = format_sse(event)
    assert text.startswith("event: task.updated\n")
    assert '"id": "t1"' in text


class _FakeRequest:
    """Minimal Request stand-in that reports disconnection after N checks."""

    def __init__(self, disconnect_after: int) -> None:
        self.calls = 0
        self.disconnect_after = disconnect_after

    async def is_disconnected(self) -> bool:
        self.calls += 1
        return self.calls >= self.disconnect_after


async def test_sse_stream_emits_event_then_heartbeat_and_unsubscribes(monkeypatch):
    monkeypatch.setattr(events, "HEARTBEAT_SECONDS", 0.01)
    bus = EventBus()
    stream = sse_stream(bus, _FakeRequest(3))
    first = asyncio.create_task(stream.__anext__())
    await asyncio.sleep(0)  # let the generator subscribe before publishing
    bus.publish({"type": "task.updated", "data": {"id": "t1"}})

    chunks = [await first]
    async for chunk in stream:
        chunks.append(chunk)

    assert chunks[0].startswith("event: task.updated\n")
    assert chunks[1] == ": heartbeat\n\n"
    assert bus._subscribers == []
