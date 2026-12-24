import asyncio
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import override
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import (
    Interruption,
    LocalOutcome,
    LocalRunsContract,
    RunOrigin,
    RunSteer,
)
from app.features.interactions.contracts import InteractionServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .repositories import RunRepository
from .services import Signals

# NOTE: a live process renews it every 2 s, so a chat waits this long only for a dead one
TURN_LEASE = timedelta(seconds=30)


class LocalRuns(LocalRunsContract):
    database: DatabaseContract
    guid: GUIDContract
    clock: ClockContract

    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        interactions: Callable[[], InteractionServiceContract | None] = lambda: None,
        signals: Signals | None = None,
    ) -> None:
        self.signals = signals or Signals()
        self.interactions = interactions
        self.database = database
        self.guid = guid
        self.clock = clock

    @override
    async def start(
        self,
        origin: RunOrigin,
        prompt: str,
        *,
        source: str,
        timeout_s: int,
        session: AsyncSession | None = None,
    ) -> UUID:
        if session is not None:
            return await RunRepository(session, self.guid).start_local(
                origin,
                prompt,
                creator=f'{source}:{origin.channel}',
                timeout_s=timeout_s,
                lease=TURN_LEASE,
                now=self.clock.now(),
            )
        async with self.database.transaction() as transaction:
            return await RunRepository(transaction, self.guid).start_local(
                origin,
                prompt,
                creator=f'{source}:{origin.channel}',
                timeout_s=timeout_s,
                lease=TURN_LEASE,
                now=self.clock.now(),
            )

    @override
    async def take_steers(self, run: UUID) -> Sequence[RunSteer]:
        async with self.database.transaction() as session:
            return await RunRepository(session, self.guid).take_steers(
                run,
                self.clock.now(),
            )

    @override
    async def cancelled(self, run: UUID) -> bool:
        async with self.database.session() as session:
            return await RunRepository(session, self.guid).status(run) == 'cancelled'

    @override
    async def hold(self, run: UUID) -> bool:
        now = self.clock.now()
        async with self.database.transaction() as session:
            return await RunRepository(session, self.guid).hold_local(
                run,
                now + TURN_LEASE,
                now,
            )

    @override
    def stopping(self) -> asyncio.Event:
        return self.signals.cancelled.current()

    @override
    async def finish(
        self,
        run: UUID,
        outcome: LocalOutcome,
        error: str | None = None,
    ) -> None:
        async with self.database.transaction() as session:
            await RunRepository(
                session,
                self.guid,
                self.interactions(),
            ).finish_local(
                run,
                outcome,
                error,
                self.clock.now(),
            )

    @override
    async def interrupted(
        self,
        channel: str,
        chat: str,
        message: str,
        interaction: UUID | None = None,
    ) -> Interruption:
        async with self.database.transaction() as session:
            return await RunRepository(
                session,
                self.guid,
                self.interactions(),
            ).interrupted(
                channel,
                chat,
                message,
                interaction,
                self.clock.now(),
            )
