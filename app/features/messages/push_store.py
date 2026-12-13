from collections.abc import Callable
from datetime import timedelta
from typing import override

from app.contracts.messages import PushRetentionContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .repositories import PushRepository
from .schemas import PushedMessage

RETENTION = timedelta(hours=24)


class PushStore(PushRetentionContract):
    database: Callable[[], DatabaseContract]
    guid: GUIDContract
    clock: ClockContract

    def __init__(
        self,
        database: Callable[[], DatabaseContract],
        guid: GUIDContract,
        clock: ClockContract,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock

    async def reserve(
        self,
        api_key: str,
        key: str,
        fingerprint: str,
    ) -> PushedMessage | None:
        async with self.database().transaction() as session:
            return await PushRepository(session).reserve(
                self.guid.generate(),
                api_key,
                key,
                fingerprint,
                self.clock.now(),
            )

    async def finish(self, api_key: str, key: str, receipt: PushedMessage) -> None:
        async with self.database().transaction() as session:
            await PushRepository(session).finish(
                api_key,
                key,
                receipt,
                self.clock.now(),
            )

    async def forget(self, api_key: str, key: str) -> None:
        async with self.database().transaction() as session:
            await PushRepository(session).forget(api_key, key)

    @override
    async def sweep(self) -> None:
        async with self.database().transaction() as session:
            await PushRepository(session).prune(self.clock.now() - RETENTION)
