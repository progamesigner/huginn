import asyncio
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta

from structlog.stdlib import BoundLogger

from .contracts import RedisContract
from .exceptions import RedisError
from .scripts import EXTEND, RELEASE

_RENEWALS_PER_LEASE = 3


class RedisLock:
    alias: str | None
    key: str
    logger: BoundLogger
    redis: RedisContract
    token: bytes
    ttl: timedelta

    def __init__(
        self,
        redis: RedisContract,
        key: str,
        *,
        ttl: timedelta,
        logger: BoundLogger,
        alias: str | None = None,
    ) -> None:
        if ttl <= timedelta(0):
            raise RedisError('lock ttl must be positive')

        self.alias = alias
        self.key = key
        self.logger = logger
        self.redis = redis
        self.token = secrets.token_bytes(16)
        self.ttl = ttl

    async def acquire(self) -> bool:
        async with self.redis.connect(self.alias) as client:
            held = await client.set(self.key, self.token, nx=True, px=self.lease())
            return bool(held)

    async def extend(self) -> bool:
        async with self.redis.connect(self.alias) as client:
            script = client.register_script(EXTEND)
            extended = await script(keys=[self.key], args=[self.token, self.lease()])
            return bool(extended)

    def lease(self) -> int:
        return max(round(self.ttl / timedelta(milliseconds=1)), 1)

    @asynccontextmanager
    async def renew(self) -> AsyncGenerator[None]:
        watcher = asyncio.create_task(self._watch())
        try:
            yield
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def release(self) -> bool:
        async with self.redis.connect(self.alias) as client:
            script = client.register_script(RELEASE)
            released = await script(keys=[self.key], args=[self.token])
            return bool(released)

    async def _watch(self) -> None:
        interval = self.ttl.total_seconds() / _RENEWALS_PER_LEASE
        while True:
            await asyncio.sleep(interval)
            try:
                held = await self.extend()
            except Exception:
                # NOTE: the lease outlives one failed renewal, so the next may still save it
                self.logger.exception('Could not renew redis lock %s', self.key)
                continue
            if not held:
                self.logger.warning(
                    'Lost redis lock %s before its lease renewed',
                    self.key,
                )
                return
