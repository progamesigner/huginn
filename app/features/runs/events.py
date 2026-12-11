from datetime import timedelta
from uuid import UUID

from lib.redis import RedisContract

_PREFIX = 'huginn:attempt'
# NOTE: outlives any attempt's deadline, so a late resend is still recognized
_TTL = timedelta(days=2)


class EventSequence:
    """The highest event number each attempt has delivered, so a resend is dropped."""

    redis: RedisContract

    def __init__(self, redis: RedisContract) -> None:
        self.redis = redis

    async def last(self, attempt: UUID) -> int:
        async with self.redis.connect() as client:
            value = await client.get(f'{_PREFIX}:{attempt}:seq')
        return 0 if value is None else int(value)

    async def advance(self, attempt: UUID, seq: int) -> None:
        async with self.redis.connect() as client:
            await client.set(
                f'{_PREFIX}:{attempt}:seq',
                str(seq).encode(),
                px=int(_TTL.total_seconds() * 1000),
            )
