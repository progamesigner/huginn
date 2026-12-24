"""A lease lasts its full time from the moment it is granted, however long that took."""

import asyncio
import random
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import override
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.features.runs.background import BackgroundWorker
from app.features.runs.config import RUNNERS
from app.features.runs.entities import RunSpec
from app.features.runs.locals import TURN_LEASE, LocalRuns
from app.features.runs.repositories import RunRepository
from app.features.runs.repositories.background import BackgroundTurn
from app.features.runs.services import LEASE, RunService, Signals
from app.features.runs.sources.sqlalchemy import AgentRunAttemptRecord, AgentRunRecord
from app.features.tasks.sources.sqlalchemy import TaskRecord
from app.features.triggers.repositories.deliveries import ClaimedDelivery
from app.features.triggers.services import DELIVERY_LEASE, TriggerWorker
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

# NOTE: a run refers to its task, whose table must be known
_TABLES = (TaskRecord,)

_POOL = 'lib.database.manager.create_async_engine'


class Watched(DatabaseManager):
    """A database of one connection that tells when someone asks for it."""

    def __init__(self, url: str) -> None:
        super().__init__({None: url})
        self.asked = asyncio.Event()

    @asynccontextmanager
    @override
    async def session(self, alias: str | None = None) -> AsyncGenerator[AsyncSession]:
        async with super().session(alias) as session:
            self.asked.set()
            yield session


async def _all(process: Callable[[], Awaitable[bool]]) -> None:
    """Take every run that is due, as another test may have left one."""
    while await process():
        pass


class Work:
    """A run that a worker holds, seen by a clock that only the test moves."""

    lease = TURN_LEASE

    def __init__(self, database: Watched, outside: DatabaseManager) -> None:
        self.database, self.outside = database, outside
        self.guid, self.chat = GUIDManager(), uuid4().hex
        # NOTE: long ago, so that nothing else in the database is due by this clock
        start = datetime(2000, 1, 1, tzinfo=UTC)
        self.clock = FakeClock(start + timedelta(seconds=uuid4().int % 10**8))
        self.runs = LocalRuns(database, self.guid, self.clock)
        self.ids = list[UUID]()

    @property
    def origin(self) -> RunOrigin:
        return RunOrigin(agent='scout', actor='u', channel='leases', chat=self.chat)

    @property
    def id(self) -> UUID:
        return self.ids[-1]

    async def start(self) -> None:
        self.ids.append(
            await self.runs.start(self.origin, 'go', source='chat', timeout_s=600),
        )

    async def renew(self) -> bool:
        return await self.runs.hold(self.id)

    async def until(self) -> datetime:
        async with self.outside.session() as session:
            lease = await session.scalar(
                select(AgentRunRecord.not_before_at).where(
                    AgentRunRecord.id == self.id,
                ),
            )
        assert lease is not None
        return lease

    async def put(self, **values: object) -> None:
        async with self.outside.transaction() as session:
            await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == self.id)
                .values(**values),
            )

    async def lock(self, session: AsyncSession) -> None:
        await session.execute(
            select(AgentRunRecord.id)
            .where(AgentRunRecord.id == self.id)
            .with_for_update(),
        )

    async def queue(self) -> None:
        """Leave the run to a worker that has yet to claim it."""
        await self.put(status='queued', attempt_count=0, not_before_at=self.clock.now())

    async def claim(self) -> None:
        raise NotImplementedError


class Scheduled(Work):
    lease = LEASE

    @property
    def worker(self) -> BackgroundWorker:
        return BackgroundWorker(
            lambda: True,
            lambda: self.database,
            MagicMock(),
            MagicMock(),
            lambda: None,
            Signals(),
            self.guid,
            self.clock,
            make_logger(),
        )

    @property
    def turn(self) -> BackgroundTurn:
        return BackgroundTurn(self.id, 1, 'go', self.origin, abandoned=False)

    @override
    async def start(self) -> None:
        await super().start()
        await self.put(created_by='schedule:scout', not_before_at=self.clock.now())

    @override
    async def renew(self) -> bool:
        return not await self.worker._lost(self.turn)

    @override
    async def claim(self) -> None:
        worker = self.worker
        with (
            patch.object(worker, '_answer', AsyncMock(return_value=None)),
            patch.object(worker, '_end', AsyncMock()),
        ):
            await _all(worker.process)


class Delivered(Work):
    lease = DELIVERY_LEASE

    @property
    def worker(self) -> TriggerWorker:
        return TriggerWorker(
            lambda: True,
            lambda: self.database,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            self.clock,
            make_logger(),
        )

    @override
    async def start(self) -> None:
        await super().start()
        await self.put(created_by='trigger:door', not_before_at=self.clock.now())

    @override
    async def renew(self) -> bool:
        place = 'scout', 'leases', self.chat, 'shared', 'go', None
        await self.worker._renew(ClaimedDelivery(self.id, 'door', self.id, *place, 1))
        return True

    @override
    async def claim(self) -> None:
        worker = self.worker
        with patch.object(worker, '_watched', AsyncMock(return_value=None)):
            await _all(worker.process)


class Lent(Work):
    """A run on a runner, whose lease belongs to the attempt."""

    lease = LEASE

    def __init__(self, database: Watched, outside: DatabaseManager) -> None:
        super().__init__(database, outside)
        self.held = list[tuple[UUID, str]]()
        self.runner = f'r{uuid4().hex[:12]}'
        config = MagicMock(spec=HuginnConfig)
        config.section = lambda key: MagicMock(
            root={self.runner: MagicMock()} if key is RUNNERS else {},
        )
        cooldowns = MagicMock()
        cooldowns.cooled = AsyncMock(return_value=())
        self.service = RunService(
            database,
            self.guid,
            self.clock,
            config,
            None,
            make_logger(),
            Signals(),
            cooldowns,
            MagicMock(),
        )

    @override
    async def start(self) -> None:
        await self.queue()
        await self.claim()

    @override
    async def queue(self) -> None:
        async with self.outside.transaction() as session:
            run, _ = await RunRepository(session, self.guid).create(
                RunSpec(
                    kind='work',
                    executors=(f'{self.runner}/codex/main',),
                    payload={'prompt': 'go'},
                    timeout_s=86400,
                ),
                'agent:scout',
                None,
                self.clock.now(),
            )
        self.ids.append(run.id)

    @override
    async def claim(self) -> None:
        executors = [f'{self.runner}/codex/main']
        claimed = await self.service.claim(self.runner, executors, 0)
        assert claimed is not None
        self.held.append((claimed.attempt.id, claimed.token))

    @override
    async def renew(self) -> bool:
        lease = await self.service.renew(*self.held[-1])
        return not lease.cancelled

    @override
    async def until(self) -> datetime:
        async with self.outside.session() as session:
            lease = await session.scalar(
                select(AgentRunAttemptRecord.lease_until).where(
                    AgentRunAttemptRecord.agent_run_id == self.id,
                ),
            )
        assert lease is not None
        return lease

    @override
    async def lock(self, session: AsyncSession) -> None:
        await session.execute(
            select(AgentRunAttemptRecord.id)
            .where(AgentRunAttemptRecord.agent_run_id == self.id)
            .with_for_update(),
        )


@pytest.fixture
async def databases(
    database_url: str,
) -> AsyncIterator[tuple[Watched, DatabaseManager]]:
    single = partial(create_async_engine, pool_size=1, max_overflow=0)
    database, outside = Watched(database_url), DatabaseManager({None: database_url})
    with patch(_POOL, single):
        await database.ping()
    yield database, outside
    async with outside.transaction() as session:
        # NOTE: a worker of a later test would take over the turns whose lease is long over
        await session.execute(
            delete(AgentRunRecord).where(
                AgentRunRecord.created_at < datetime(2010, 1, 1, tzinfo=UTC),
            ),
        )
    await database.dispose()
    await outside.dispose()


type Databases = tuple[Watched, DatabaseManager]


async def _waits_for_a_lock(outside: DatabaseManager) -> None:
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
        ' AND datname = current_database()',
    )
    async with asyncio.timeout(20):
        while True:
            async with outside.session() as session:
                if await session.scalar(query):
                    return
            await asyncio.sleep(0.01)


async def _behind_a_lock[T](
    work: Work,
    act: Callable[[], Awaitable[T]],
    wait: timedelta,
) -> T:
    async with work.outside.transaction() as blocker:
        await work.lock(blocker)
        waiting = asyncio.ensure_future(act())
        await _waits_for_a_lock(work.outside)
        work.clock.advance(wait)
    return await waiting


async def _behind_a_full_pool[T](
    work: Work,
    act: Callable[[], Awaitable[T]],
    wait: timedelta,
) -> T:
    async with work.database.transaction() as only:
        await only.execute(text('SELECT 1'))
        work.database.asked.clear()
        waiting = asyncio.ensure_future(act())
        await asyncio.wait_for(work.database.asked.wait(), 20)
        await asyncio.sleep(0.05)
        assert not waiting.done()
        work.clock.advance(wait)
    return await waiting


_KINDS = [Work, Scheduled, Delivered, Lent]


@pytest.mark.parametrize('seed', range(3))
@pytest.mark.parametrize('delay', [_behind_a_lock, _behind_a_full_pool])
@pytest.mark.parametrize('kind', _KINDS)
async def test_a_renewal_that_had_to_wait_still_grants_a_whole_lease(
    databases: Databases,
    kind: type[Work],
    delay: Callable[..., Awaitable[bool]],
    seed: int,
) -> None:
    chance = random.Random(seed)
    work = kind(*databases)
    await work.start()
    for _ in range(3):
        wait = work.lease * chance.uniform(0, 3)
        assert await delay(work, work.renew, wait)
        assert await work.until() == work.clock.now() + work.lease


@pytest.mark.parametrize('seed', range(3))
@pytest.mark.parametrize('kind', _KINDS)
async def test_a_lease_never_moves_backwards(
    databases: Databases,
    kind: type[Work],
    seed: int,
) -> None:
    chance = random.Random(seed)
    work = kind(*databases)
    await work.start()
    for _ in range(12):
        before = await work.until()
        # NOTE: the clocks of two processes differ, and a renewal may come from either
        work.clock.advance(work.lease * chance.uniform(-1, 1))
        assert await work.renew()
        assert await work.until() == max(before, work.clock.now() + work.lease)


@pytest.mark.parametrize('kind', _KINDS[1:])
async def test_a_claim_that_waited_for_a_connection_grants_a_whole_lease(
    databases: Databases,
    kind: type[Work],
) -> None:
    work = kind(*databases)
    await work.start()
    await work.queue()
    await _behind_a_full_pool(work, work.claim, work.lease * 2)
    assert await work.until() == work.clock.now() + work.lease


async def test_a_turn_that_waited_for_its_chat_starts_with_a_whole_lease(
    databases: Databases,
) -> None:
    work = Work(*databases)
    await work.start()
    async with work.outside.transaction() as blocker:
        await blocker.execute(
            text('SELECT id FROM chat WHERE external_id = :chat FOR UPDATE'),
            {'chat': work.chat},
        )
        waiting = asyncio.ensure_future(work.start())
        await _waits_for_a_lock(work.outside)
        work.clock.advance(work.lease * 2)
    await waiting
    assert await work.until() == work.clock.now() + work.lease


async def test_a_worker_that_stops_gives_its_turn_up_at_once(
    databases: Databases,
) -> None:
    work = Scheduled(*databases)
    await work.start()
    assert await work.renew()
    turns = MagicMock()
    turns.answer = AsyncMock(side_effect=asyncio.CancelledError)
    worker = work.worker
    worker.turns = lambda: turns
    with pytest.raises(asyncio.CancelledError):
        await worker._answer(work.turn)
    assert await work.until() == work.clock.now()
