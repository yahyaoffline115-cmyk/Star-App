"""Pushes every decision to open browsers as Server-Sent Events."""

import asyncio
import json


class Broadcaster:
    def __init__(self) -> None:
        self.subscribers: set[asyncio.Queue] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.subscribers.discard(queue)

    def publish(self, event: dict) -> None:
        """Safe to call from worker threads: hands the event to the server's event loop."""
        if self.loop is None or self.loop.is_closed():
            return
        data = json.dumps(event, default=str)
        self.loop.call_soon_threadsafe(self._fan_out, data)

    def _fan_out(self, data: str) -> None:
        for queue in list(self.subscribers):
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                # A browser that stopped reading misses events rather than slowing everyone else.
                pass
