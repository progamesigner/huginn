import asyncio
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta

from app.contracts.runs import STOPPED, ScheduledTurnContract
from app.core.config.exceptions import ConfigError
from app.core.watching import stop_when
from app.features.interactions.contracts import InteractionServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import RunServiceContract
from .entities import ADMIN
from .exceptions import RunConflictError, RunNotFoundError
from .repositories.background import BackgroundTurn, BackgroundTurnRepository
from .services import LEASE, POLL, Signals

# NOTE: how many turns one process answers beside its chats
WORKERS = 4
WATCH = 2.0


class BackgroundWorker:
    """Answers the turns schedules queued, without holding the chat they belong to."""

    def __init__(
        self,
        enabled: Callable[[], bool],
        database: Callable[[], DatabaseContract],
        turns: Callable[[], ScheduledTurnContract],
        runs: Callable[[], RunServiceContract],
        interactions: Callable[[], InteractionServiceContract | None],
        signals: Signals,
        guid: GUIDContract,
        clock: ClockContract,
        logger: Logger,
        *,
        lease: timedelta = LEASE,
        watch: float = WATCH,
    ) -> None:
        self.enabled = enabled
        self.database = database
        self.turns = turns
        self.runs = runs
        self.interactions = interactions
        self.signals = signals
        self.guid = guid
        self.clock = clock
        self.logger = logger
        self.lease = lease
        self.watch = watch
        self.tasks = list[asyncio.Task[None]]()

    async def start(self) -> None:
        try:
            enabled = self.enabled()
        except ConfigError:
            enabled = False
        if enabled:
            self.tasks = [asyncio.create_task(self._work()) for _ in range(WORKERS)]

    async def dispose(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []

    async def _work(self) -> None:
        while True:
            # NOTE: taken before the query, so a NOTIFY during it is not lost
            woken = self.signals.queued.current()
            try:
                if await self.process():
                    continue
            except Exception:
                self.logger.exception('Could not process a background turn')
            with suppress(TimeoutError):
                await asyncio.wait_for(woken.wait(), POLL)

    async def process(self) -> bool:
        """Take one turn as far as it goes; False when none waits."""
        async with self.database().transaction() as session:
            # NOTE: connects first, so that waiting for it takes nothing off the lease
            await session.connection()
            turn = await BackgroundTurnRepository(session, self.guid).claim(
                self.clock.now(),
                self.lease,
            )
        if turn is None:
            return False
        error = STOPPED if turn.abandoned else await self._answer(turn)
        await self._end(turn, error)
        return True

    async def _answer(self, turn: BackgroundTurn) -> str | None:
        """What went wrong, or None once the answer is saved or the turn was stopped."""
        answering = asyncio.create_task(
            self.turns().answer(turn.id, turn.attempt, turn.prompt, turn.origin),
        )
        try:
            stopped = await stop_when(
                answering,
                lambda: self._lost(turn),
                self.watch,
                logger=self.logger,
                woken=self.signals.cancelled.current,
            )
            if not stopped:
                answering.result()
        except asyncio.CancelledError:
            # NOTE: Huginn is stopping; another worker may settle the turn at once
            try:
                await asyncio.shield(self._hand_over(turn))
            except Exception:
                self.logger.exception('Could not hand over turn %s', turn.id)
            raise
        except Exception as failure:
            self.logger.exception('Background turn %s failed', turn.id)
            return str(failure) or type(failure).__name__
        return None

    async def _lost(self, turn: BackgroundTurn) -> bool:
        async with self.database().transaction() as session:
            return not await BackgroundTurnRepository(session, self.guid).hold(
                turn,
                self.lease,
                self.clock,
            )

    async def _hand_over(self, turn: BackgroundTurn) -> None:
        async with self.database().transaction() as session:
            await BackgroundTurnRepository(session, self.guid).hand_over(
                turn,
                self.clock.now(),
            )

    async def _end(self, turn: BackgroundTurn, error: str | None) -> None:
        async with self.database().transaction() as session:
            left = await BackgroundTurnRepository(
                session,
                self.guid,
                self.interactions(),
            ).end(turn, error, self.clock.now())
        for run in left:
            with suppress(RunConflictError, RunNotFoundError):
                await self.runs().cancel(ADMIN, run)
