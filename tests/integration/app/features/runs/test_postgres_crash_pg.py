"""What a PostgreSQL that is killed and started again still knows of a claim.

A claim may reach the disk after its transaction ends. The server here writes nothing on
its own for ten seconds, so a kill loses each commit that no synchronous one followed.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import override
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, InterfaceError

from app.contracts.channels import InboundMessage
from app.contracts.runs import (
    RUN_LEASE,
    TURN_LEASE,
    QueuedTurn,
    RunClaim,
    RunOrigin,
    TurnSource,
)
from app.core.exceptions import RunCancelledError
from app.features.agents.entities import (
    RoutingPolicy,
    TranscriptExecution,
    TurnPrompt,
    TurnRequest,
)
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.runs.background import TurnWorker
from app.features.runs.entities import RunSpec
from app.features.runs.inputs import TurnInputs
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories import RunRepository
from app.features.runs.services import Signals
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TurnInputRecord
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from lib.llm import CompletionChunk, CompletionRequest
from lib.temporal import ClockManager
from tests.helpers.logging import make_logger
from tests.helpers.records import mapped_tables
from tests.integration.app.features.channels.telegram import (
    test_crash_recovery_pg as harness,
)
from tests.integration.app.features.conversations.test_transcript_store_pg import _store

pytestmark = pytest.mark.integration


class Server:
    """A PostgreSQL that keeps its promises about the disk, and can be killed."""

    def __init__(self) -> None:
        from testcontainers.postgres import PostgresContainer

        # NOTE: its files outlive the kill, unlike the memory the shared server uses
        self.container = PostgresContainer(
            'postgres:18',
            driver='asyncpg',
        ).with_command(
            '-c fsync=on -c synchronous_commit=on -c autovacuum=off '
            '-c wal_writer_delay=10s -c checkpoint_timeout=1h',
        )

    @property
    def url(self) -> str:
        return self.container.get_connection_url()

    async def crash(self) -> None:
        docker = self.container.get_wrapped_container()
        await asyncio.to_thread(docker.kill, 'SIGKILL')
        await asyncio.to_thread(docker.wait)
        await asyncio.to_thread(docker.start)
        for _ in range(300):
            if await self._answers():
                return
            await asyncio.sleep(0.1)
        raise TimeoutError('PostgreSQL did not come back')

    async def _answers(self) -> bool:
        database = DatabaseManager({None: self.url})
        try:
            async with database.session() as session:
                await session.execute(text('SELECT 1'))
                return True
        except OSError, DBAPIError, InterfaceError:
            return False
        finally:
            await database.dispose()


@pytest.fixture(scope='module')
def server() -> Iterator[Server]:
    try:
        from docker.errors import DockerException
    except ImportError:
        pytest.skip('add the testcontainers dev dependency')
    try:
        mapped_tables()
        server = Server()
        with server.container, pytest.MonkeyPatch.context() as patch:
            patch.setenv('HUGINN_DATABASE_URL', server.url)
            command.upgrade(Config(toml_file='pyproject.toml'), 'head')
            yield server
    except DockerException as error:
        pytest.skip(f'Docker unavailable; these tests kill their own server ({error})')


class Topic:
    """One chat, whose worker outlives the crash of the server."""

    def __init__(self, server: Server) -> None:
        self.server, self.name = server, f'crash{uuid4().hex[:10]}'
        self.guid, self.clock = GUIDManager(), ClockManager()
        self.database = DatabaseManager({None: server.url})

    async def crash(self) -> None:
        await self.database.dispose()
        await self.server.crash()
        self.database = DatabaseManager({None: self.server.url})

    @property
    def runs(self) -> LocalRuns:
        return LocalRuns(self.database, self.guid, self.clock)

    @property
    def worker(self) -> TurnWorker:
        source = TurnSource('telegram:', lambda: True, AsyncMock(), lambda _: True)
        return TurnWorker(
            [source],
            lambda: self.database,
            MagicMock(),
            lambda: None,
            Signals(),
            self.guid,
            self.clock,
            make_logger(),
        )

    async def receive(self) -> None:
        message = InboundMessage(
            channel=self.name,
            chat='1',
            id='1',
            event='1',
            kind='telegram',
            text='hello',
        )
        await TurnInputs(self.database, self.guid, self.clock).enqueue(message, 'scout')

    async def claim(self) -> QueuedTurn:
        turn = await self.worker._claim(topic=True, sources=(f'telegram:{self.name}',))
        assert turn is not None
        return turn

    async def start(self, claim: RunClaim) -> TranscriptExecution:
        origin = RunOrigin(agent='scout', actor='u', channel=self.name, chat='1')
        return await _store(self.database).start(
            TurnRequest(
                channel=self.name,
                chat='1',
                claim=claim,
                policy=RoutingPolicy(agent='scout'),
                prompts=(TurnPrompt(text='hello', actor='u', update_id=1),),
            ),
            'scout',
            origin=origin,
            timeout_s=60,
        )

    async def run(self) -> AgentRunRecord:
        async with self.database.session() as session:
            return (
                await session.scalars(
                    select(AgentRunRecord)
                    .join(TurnInputRecord, TurnInputRecord.run_id == AgentRunRecord.id)
                    .where(TurnInputRecord.channel == self.name),
                )
            ).one()

    async def finish(self) -> None:
        run = await self.run()
        if run.finished_at is None:
            async with self.database.transaction() as session:
                row = await session.get_one(AgentRunRecord, run.id)
                row.status, row.finished_at = 'cancelled', self.clock.now()


@pytest.fixture
async def topic(server: Server) -> AsyncIterator[Topic]:
    topic = Topic(server)
    await topic.receive()
    try:
        yield topic
    finally:
        await topic.finish()
        await topic.database.dispose()


async def test_an_accepted_message_survives(topic: Topic) -> None:
    await topic.crash()
    assert (await topic.run()).status == 'queued'


async def test_a_lost_claim_is_never_given_out_again(topic: Topic) -> None:
    lost = await topic.claim()
    await topic.crash()
    # The claim was in memory only; without this the test would prove nothing.
    assert (await topic.run()).status == 'queued'
    assert not await topic.runs.hold(lost.claim)
    with pytest.raises(RunCancelledError):
        await topic.start(lost.claim)

    taken = await topic.claim()
    assert not taken.abandoned
    assert taken.claim.run == lost.claim.run
    assert not await topic.runs.hold(lost.claim)
    with pytest.raises(RunCancelledError):
        await topic.start(lost.claim)
    assert (await topic.start(taken.claim)).claim == taken.claim


async def test_starting_the_turn_keeps_the_claim_before_it(topic: Topic) -> None:
    turn = await topic.claim()
    await topic.start(turn.claim)
    await topic.crash()
    run = await topic.run()
    assert (run.status, run.claim) == ('running', turn.claim.number)
    async with topic.database.session() as session:
        assert await session.scalar(
            select(func.count()).where(EventRecord.agent_run_id == run.id),
        )
    assert await topic.runs.hold(turn.claim)


async def test_a_durable_hold_keeps_the_claim_before_it(topic: Topic) -> None:
    turn = await topic.claim()
    assert await topic.runs.hold(turn.claim, durable=True)
    await topic.crash()
    run = await topic.run()
    assert (run.status, run.claim) == ('running', turn.claim.number)


async def test_a_lost_renewal_leaves_the_turn_its_claim(topic: Topic) -> None:
    turn = await topic.claim()
    await topic.start(turn.claim)
    before = (await topic.run()).not_before_at
    topic.clock = MagicMock(now=lambda: before + timedelta(seconds=1))
    assert await topic.runs.hold(turn.claim)
    assert not await topic.worker._lost(turn)
    topic.clock = ClockManager()
    await topic.crash()
    run = await topic.run()
    assert (run.status, run.claim, run.not_before_at) == (
        'running',
        turn.claim.number,
        before,
    )
    assert await topic.runs.hold(turn.claim)


async def test_a_takeover_and_the_runner_work_it_stops_survive(topic: Topic) -> None:
    first = await topic.claim()
    execution = await topic.start(first.claim)
    origin = RunOrigin(
        agent='scout',
        actor='u',
        channel=topic.name,
        chat='1',
        conversation_id=execution.conversation_id,
        run_id=first.claim.run,
        run_claim=first.claim,
    )
    async with topic.database.transaction() as session:
        child, _ = await RunRepository(session, topic.guid).create(
            RunSpec(
                kind='turn',
                executors=('crash/codex/main',),
                payload={'prompt': 'help'},
                origin=(topic.name, '1'),
                origin_scope=origin,
            ),
            'agent:scout',
            None,
            topic.clock.now(),
        )
    later = topic.clock.now() + max(TURN_LEASE, RUN_LEASE)
    topic.clock = MagicMock(now=lambda: later)
    taken = await topic.claim()
    assert taken.abandoned
    topic.clock = ClockManager()
    await topic.crash()
    run = await topic.run()
    assert (run.status, run.claim) == ('running', taken.claim.number)
    async with topic.database.session() as session:
        stopped = await session.get_one(AgentRunRecord, child.id)
    assert stopped.status == 'cancelled'


async def test_a_router_is_asked_only_once_the_claim_is_on_disk(
    server: Server,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed = '    agent: {agent}\n'
    assert fixed in harness._CONFIG
    routed = (
        '    agents: [scout, mails]\n'
        '    router: {{model: openai/gpt-5-mini, fallback: scout}}\n'
    )
    monkeypatch.setattr(harness, '_CONFIG', harness._CONFIG.replace(fixed, routed))
    database = DatabaseManager({None: server.url})
    claims, seen = list[str](), list[tuple[str, bool]]()
    claim, hold = TurnWorker._claim, LocalRuns.hold

    async def on_disk() -> bool:
        async with database.session() as session:
            return bool(
                await session.scalar(
                    text(
                        'SELECT pg_current_wal_flush_lsn()'
                        ' >= CAST(CAST(:claim AS text) AS pg_lsn)',
                    ),
                    {'claim': claims[0]},
                ),
            )

    async def claiming(
        worker: TurnWorker,
        topic: bool | None,
        sources: tuple[str, ...],
    ) -> QueuedTurn | None:
        turn = await claim(worker, topic, sources)
        if turn is not None:
            async with database.session() as session:
                position = await session.scalar(
                    text('SELECT CAST(pg_current_wal_insert_lsn() AS text)'),
                )
            claims.append(str(position))
            seen.append(('claim', await on_disk()))
        return turn

    async def holding(
        runs: LocalRuns,
        held: RunClaim,
        *,
        durable: bool = False,
    ) -> bool:
        kept = await hold(runs, held, durable=durable)
        # Later renewals say nothing about the first question.
        if len(seen) == 1:
            seen.append(('hold', await on_disk()))
        return kept

    class Model(harness.Model):
        @override
        async def stream(
            self,
            request: CompletionRequest,
        ) -> AsyncIterator[CompletionChunk]:
            seen.append(('model', await on_disk()))
            async for chunk in super().stream(request):
                yield chunk

    monkeypatch.setattr(TurnWorker, '_claim', claiming)
    monkeypatch.setattr(LocalRuns, 'hold', holding)
    bot = harness.Bot(server.url, redis_url)
    try:
        async with bot.running(
            Model(harness.says('scout'), harness.says('hi')),
        ) as process:
            await process.receive(1, 'hello')
            await bot.heard(1)
    finally:
        await database.dispose()
    # The first model call is the router's question, the second the answer.
    assert seen == [
        ('claim', False),
        ('hold', True),
        ('model', True),
        ('model', True),
    ]
