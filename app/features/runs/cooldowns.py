import json
from collections.abc import Collection
from datetime import datetime, timedelta

from app.contracts.runs import ExecutorTarget
from app.core.executors import executor_selection
from lib.redis import RedisContract
from lib.temporal import from_epoch, to_epoch

_PREFIX = 'huginn:executor:cooldown'
# NOTE: the stored instant decides; the TTL only clears the key some time after it
_SLACK = timedelta(minutes=1)


def _key(executor: str, model: str | None = None) -> str:
    if model is None:
        return f'{_PREFIX}:{executor}'
    return f'huginn:executor:model-cooldown:{json.dumps([executor, model])}'


class ExecutorCooldowns:
    """Executors whose subscription refused work recently, and until when."""

    redis: RedisContract

    def __init__(self, redis: RedisContract) -> None:
        self.redis = redis

    async def cool(
        self,
        executor: str,
        until: datetime,
        now: datetime,
        *,
        model: str | None = None,
    ) -> None:
        key = _key(executor, model)
        async with self.redis.connect() as client:
            current = await client.get(key)
            if current is not None and int(current) >= to_epoch(until, unit='ms'):
                return
            await client.set(
                key,
                str(to_epoch(until, unit='ms')).encode(),
                px=to_epoch(until, unit='ms') - to_epoch(now - _SLACK, unit='ms'),
            )

    async def cooled(
        self,
        executors: Collection[ExecutorTarget],
        now: datetime,
    ) -> dict[ExecutorTarget, datetime]:
        if not executors:
            return {}
        # An empty model key represents an unset model; explicit model names cannot be empty.
        targets = {value: executor_selection(value) for value in executors}
        keys = list(
            dict.fromkeys(
                _key(target.executor, model)
                for target in targets.values()
                for model in (None, target.model or '')
            ),
        )
        async with self.redis.connect() as client:
            values = await client.mget(keys)
        found = {
            key: from_epoch(int(value), unit='ms')
            for key, value in zip(keys, values, strict=True)
            if value is not None
        }
        cooled = {}
        for value, target in targets.items():
            until = max(
                (
                    found[key]
                    for model in (None, target.model or '')
                    if (key := _key(target.executor, model)) in found
                ),
                default=now,
            )
            if until > now:
                cooled[value] = until
        return cooled
