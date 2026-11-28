"""Fan-out of messages to the connected UI over WebSocket."""

import asyncio
from typing import Any


class Hub:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queues: set[asyncio.Queue[dict[str, Any]]] = set()

    def bind(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """Set the event loop the WebSocket connections live on; None when it ends."""
        self._loop = loop

    def publish(self, message: dict[str, Any]) -> None:
        """Send a message to every connected UI. Safe to call from any thread."""
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._fan_out, message)

    def _fan_out(self, message: dict[str, Any]) -> None:
        for queue in self._queues:
            queue.put_nowait(message)

    def connect(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._queues.add(queue)
        return queue

    def disconnect(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._queues.discard(queue)
