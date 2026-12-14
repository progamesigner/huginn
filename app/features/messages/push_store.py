import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import override
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import any_, delete, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.contracts.messages import PushRetentionContract
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .exceptions import IdempotencyInProgressError, MessageMutationBusyError
from .repositories import PushRepository
from .schemas import MutationResult, PushedMessage
from .sources.sqlalchemy import OwnedMessageRecord

RETENTION = timedelta(hours=24)


class PushStore(PushRetentionContract):
    database: Callable[[], DatabaseContract]
    guid: GUIDContract
    clock: ClockContract
    _owned_engine: AsyncEngine | None
    _owned_engine_lock: asyncio.Lock

    def __init__(
        self,
        database: Callable[[], DatabaseContract],
        guid: GUIDContract,
        clock: ClockContract,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock
        self._owned_engine = None
        self._owned_engine_lock = asyncio.Lock()

    async def reserve(
        self,
        api_key: str,
        key: str,
        fingerprint: str,
    ) -> PushedMessage | None:
        async with self.database().transaction() as session:
            receipt = await PushRepository(session).reserve(
                self.guid.generate(),
                api_key,
                key,
                fingerprint,
                self.clock.now(),
            )

            if receipt is not None and not isinstance(receipt, PushedMessage):
                raise RuntimeError('unexpected mutation receipt')
            return receipt

    async def reserve_mutation(
        self,
        api_key: str,
        key: str,
        fingerprint: str,
    ) -> MutationResult | None:
        async with self.database().transaction() as session:
            receipt = await PushRepository(session).reserve(
                self.guid.generate(),
                api_key,
                key,
                fingerprint,
                self.clock.now(),
            )
            if receipt is not None and not isinstance(receipt, MutationResult):
                raise RuntimeError('unexpected push receipt')
            return receipt

    async def finish(
        self,
        api_key: str,
        key: str,
        receipt: PushedMessage | MutationResult,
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
        async with self.database().transaction() as transaction:
            await PushRepository(transaction).finish(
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
            await session.execute(
                delete(OwnedMessageRecord).where(
                    OwnedMessageRecord.created_at
                    < self.clock.now() - timedelta(days=30),
                ),
            )

    async def own(
        self,
        client: str,
        receipt: PushedMessage,
        content: dict[str, JsonValue],
        interaction: UUID | None = None,
    ) -> None:
        async with self.database().transaction() as session:
            session.add(
                OwnedMessageRecord(
                    id=receipt.anchor_id,
                    created_at=self.clock.now(),
                    api_key=client,
                    channel=receipt.channel,
                    chat=receipt.chat,
                    external_message_id=receipt.external_message_id,
                    interaction_id=interaction,
                    interaction_ids=[interaction] if interaction else [],
                    content=content,
                    deleted=False,
                    closed_label=None,
                ),
            )

    @asynccontextmanager
    async def owned(
        self,
        client: str,
        identifier: UUID,
        *,
        interaction: bool = False,
    ) -> AsyncGenerator[OwnedMessageRecord | None]:
        # Keep ownership locks out of the pool used by nested interaction transactions.
        async with self._owned_engine_lock:
            if self._owned_engine is None:
                database = self.database()
                if isinstance(database, DatabaseManager):
                    url = database.urls[None]
                else:
                    async with database.session() as source:
                        url = source.get_bind().engine.url
                self._owned_engine = create_async_engine(
                    url,
                    pool_size=4,
                    max_overflow=0,
                    pool_timeout=10,
                )
        async with (
            AsyncSession(self._owned_engine, expire_on_commit=False) as session,
            session.begin(),
        ):
            try:
                await session.connection()
            except PoolTimeoutError as error:
                raise MessageMutationBusyError(
                    'Message mutation capacity is busy; retry later',
                    headers={'Retry-After': '1'},
                ) from error
            try:
                record = await session.scalar(
                    select(OwnedMessageRecord)
                    .where(
                        OwnedMessageRecord.api_key == client,
                        (
                            any_(OwnedMessageRecord.interaction_ids) == identifier
                            if interaction
                            else OwnedMessageRecord.id == identifier
                        ),
                    )
                    .with_for_update(nowait=True),
                )
            except DBAPIError as error:
                if getattr(error.orig, 'sqlstate', None) == '55P03':
                    raise IdempotencyInProgressError(
                        'A mutation of this message is still pending',
                    ) from error
                raise
            yield record

    async def dispose(self) -> None:
        if self._owned_engine is not None:
            await self._owned_engine.dispose()
            self._owned_engine = None
