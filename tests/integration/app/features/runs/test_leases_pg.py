"""A lease lasts its full time from the moment it is granted, however long that took."""

import asyncio
import random
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
)
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Literal, override
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.contracts.runs import (
    DELIVERY_LEASE,
    RUN_LEASE,
    TURN_LEASE,
    RunClaim,
    RunOrigin,
)
from app.core.config.registry import HuginnConfig
from app.features.runs.background import BackgroundWorker
from app.features.runs.config import RUNNERS
from app.features.runs.entities import RunSpec
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories import RunRepository
from app.features.runs.repositories.background import (
    BackgroundTurn,
    BackgroundTurnRepository,
)
from app.features.runs.services import RunService, Signals
from app.features.runs.sources.sqlalchemy import AgentRunAttemptRecord, AgentRunRecord
from app.features.tasks.sources.sqlalchemy import TaskRecord
from app.features.triggers.repositories.deliveries import (
    ClaimedDelivery,
    DeliveryRepository,
)
from app.features.triggers.services import TriggerWorker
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


async def _claims(
    outside: DatabaseManager,
    run: UUID,
    claim: Callable[
        [AsyncSession],
        Awaitable[BackgroundTurn | ClaimedDelivery | None],
    ],
) -> bool:
    """Whether the run is among those a worker takes until nothing is due."""
    while True:
        async with outside.transaction() as session:
            taken = await claim(session)
        if taken is None or taken.id == run:
            return taken is not None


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
        self.claimed = RunClaim(run=UUID(int=0), number=0)

    @property
    def origin(self) -> RunOrigin:
        return RunOrigin(agent='scout', actor='u', channel='leases', chat=self.chat)

    @property
    def id(self) -> UUID:
        return self.ids[-1]

    async def start(self) -> None:
        started = await self.runs.start(
            self.origin,
            'go',
            source='chat',
            timeout_s=600,
        )
        self.ids.append(started.run)
        self.claimed = started

    async def renew(self) -> bool:
        return await self.runs.hold(self.claimed)

    async def until(self) -> datetime:
        async with self.outside.session() as session:
            lease = await session.scalar(
                select(AgentRunRecord.not_before_at).where(
                    AgentRunRecord.id == self.id,
                ),
            )
        assert lease is not None
        return lease

    async def number(self) -> int | None:
        async with self.outside.session() as session:
            return await session.scalar(
                select(AgentRunRecord.claim).where(AgentRunRecord.id == self.id),
            )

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
        await self.free(0)

    async def free(self, tries: int) -> None:
        """Queue the run once more, as after `tries` failed tries."""
        now = self.clock.now()
        await self.put(status='queued', attempt_count=tries, not_before_at=now)

    async def hold_until(self, until: datetime) -> None:
        await self.put(not_before_at=until)

    async def claim(self) -> None:
        raise NotImplementedError

    async def lost(self, now: datetime) -> bool:
        """Whether another process, whose clock says `now`, takes the run from its worker."""
        async with self.outside.transaction() as session:
            await RunRepository(session, self.guid).sweep(now)
        async with self.outside.session() as session:
            run = await session.get(AgentRunRecord, self.id)
        return run is None or run.status != 'running'

    def answered(self, claims: Iterable[RunClaim]) -> None:
        """The one claim a worker made on the run; a second would hide what the first got."""
        [self.claimed] = [claim for claim in claims if claim.run == self.id]


class Scheduled(Work):
    lease = RUN_LEASE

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
        return BackgroundTurn(self.claimed, 'go', self.origin, abandoned=False)

    @override
    async def start(self) -> None:
        await super().start()
        await self.put(created_by='schedule:scout', not_before_at=self.clock.now())

    @override
    async def renew(self) -> bool:
        return not await self.worker._lost(self.turn)

    @override
    async def claim(self) -> None:
        worker, answer = self.worker, AsyncMock(return_value=None)
        with (
            patch.object(worker, '_answer', answer),
            patch.object(worker, '_end', AsyncMock()),
        ):
            await _all(worker.process)
        self.answered(call.args[0].claim for call in answer.await_args_list)

    @override
    async def lost(self, now: datetime) -> bool:
        return await _claims(
            self.outside,
            self.id,
            lambda session: BackgroundTurnRepository(session, self.guid).claim(
                now,
                self.lease,
            ),
        )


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
        # NOTE: after its last try a delivery fails instead of going to another worker
        await self.put(
            created_by='trigger:door',
            not_before_at=self.clock.now(),
            max_attempts=3,
        )

    @override
    async def renew(self) -> bool:
        place = 'scout', 'leases', self.chat, 'shared', 'go', None
        await self.worker._renew(
            ClaimedDelivery(self.claimed, 'door', self.id, *place, 1),
        )
        return True

    @override
    async def claim(self) -> None:
        worker, answer = self.worker, AsyncMock(return_value=None)
        with patch.object(worker, '_watched', answer):
            await _all(worker.process)
        self.answered(call.args[0].claim for call in answer.await_args_list)

    @override
    async def lost(self, now: datetime) -> bool:
        return await _claims(
            self.outside,
            self.id,
            lambda session: DeliveryRepository(session).claim_due(now, self.lease),
        )


class Lent(Work):
    """A run on a runner, whose lease belongs to the attempt."""

    lease = RUN_LEASE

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
    async def free(self, tries: int) -> None:
        async with self.outside.transaction() as session:
            # NOTE: attempts are numbered by the count of tries, which this takes back
            await session.execute(
                delete(AgentRunAttemptRecord).where(
                    AgentRunAttemptRecord.agent_run_id == self.id,
                ),
            )
        await super().free(tries)

    @override
    async def hold_until(self, until: datetime) -> None:
        async with self.outside.transaction() as session:
            await session.execute(
                update(AgentRunAttemptRecord)
                .where(AgentRunAttemptRecord.agent_run_id == self.id)
                .values(lease_until=until),
            )

    @override
    async def claim(self) -> None:
        executors = [f'{self.runner}/codex/main']
        claimed = await self.service.claim(self.runner, executors, 0)
        assert claimed is not None
        self.held.append((claimed.attempt.id, claimed.token))
        self.claimed = RunClaim(run=claimed.run.id, number=claimed.run.claim)

    @override
    async def renew(self) -> bool:
        lease = await self.service.renew(*self.held[-1])
        return not lease.cancelled

    @override
    async def until(self) -> datetime:
        async with self.outside.session() as session:
            lease = await session.scalar(
                select(AgentRunAttemptRecord.lease_until)
                .where(AgentRunAttemptRecord.agent_run_id == self.id)
                .order_by(AgentRunAttemptRecord.number.desc())
                .limit(1),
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
async def test_a_renewal_corrects_what_a_wrong_clock_wrote(
    databases: Databases,
    kind: type[Work],
    seed: int,
) -> None:
    chance = random.Random(seed)
    work = kind(*databases)
    await work.start()
    for _ in range(12):
        work.clock.advance(work.lease * chance.uniform(-20, 20))
        assert await work.renew()
        assert await work.until() == work.clock.now() + work.lease


@pytest.mark.parametrize('seed', range(6))
@pytest.mark.parametrize('kind', _KINDS)
async def test_a_wrong_clock_delays_the_next_worker_by_one_lease_at_most(
    databases: Databases,
    kind: type[Work],
    seed: int,
) -> None:
    chance = random.Random(seed)
    work = kind(*databases)
    await work.start()
    # NOTE: the last thing the dead worker did was to renew its lease by a wrong clock
    wrong = work.lease * chance.choice([chance.uniform(-2, 2), chance.uniform(-50, 50)])
    work.clock.advance(wrong)
    assert await work.renew()
    work.clock.advance(-wrong)
    looks = 0
    while not await work.lost(work.clock.now()):
        looks += 1
        assert looks <= 8, 'nobody took the run over within two leases'
        work.clock.advance(work.lease / 4)


@pytest.mark.parametrize('seed', range(4))
@pytest.mark.parametrize('kind', _KINDS)
async def test_a_live_worker_keeps_its_run_though_clocks_differ(
    databases: Databases,
    kind: type[Work],
    seed: int,
) -> None:
    chance = random.Random(seed)
    work = kind(*databases)
    await work.start()
    for _ in range(8):
        assert await work.renew()
        work.clock.advance(work.lease / 15)
        apart = work.lease * chance.uniform(-0.9, 0.9)
        assert not await work.lost(work.clock.now() + apart)


@pytest.mark.parametrize(
    ('kind', 'lease'),
    [
        (Scheduled, timedelta(seconds=90)),
        (Delivered, timedelta(minutes=5)),
        (Lent, timedelta(seconds=90)),
    ],
)
async def test_a_lease_that_v0_18_wrote_lasts_as_long_as_it_did_there(
    databases: Databases,
    kind: type[Work],
    lease: timedelta,
) -> None:
    work = kind(*databases)
    await work.start()
    now = work.clock.now()
    await work.hold_until(now + lease)
    for passed in (0, 0.5, 0.99):
        assert not await work.lost(now + lease * passed)
    assert await work.lost(now + lease * 1.01)


@pytest.mark.parametrize('kind', [Scheduled, Delivered])
async def test_a_queued_run_waits_for_its_time_however_far_that_is(
    databases: Databases,
    kind: type[Work],
) -> None:
    work = kind(*databases)
    await work.start()
    now, wait = work.clock.now(), timedelta(days=7)
    await work.queue()
    await work.put(not_before_at=now + wait)
    for passed in (0, 0.01, 0.5, 0.999):
        assert not await work.lost(now + wait * passed)
    assert await work.lost(now + wait)


async def test_a_runner_that_asks_for_a_week_is_not_sent_the_run_early(
    databases: Databases,
) -> None:
    work, week = Lent(*databases), timedelta(days=7)
    await work.start()
    await work.put(max_attempts=2, expires_at=None)
    now, executors = work.clock.now(), [f'{work.runner}/codex/main']
    await work.service.report(*work.held[-1], 'failed', error='busy', retry_after=week)
    for passed in (0, 0.01, 0.5, 0.999):
        work.clock.instant = now + week * passed
        await work.service.sweep()
        assert await work.service.claim(work.runner, executors, 0) is None
    work.clock.instant = now + week
    await work.claim()


@pytest.mark.parametrize('seed', range(8))
@pytest.mark.parametrize('kind', _KINDS[1:])
async def test_no_number_names_two_claims_on_a_run(
    databases: Databases,
    kind: type[Work],
    seed: int,
) -> None:
    chance = random.Random(seed)
    work = kind(*databases)
    await work.start()
    await work.put(max_attempts=99)
    numbers = [await work.number() or 0]
    for _ in range(12):
        # NOTE: a retry takes the count of tries back, and a saved answer sets it to zero
        tries = chance.choice([0, 1, 2])
        if chance.random() < 0.5:
            await work.free(tries)
            before = await work.number()
            await work.claim()
            assert work.claimed.number == await work.number()
        else:
            running = chance.random() < 0.5
            await work.put(status='running' if running else 'queued', attempt_count=0)
            before = await work.number()
            # NOTE: how v0.18 takes a run, whether queued or left by its worker
            await work.put(
                status='running',
                attempt_count=AgentRunRecord.attempt_count + 1,
            )
        assert before == numbers[-1]
        numbers.append(await work.number() or 0)
    assert numbers == sorted(set(numbers))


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
    # NOTE: the first worker of a new run holds 2, so nobody claimed this one twice
    assert await work.number() == 2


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


async def test_a_clock_step_back_does_not_hide_a_crash(databases: Databases) -> None:
    work = Work(*databases)
    await work.start()
    work.clock.advance(-work.lease)
    assert await work.renew()
    work.clock.advance(work.lease)
    assert await work.lost(work.clock.now() + 2 * work.lease)


async def test_a_delegated_turn_cannot_renew_after_takeover(
    databases: Databases,
) -> None:
    parent, child = Work(*databases), Lent(*databases)
    await parent.start()
    await child.start()
    await child.put(
        kind='turn',
        parent_run_id=parent.id,
        parent_claim=parent.claimed.number,
    )
    assert await child.renew()
    await parent.put(attempt_count=2)
    assert await parent.number() != parent.claimed.number
    before = await child.until()
    child.clock.advance(timedelta(seconds=10))
    held = await child.renew()
    assert await child.until() == before
    assert not held


@pytest.mark.parametrize('status', ['succeeded', 'failed'])
@pytest.mark.parametrize('delegated', [True, False])
async def test_only_a_delegated_turn_stops_when_its_parent_is_deleted(
    databases: Databases,
    delegated: bool,
    status: Literal['succeeded', 'failed'],
) -> None:
    parent, child = Work(*databases), Lent(*databases)
    await parent.start()
    await child.start()
    await child.put(
        kind='turn' if delegated else 'work',
        max_attempts=1,
        parent_run_id=parent.id,
        parent_claim=parent.claimed.number if delegated else None,
    )
    async with child.outside.transaction() as session:
        await session.execute(
            delete(AgentRunRecord).where(AgentRunRecord.id == parent.id),
        )
    assert await child.renew() is not delegated
    async with child.outside.transaction() as session:
        result = await RunRepository(session, child.guid).report(
            *child.held[-1],
            status,
            child.clock.now(),
        )
    assert result is not None
    assert result[0].run == ('cancelled' if delegated else status)
