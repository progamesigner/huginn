import asyncio
from collections.abc import Callable, Sequence
from typing import override
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import (
    TURN_LEASE,
    Interruption,
    LocalOutcome,
    LocalRunsContract,
    RunClaim,
    RunOrigin,
    RunSteer,
)
from app.features.interactions.contracts import InteractionServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .repositories import RunRepository
from .repositories.repository import defer_flush
from .services import Signals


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
    ) -> RunClaim:
        if session is not None:
            return await RunRepository(session, self.guid).start_local(
                origin,
                prompt,
                creator=f'{source}:{origin.channel}',
                timeout_s=timeout_s,
                lease=TURN_LEASE,
                clock=self.clock,
            )
        async with self.database.transaction() as transaction:
            return await RunRepository(transaction, self.guid).start_local(
                origin,
                prompt,
                creator=f'{source}:{origin.channel}',
                timeout_s=timeout_s,
                lease=TURN_LEASE,
                clock=self.clock,
            )

    @override
    async def take_steers(self, claim: RunClaim) -> Sequence[RunSteer]:
        async with self.database.transaction() as session:
            return await RunRepository(session, self.guid).take_steers(
                claim,
                self.clock.now(),
            )

    @override
    async def cancelled(self, run: UUID) -> bool:
        async with self.database.session() as session:
            return await RunRepository(session, self.guid).status(run) == 'cancelled'

    @override
    async def prevent_replay(self, claim: RunClaim) -> None:
        async with self.database.transaction() as session:
            await RunRepository(session, self.guid).prevent_replay(claim)

    @override
    async def hold(self, claim: RunClaim, *, durable: bool = False) -> bool:
        async with self.database.transaction() as session:
            if not durable:
                await defer_flush(session)
            return await RunRepository(session, self.guid).hold_local(
                claim,
                TURN_LEASE,
                self.clock,
            )

    @override
    def stopping(self) -> asyncio.Event:
        return self.signals.cancelled.current()

    @override
    async def finish(
        self,
        claim: RunClaim,
        outcome: LocalOutcome,
        error: str | None = None,
    ) -> None:
        async with self.database.transaction() as session:
            await RunRepository(
                session,
                self.guid,
                self.interactions(),
            ).finish_local(
                claim,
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
