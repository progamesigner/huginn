import asyncio
from collections.abc import Callable, Sequence
from contextlib import suppress

from app.contracts.runs import STOPPED, QueuedTurn, TurnSource
from app.core.config.exceptions import ConfigError
from app.core.watching import stop_when
from app.features.interactions.contracts import InteractionServiceContract
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .contracts import RunServiceContract
from .entities import ADMIN, Run
from .exceptions import RunConflictError, RunNotFoundError
from .repositories.background import TurnRepository
from .repositories.repository import defer_flush
from .services import POLL, Signals

# NOTE: how many turns one process answers beside its chats
BESIDE = 4
TOPICS = 32
WATCH = 2.0


class TurnWorker:
    """Dispatch queued turns with separate capacity for chats and work beside them."""

    def __init__(
        self,
        sources: Sequence[TurnSource],
        database: Callable[[], DatabaseContract],
        runs: Callable[[], RunServiceContract],
        interactions: Callable[[], InteractionServiceContract | None],
        signals: Signals,
        guid: GUIDContract,
        clock: ClockContract,
        logger: Logger,
        *,
        watch: float = WATCH,
    ) -> None:
        self.sources = {item.prefix: item for item in sources}
        self.database = database
        self.runs = runs
        self.interactions = interactions
        self.signals = signals
        self.guid = guid
        self.clock = clock
        self.logger = logger
        self.watch = watch
        self.tasks = list[asyncio.Task[None]]()

    async def start(self) -> None:
        enabled = []
        for source in self.sources.values():
            with suppress(ConfigError):
                if source.enabled():
                    enabled.append(source.prefix)
        if enabled:
            self.tasks = [
                asyncio.create_task(self._work(topic, limit, tuple(enabled)))
                for topic, limit in ((True, TOPICS), (False, BESIDE))
            ]

    async def dispose(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []

    async def _work(self, topic: bool, limit: int, sources: tuple[str, ...]) -> None:
        # One waiter per pool avoids waking 36 database clients for a single insert.
        active = set[asyncio.Task[None]]()
        try:
            while True:
                if len(active) >= limit:
                    await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                woken = self.signals.queued.current()
                try:
                    turn = await self._claim(topic, sources)
                    if turn is not None:
                        task = asyncio.create_task(self._process(turn))
                        active.add(task)
                        task.add_done_callback(active.discard)
                        continue
                except Exception as failure:
                    self.logger.warning(
                        'Turn claim failed',
                        exc_info=(
                            RuntimeError,
                            RuntimeError(type(failure).__name__),
                            None,
                        ),
                    )
                with suppress(TimeoutError):
                    await asyncio.wait_for(woken.wait(), POLL)
                # NOTE: once per wake, or a run of webhooks would delay every turn that waits
                await self.signals.accepted()
        finally:
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)

    async def _process(self, turn: QueuedTurn) -> None:
        try:
            await self._end(turn, await self._answer(turn))
        except Exception as failure:
            self.logger.warning(
                'Could not settle turn %s',
                turn.claim.run,
                exc_info=(RuntimeError, RuntimeError(type(failure).__name__), None),
            )

    async def _claim(
        self,
        topic: bool | None,
        sources: tuple[str, ...],
    ) -> QueuedTurn | None:
        async with self.database().transaction() as session:
            await session.connection()
            turn = await TurnRepository(session, self.guid).claim(
                self.clock.now(),
                topic=topic,
                sources=sources,
            )
            # NOTE: a takeover may have stopped runner work, so it waits for the disk
            if (
                turn is not None
                and not (turn.abandoned or turn.failures)
                and self.sources[turn.source].deferred(turn)
            ):
                await defer_flush(session)
            return turn

    async def process(self, *, topic: bool | None = None) -> bool:
        """Take one turn as far as it goes; False when none waits."""
        turn = await self._claim(topic, tuple(self.sources))
        if turn is None:
            return False
        await self._end(turn, await self._answer(turn))
        return True

    async def _answer(self, turn: QueuedTurn) -> str | None:
        """What went wrong, or None once the answer is saved or the turn was stopped."""
        self.logger.info(
            'Turn %s waited %.3f s',
            turn.claim.run,
            turn.waited.total_seconds(),
        )
        if turn.blocked:
            return STOPPED
        if turn.saved is not None and turn.source != 'trigger:':
            return None
        answering = asyncio.create_task(self.sources[turn.source].answer(turn))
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
            except Exception as failure:
                self.logger.warning(
                    'Could not hand over turn %s',
                    turn.claim.run,
                    exc_info=(RuntimeError, RuntimeError(type(failure).__name__), None),
                )
            raise
        except Exception as failure:
            self.logger.warning(
                'Turn %s failed',
                turn.claim.run,
                exc_info=(RuntimeError, RuntimeError(type(failure).__name__), None),
            )
            return type(failure).__name__
        return None

    async def _lost(self, turn: QueuedTurn) -> bool:
        async with self.database().transaction() as session:
            await defer_flush(session)
            return not await TurnRepository(session, self.guid).hold(
                turn,
                turn.lease,
                self.clock,
            )

    async def _hand_over(self, turn: QueuedTurn) -> None:
        async with self.database().transaction() as session:
            await TurnRepository(session, self.guid).hand_over(
                turn,
                self.clock.now(),
            )

    async def _end(self, turn: QueuedTurn, error: str | None) -> None:
        async with self.database().transaction() as session:
            left = await TurnRepository(
                session,
                self.guid,
                self.interactions(),
            ).end(turn, error, self.clock.now())
            # A failure notice can go out as soon as this transaction commits.
            stopped = list[Run]()
            for run in left:
                with suppress(RunConflictError, RunNotFoundError):
                    stopped.append(await self.runs().stop(session, ADMIN, run))
        for child in stopped:
            await self.runs().stopped(child)
