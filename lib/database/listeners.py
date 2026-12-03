import asyncio
from contextlib import suppress
from typing import Any


class Listener:
    """Wakes whoever waits when PostgreSQL delivers a NOTIFY on the channel."""

    connection: Any
    event: asyncio.Event

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.event = asyncio.Event()

    @property
    def closed(self) -> bool:
        return bool(self.connection.is_closed())

    def wake(self, *_: object) -> None:
        self.event.set()

    async def wait(self, seconds: float) -> bool:
        """Whether a notification arrived within the given seconds."""
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self.event.wait()
        woken = self.event.is_set()
        self.event.clear()
        return woken
