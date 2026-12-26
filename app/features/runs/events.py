from datetime import timedelta
from uuid import UUID

from app.contracts.runs import RunCheckpoint
from lib.redis import RedisContract

_PREFIX = 'huginn:attempt'
# NOTE: outlives any attempt's deadline, so a late resend is still recognized
_TTL = timedelta(days=2)


def _key(attempt: UUID) -> str:
    return f'{_PREFIX}:{attempt}:seq'


class EventSequence:
    """The highest event number each attempt has delivered, so a resend is dropped."""

    redis: RedisContract

    def __init__(self, redis: RedisContract) -> None:
        self.redis = redis

    def checkpoint(self, attempt: UUID, seq: int) -> RunCheckpoint:
        return RunCheckpoint(
            key=_key(attempt),
            sequence=seq,
            ttl_ms=int(_TTL.total_seconds() * 1000),
        )

    async def last(self, attempt: UUID) -> int:
        async with self.redis.connect() as client:
            value = await client.get(_key(attempt))
        return 0 if value is None else int(value)

    async def advance(self, attempt: UUID, seq: int) -> None:
        checkpoint = self.checkpoint(attempt, seq)
        async with self.redis.connect() as client:
            await client.set(checkpoint.key, str(seq).encode(), px=checkpoint.ttl_ms)
