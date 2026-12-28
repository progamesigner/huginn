"""A claim that may reach the disk late still belongs to one worker, in chat order."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select

from app.contracts.channels import InboundCommand, InboundMessage
from app.contracts.runs import TURN_LEASE, QueuedTurn, TurnSource
from app.features.conversations.sources.sqlalchemy import ConversationRecord
from app.features.runs.background import TurnWorker
from app.features.runs.inputs import TurnInputs
from app.features.runs.locals import LocalRuns
from app.features.runs.repositories.background import _claimable
from app.features.runs.services import Signals
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TurnInputRecord
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.records import mapped_tables

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_LATE = 'SET LOCAL synchronous_commit = off'


class Queue:
    def __init__(self, database: DatabaseManager) -> None:
        self.database, self.name = database, f'late{uuid4().hex[:10]}'
        self.guid, self.clock = GUIDManager(), FakeClock()
        self.statements = list[str]()
        event.listen(
            database.engines[None].sync_engine,
            'before_cursor_execute',
            lambda *args: self.statements.append(args[2]),
        )

    def worker(self, *, deferred: bool = True) -> TurnWorker:
        source = TurnSource('telegram:', lambda: True, AsyncMock(), lambda _: deferred)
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

    async def receive(self, chat: int, number: int) -> None:
        message = InboundMessage(
            channel=self.name,
            chat=str(chat),
            id=str(number),
            event=str(number),
            kind='telegram',
            text='',
            command=InboundCommand(name='new', args=''),
        )
        await TurnInputs(self.database, self.guid, self.clock).enqueue(message, 'scout')

    async def claim(self, *, deferred: bool = True) -> QueuedTurn | None:
        self.statements.clear()
        return await self.worker(deferred=deferred)._claim(
            topic=True,
            sources=(f'telegram:{self.name}',),
        )

    @property
    def late(self) -> bool:
        return _LATE in self.statements


@pytest.fixture
async def queue(database_url: str) -> AsyncIterator[Queue]:
    mapped_tables()
    database = DatabaseManager({None: database_url})
    # NOTE: the engine to listen to exists once a session has been opened
    async with database.session():
        queue = Queue(database)
    try:
        yield queue
    finally:
        async with database.transaction() as session:
            await session.execute(
                delete(ConversationRecord).where(
                    ConversationRecord.channel == queue.name,
                ),
            )
        await database.dispose()


async def test_workers_that_race_share_no_turn_and_keep_chat_order(
    queue: Queue,
) -> None:
    chats = range(6)
    for chat in chats:
        for number in (0, 1):
            await queue.receive(chat, 10 * chat + number)
    claimed = await asyncio.gather(
        *(
            queue.worker()._claim(topic=True, sources=(f'telegram:{queue.name}',))
            for _ in range(18)
        ),
    )
    turns = [turn for turn in claimed if turn is not None]
    # A worker that meets only locked rows goes home, so take what they left.
    while (turn := await queue.claim()) is not None:
        turns.append(turn)
    runs = [turn.claim.run for turn in turns]
    assert len(runs) == len(set(runs)) == len(chats)
    async with queue.database.session() as session:
        updates = await session.scalars(
            select(TurnInputRecord.update_id).where(TurnInputRecord.run_id.in_(runs)),
        )
        assert sorted(updates) == [10 * chat for chat in chats]


async def test_only_a_first_claim_its_source_allows_reaches_the_disk_late(
    queue: Queue,
) -> None:
    await queue.receive(1, 1)
    await queue.receive(2, 2)
    assert await queue.claim(deferred=False) is not None
    assert not queue.late
    assert await queue.claim() is not None
    assert queue.late
    queue.clock.advance(TURN_LEASE)
    taken = await queue.claim()
    assert taken is not None
    assert taken.abandoned
    assert not queue.late


async def test_a_message_and_a_durable_hold_never_reach_the_disk_late(
    queue: Queue,
) -> None:
    await queue.receive(1, 1)
    await queue.receive(1, 2)
    assert not queue.late
    turn = await queue.claim()
    assert turn is not None
    runs = LocalRuns(queue.database, queue.guid, queue.clock)
    for renew, late in (
        (lambda: runs.hold(turn.claim, durable=True), False),
        (lambda: runs.hold(turn.claim), True),
    ):
        queue.statements.clear()
        assert await renew()
        assert queue.late is late
    queue.statements.clear()
    assert not await queue.worker()._lost(turn)
    assert queue.late


async def test_a_kept_query_reads_the_time_of_each_claim(queue: Queue) -> None:
    await queue.receive(1, 1)
    async with queue.database.transaction() as session:
        run = (
            await session.scalars(
                select(AgentRunRecord)
                .join(TurnInputRecord, TurnInputRecord.run_id == AgentRunRecord.id)
                .where(TurnInputRecord.channel == queue.name),
            )
        ).one()
        run.not_before_at = queue.clock.now() + timedelta(seconds=30)
    sources = (f'telegram:{queue.name}',)
    kept = _claimable(topic=True, sources=sources)
    assert await queue.claim() is None
    queue.clock.advance(timedelta(seconds=30))
    first = await queue.claim()
    assert first is not None
    queue.clock.advance(TURN_LEASE - timedelta(seconds=1))
    assert await queue.claim() is None
    queue.clock.advance(timedelta(seconds=1))
    second = await queue.claim()
    assert second is not None
    assert second.abandoned
    assert second.claim.number > first.claim.number
    assert _claimable(topic=True, sources=sources) is kept
