import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import override

from sqlalchemy.ext.asyncio import AsyncSession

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
        *,
        session: AsyncSession | None = None,
    ) -> PushedMessage | None:
        if session is not None:
            receipt = await PushRepository(session).reserve(
                self.guid.generate(),
                api_key,
                key,
                fingerprint,
                self.clock.now(),
            )
            if receipt is not None and not isinstance(receipt, PushedMessage):
                raise RuntimeError('unexpected interaction receipt')
            return receipt
        async with asyncio.timeout(10), self.database().transaction() as transaction:
            receipt = await PushRepository(transaction).reserve(
                self.guid.generate(),
                api_key,
                key,
                fingerprint,
                self.clock.now(),
            )

            if receipt is not None and not isinstance(receipt, PushedMessage):
                raise RuntimeError('unexpected interaction receipt')
            return receipt

    async def finish(
        self,
        api_key: str,
        key: str,
        receipt: PushedMessage,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        if session is not None:
            await PushRepository(session).finish(
                api_key,
                key,
                receipt,
                self.clock.now(),
            )
            return
        async with asyncio.timeout(10), self.database().transaction() as transaction:
            await PushRepository(transaction).finish(
                api_key,
                key,
                receipt,
                self.clock.now(),
            )

    async def forget(self, api_key: str, key: str) -> None:
        async with asyncio.timeout(10), self.database().transaction() as session:
            await PushRepository(session).forget(api_key, key)

    @override
    async def sweep(self) -> None:
        async with asyncio.timeout(10), self.database().transaction() as session:
            await PushRepository(session).prune(self.clock.now() - RETENTION)
