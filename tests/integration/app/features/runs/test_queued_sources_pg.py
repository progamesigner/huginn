"""Each source keeps its own lease, retry and delivery rules in the shared queue."""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.contracts.runs import RUN_LEASE, TURN_LEASE, QueuedTurn
from app.core.channels import topic_key
from app.core.streaming import SIGNALS
from app.features.conversations.providers import EventDraft, EventRepository
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.runs.entities import ADMIN
from app.features.runs.repositories import RunRepository
from app.features.runs.repositories.background import TurnRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TurnInputRecord
from lib.database import DatabaseManager
from tests.integration.app.features.runs.test_turn_claims_pg import Turn

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


class Queue(Turn):
    async def queue_source(self, source: str, *, keyed: bool = True) -> None:
        await self.start()
        async with self.database.transaction() as session:
            row = await session.get(AgentRunRecord, self.run)
            assert row is not None
            assert row.chat_id is not None
            row.created_by = source + 'claims'
            row.kind = 'job' if source == 'job:' else 'turn'
            row.topic_key = topic_key(row.chat_id, '') if keyed else None
            row.status = 'queued'
            row.max_attempts = 3
            row.attempt_count = 0
            row.payload = {'request': 'example'}
            row.not_before_at = self.clock.now()
            if source == 'telegram:':
                session.add(
                    TurnInputRecord(
                        id=uuid4(),
                        run_id=row.id,
                        channel=self.chat,
                        update_id=10,
                        message={'text': 'hello'},
                        event_id=None,
                    ),
                )

    async def take(self, source: str, now: datetime | None = None) -> QueuedTurn | None:
        async with self.database.transaction() as session:
            return await TurnRepository(session, self.guid).claim(
                now or self.clock.now(),
                topic=source != 'job:',
                sources=(source,),
            )

    async def row(self) -> AgentRunRecord:
        async with self.database.session() as session:
            row = await session.get(AgentRunRecord, self.run)
            assert row is not None
            return row

    async def scrubbed(self) -> bool:
        async with self.database.session() as session:
            return bool(
                await session.scalar(
                    select(TurnInputRecord.message.is_(None)).where(
                        TurnInputRecord.run_id == self.run,
                        TurnInputRecord.update_id == 10,
                    ),
                ),
            )


@pytest.fixture
async def queue(database_url: str) -> AsyncIterator[Queue]:
    database = DatabaseManager(
        {None: database_url},
        session_info={'outbox_delivery': lambda _: True},
    )
    try:
        yield Queue(database)
    finally:
        await database.dispose()


@pytest.mark.parametrize('source', ['http:', 'telegram:', 'job:'])
async def test_sweep_leaves_a_replayable_turn_for_takeover(
    queue: Queue,
    source: str,
) -> None:
    await queue.queue_source(source, keyed=source != 'job:')
    first = await queue.take(source)
    assert first is not None
    assert first.claim.run == queue.run
    lease = RUN_LEASE if source == 'job:' else TURN_LEASE
    assert first.lease == lease
    later = queue.clock.now() + lease
    async with queue.database.transaction() as session:
        await RunRepository(session, queue.guid)._sweep_local(later)
    second = await queue.take(source, later)
    assert second is not None
    assert second.abandoned
    assert second.claim.number > first.claim.number
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).end(first, None, later)
    assert (await queue.row()).finished_at is None
    if source == 'telegram:':
        assert not await queue.scrubbed()
    await queue.cancel()
    async with queue.database.transaction() as session:
        await RunRepository(session, queue.guid)._sweep_local(later + lease)
    assert (await queue.row()).finished_at is not None
    if source == 'telegram:':
        assert await queue.scrubbed()
    if source == 'http:':
        assert (await queue.row()).output == {
            'http_pending': {
                'run': str(queue.run),
                'channel': 'claims',
                'status': 'cancelled',
                'claim': second.claim.number,
            },
        }


@pytest.mark.parametrize('source', ['http:', 'telegram:'])
async def test_a_chat_error_is_final_without_a_model_retry(
    queue: Queue,
    source: str,
) -> None:
    await queue.queue_source(source)
    claimed = await queue.take(source)
    assert claimed is not None
    async with queue.database.transaction() as session:
        turns = TurnRepository(session, queue.guid)
        await turns.end(claimed, 'refused', queue.clock.now())
        await turns.end(claimed, 'refused', queue.clock.now())
    assert (await queue.row()).status == 'failed'
    async with queue.database.session() as session:
        notices = list(
            await session.scalars(
                select(EventRecord.id).where(
                    EventRecord.agent_run_id == queue.run,
                    EventRecord.kind == 'notice',
                ),
            ),
        )
    assert len(notices) == int(source == 'telegram:')
    if source == 'telegram:':
        assert await queue.scrubbed()


async def test_http_outcome_is_private_and_wakes_only_on_commit(queue: Queue) -> None:
    await queue.queue_source('http:')
    with SIGNALS.subscribe('http:finished') as wake:
        async with queue.database.transaction() as session:
            runs = RunRepository(session, queue.guid)
            detail = await runs.detail(ADMIN, queue.run)
            assert detail is not None
            assert detail.run.payload == {}
            run = await runs.cancel(ADMIN, queue.run, queue.clock.now())
            assert run is not None
            assert run.output is None
            assert not wake.is_set()
        assert wake.is_set()
    row = await queue.row()
    assert row.payload == {}
    assert row.output == {
        'http_pending': {
            'run': str(row.id),
            'channel': 'claims',
            'status': 'cancelled',
            'claim': None,
        },
    }


async def test_an_old_direct_http_run_is_not_replayed(queue: Queue) -> None:
    await queue.queue_source('http:', keyed=False)
    assert await queue.take('http:') is None
    await queue.cancel()


async def test_cancelled_input_is_scrubbed_in_the_stop_transaction(
    queue: Queue,
) -> None:
    await queue.queue_source('telegram:')
    async with queue.database.session() as session:
        await RunRepository(session, queue.guid).cancel(
            ADMIN,
            queue.run,
            queue.clock.now(),
        )
        await session.rollback()
    assert not await queue.scrubbed()
    await queue.cancel()
    assert await queue.scrubbed()


async def test_expired_jobs_are_never_claimed(queue: Queue) -> None:
    await queue.queue_source('job:', keyed=False)
    now = queue.clock.now()
    await queue.put(expires_at=now - timedelta(seconds=1), notify_policy='failure')
    assert await queue.take('job:') is None
    async with queue.database.transaction() as session:
        runs = RunRepository(session, queue.guid)
        await runs._sweep_local(now)
        await runs._sweep_local(now)
    assert (await queue.row()).status == 'failed'
    async with queue.database.session() as session:
        assert (
            len(
                list(
                    await session.scalars(
                        select(EventRecord.id).where(
                            EventRecord.agent_run_id == queue.run,
                            EventRecord.kind == 'notice',
                        ),
                    ),
                ),
            )
            == 1
        )


async def test_a_saved_job_is_settled_once_after_handover(queue: Queue) -> None:
    await queue.queue_source('job:', keyed=False)
    await queue.put(notify_policy='finish')
    first = await queue.take('job:')
    assert first is not None
    queue.started[-1] = queue.execution.model_copy(update={'claim': first.claim})
    await queue.answer()
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).hand_over(first, queue.clock.now())
    second = await queue.take('job:')
    assert second is not None
    assert second.saved == 'Done.'
    async with queue.database.transaction() as session:
        turns = TurnRepository(session, queue.guid)
        await turns.end(first, None, queue.clock.now())
        await turns.end(second, None, queue.clock.now())
        await turns.end(second, None, queue.clock.now())
    assert (await queue.row()).output == {'text': 'Done.'}
    async with queue.database.session() as session:
        assert (
            len(
                list(
                    await session.scalars(
                        select(EventRecord.id).where(
                            EventRecord.agent_run_id == queue.run,
                            EventRecord.author == 'agent',
                        ),
                    ),
                ),
            )
            == 2
        )


async def test_a_failed_http_settlement_rolls_back_its_wake_and_payload_clear(
    queue: Queue,
) -> None:
    await queue.queue_source('http:')
    turn = await queue.take('http:')
    assert turn is not None
    assert turn.payload == {'request': 'example'}
    with SIGNALS.subscribe('http:finished') as wake:
        async with queue.database.session() as session:
            await TurnRepository(session, queue.guid).end(turn, None, queue.clock.now())
            await session.rollback()
        assert not wake.is_set()
    assert (await queue.row()).payload == {'request': 'example'}
    async with queue.database.transaction() as session:
        await TurnRepository(session, queue.guid).end(turn, None, queue.clock.now())
    assert (await queue.row()).output == {
        'http_pending': {
            'run': str(queue.run),
            'channel': 'claims',
            'status': 'succeeded',
            'claim': turn.claim.number,
        },
    }


@pytest.mark.parametrize('persisted', [False, True])
async def test_only_a_durable_failure_notice_prevents_replay(
    queue: Queue,
    persisted: bool,
) -> None:
    await queue.queue_source('telegram:')
    turn = await queue.take('telegram:')
    assert turn is not None
    async with queue.database.transaction() as session:
        run = await session.get(AgentRunRecord, queue.run)
        assert run is not None
        assert run.conversation_id is not None
        marker = uuid4()
        if persisted:
            (event,) = await EventRepository(
                session,
                queue.guid,
                queue.clock.now(),
            ).append(
                run.conversation_id,
                [
                    EventDraft(
                        kind='notice',
                        author='system',
                        agent_run_id=run.id,
                        body={
                            'code': 'message_processing_failed',
                            'params': {},
                            'delivery': {'enabled': True},
                        },
                    ),
                ],
            )
            marker = event.id
        run.output = {'telegram_failure_event': str(marker)}
    later = queue.clock.now() + TURN_LEASE
    claimed = await queue.take('telegram:', later)
    assert claimed is not None
    assert claimed.blocked is persisted
    async with queue.database.transaction() as session:
        turns = TurnRepository(session, queue.guid)
        await turns.end(claimed, 'refused', later)
        await turns.end(claimed, 'refused', later)
        notices = list(
            await session.scalars(
                select(EventRecord.id).where(
                    EventRecord.agent_run_id == queue.run,
                    EventRecord.kind == 'notice',
                ),
            ),
        )
        assert len(notices) == 1
    assert await queue.scrubbed()
