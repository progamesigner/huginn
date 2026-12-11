from collections.abc import Collection
from datetime import datetime, timedelta

from lib.redis import RedisContract
from lib.temporal import from_epoch, to_epoch

_PREFIX = 'huginn:executor:cooldown'
# NOTE: the stored instant decides; the TTL only clears the key some time after it
_SLACK = timedelta(minutes=1)


def _key(executor: str) -> str:
    return f'{_PREFIX}:{executor}'


class ExecutorCooldowns:
    """Executors whose subscription refused work recently, and until when."""

    redis: RedisContract

    def __init__(self, redis: RedisContract) -> None:
        self.redis = redis

    async def cool(self, executor: str, until: datetime, now: datetime) -> None:
        key = _key(executor)
        async with self.redis.connect() as client:
            current = await client.get(key)
            # NOTE: a shorter report never cuts short a longer cooldown
            if current is not None and int(current) >= to_epoch(until, unit='ms'):
                return
            await client.set(
                key,
                str(to_epoch(until, unit='ms')).encode(),
                px=to_epoch(until, unit='ms') - to_epoch(now - _SLACK, unit='ms'),
            )

    async def cooled(
        self,
        executors: Collection[str],
        now: datetime,
    ) -> dict[str, datetime]:
        if not executors:
            return {}
        names = sorted(executors)
        async with self.redis.connect() as client:
            values = await client.mget([_key(name) for name in names])
        found = {
            name: from_epoch(int(value), unit='ms')
            for name, value in zip(names, values, strict=True)
            if value is not None
        }
        return {name: until for name, until in found.items() if until > now}
