"""In-process pub/sub event bus and Server-Sent Events helpers."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request

HEARTBEAT_SECONDS = 15.0


@dataclass
class EventBus:
    """Fan out published events to every current subscriber queue."""

    _subscribers: list[asyncio.Queue[dict[str, Any]]] = field(
        default_factory=list
    )

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        try:
            self._subscribers.remove(queue)
        except ValueError:
            pass

    def publish(self, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            queue.put_nowait(event)


def format_sse(event: dict[str, Any]) -> str:
    """Render one bus event as an SSE frame."""
    event_type = str(event.get("type") or "message")
    data = json.dumps(event.get("data", {}), ensure_ascii=False)
    return f"event: {event_type}\ndata: {data}\n\n"


async def sse_stream(
    bus: EventBus, request: Request
) -> AsyncIterator[str]:
    """Yield bus events as SSE frames, with a heartbeat comment when idle."""
    queue = bus.subscribe()
    try:
        while not await request.is_disconnected():
            try:
                event = await asyncio.wait_for(
                    queue.get(), timeout=HEARTBEAT_SECONDS
                )
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            yield format_sse(event)
    finally:
        bus.unsubscribe(queue)
