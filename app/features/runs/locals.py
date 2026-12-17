from collections.abc import Sequence
from typing import override
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import LocalOutcome, LocalRunsContract, RunOrigin, RunSteer
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .repositories import RunRepository


class LocalRuns(LocalRunsContract):
    database: DatabaseContract
    guid: GUIDContract
    clock: ClockContract

    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
    ) -> None:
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
                now=self.clock.now(),
            )
        async with self.database.transaction() as transaction:
            return await RunRepository(transaction, self.guid).start_local(
                origin,
                prompt,
                creator=f'{source}:{origin.channel}',
                timeout_s=timeout_s,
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
    async def finish(
        self,
        run: UUID,
        outcome: LocalOutcome,
        error: str | None = None,
    ) -> None:
        async with self.database.transaction() as session:
            await RunRepository(session, self.guid).finish_local(
                run,
                outcome,
                error,
                self.clock.now(),
            )
