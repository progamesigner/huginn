import asyncio
from collections.abc import Sequence
from unittest.mock import AsyncMock, MagicMock

from lib.redis import RedisContract


class FakeScript:
    client: FakeClient
    script: str

    def __init__(self, client: FakeClient, script: str) -> None:
        self.client = client
        self.script = script

    async def __call__(
        self,
        keys: Sequence[str] | None = None,
        args: Sequence[object] | None = None,
    ) -> object:
        async with self.client.recorded:
            self.client.evaluated.append(
                (self.script, tuple(keys or ()), tuple(args or ())),
            )
            self.client.recorded.notify_all()
        outcome = self.client.outcomes.pop(0) if self.client.outcomes else 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeClient:
    evaluated: list[tuple[str, tuple[str, ...], tuple[object, ...]]]
    outcomes: list[object]
    recorded: asyncio.Condition
    writes: list[tuple[str, bytes, bool, int | None]]

    def __init__(self, outcomes: Sequence[object] = ()) -> None:
        self.evaluated = []
        self.outcomes = list(outcomes)
        self.recorded = asyncio.Condition()
        self.writes = []

    async def reached(self, count: int) -> None:
        async with asyncio.timeout(10), self.recorded:
            await self.recorded.wait_for(lambda: len(self.evaluated) >= count)

    async def set(
        self,
        key: str,
        value: bytes,
        *,
        nx: bool = False,
        px: int | None = None,
        ex: int | None = None,
        get: bool = False,
    ) -> bool | None:
        self.writes.append((key, value, nx, px))
        return None if get else True

    async def hdel(self, key: str, *fields: str) -> int:
        return len(fields)

    async def get(self, key: str) -> bytes | None:
        return None

    async def mget(self, keys: Sequence[str]) -> list[bytes | None]:
        return [None] * len(keys)

    def register_script(self, script: str) -> FakeScript:
        return FakeScript(self, script)


def make_redis(client: FakeClient) -> MagicMock:
    connection = MagicMock()
    connection.__aenter__ = AsyncMock(return_value=client)
    connection.__aexit__ = AsyncMock(return_value=False)

    redis = MagicMock(spec=RedisContract)
    redis.connect.return_value = connection
    return redis
