import asyncio
from contextlib import suppress

from asyncpg import Connection


class Listener:
    """Collects the payloads PostgreSQL delivers with NOTIFY on one channel."""

    connection: Connection
    event: asyncio.Event
    payloads: list[str]

    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.event = asyncio.Event()
        self.payloads = []

    @property
    def closed(self) -> bool:
        return bool(self.connection.is_closed())

    def wake(self, _connection: object, _pid: int, _channel: str, payload: str) -> None:
        self.payloads.append(payload)
        self.event.set()

    async def wait(self, seconds: float) -> list[str]:
        """The payloads that arrived, waiting up to the given seconds for one."""
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self.event.wait()
        if not self.event.is_set():
            # NOTE: a listener sends nothing, so only a query shows that it went silent
            await self.connection.execute('SELECT 1')
        self.event.clear()
        payloads, self.payloads = self.payloads, []
        return payloads
