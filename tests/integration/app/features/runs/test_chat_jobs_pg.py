from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.core.config.registry import HuginnConfig
from app.features.agents.entities import TurnScope
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories.events import EventRepository
from app.features.conversations.sources.sqlalchemy import (
    EventConversationRecord,
    EventMessageRecord,
    EventRecord,
)
from app.features.runs.background import TurnWorker
from app.features.runs.contracts import RunServiceContract
from app.features.runs.entities import TURN, RunNotify
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from app.features.tools.runs.config import RunsToolConfig
from app.features.tools.runs.tool import RunsParams, build_runs
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.redis import RedisContract
from tests.helpers.http_api import api_key, make_config
from tests.helpers.redis import FakeClient, make_redis

pytestmark = pytest.mark.integration


@pytest.fixture
async def jobs(
    _migrated: None,
    database_url: str,
) -> AsyncIterator[tuple[DatabaseManager, RunServiceContract, TurnWorker]]:
    database = DatabaseManager(
        {None: database_url},
        session_info={'outbox_delivery': lambda channel: channel == 'doraemon'},
    )
    app = build()
    with (
        app.use(DatabaseContract, database),
        app.use(HuginnConfig, make_config(api_key(agent='scout'))),
        app.use(RedisContract, make_redis(FakeClient())),
    ):
        try:
            yield database, app.resolve(RunServiceContract), app.resolve(TurnWorker)
        finally:
            await database.dispose()


def _topic() -> TurnScope:
    return TurnScope(
        actor='reader',
        agent='scout',
        channel='doraemon',
        chat=str(uuid4().int >> 72),
        thread_key='17',
        memory_scope='library',
        denied_tools=frozenset({'fetch'}),
    )


@pytest.mark.parametrize('executor', [None, 'huginn'])
async def test_chat_can_queue_and_cancel_a_job_without_a_runner(
    jobs: tuple[DatabaseManager, RunServiceContract, TurnWorker],
    executor: str | None,
) -> None:
    database, service, worker = jobs
    scope = _topic()
    tool = build_runs(service, RunsToolConfig(kind='runs'), scope)
    create = RunsParams(
        action='create',
        kind='research',
        prompt='read',
        executor=executor,
    )
    disabled = build_runs(service, RunsToolConfig(kind='runs', executors=()), scope)
    assert 'may not queue' in await disabled.run(create)
    queued = await tool.run(create)
    assert queued.startswith('Queued run '), queued
    run = queued.split()[2]
    assert run in await tool.run(RunsParams(action='list'))
    assert 'queued' in await tool.run(RunsParams(action='get', id=run))
    async with database.transaction() as session:
        row = await session.get(AgentRunRecord, UUID(run))
        assert row is not None
        assert row.runtime_kind == 'api'
        assert row.kind != TURN
        assert row.topic_key is None
        assert row.session_mode == 'isolated'
        assert row.expires_at == row.created_at + timedelta(days=1)
        assert isinstance(row.origin_scope, dict)
        assert row.origin_scope['thread_key'] == scope.thread_key
        assert row.origin_scope['memory_scope'] == scope.memory_scope
        assert row.origin_scope['denied_tools'] == ['fetch']
    assert run in await tool.run(RunsParams(action='cancel', id=run))
    assert 'cancelled' in await tool.run(RunsParams(action='get', id=run))
    assert await worker._claim(False, ('job:',)) is None


@pytest.mark.parametrize('notify', ['finish', 'failure', 'none'])
@pytest.mark.parametrize('status', ['succeeded', 'failed', 'cancelled'])
async def test_a_job_settles_once_in_the_topic_that_queued_it(
    jobs: tuple[DatabaseManager, RunServiceContract, TurnWorker],
    notify: RunNotify,
    status: str,
) -> None:
    database, service, worker = jobs
    scope = _topic()
    tool = build_runs(service, RunsToolConfig(kind='runs', max_attempts=1), scope)
    queued = await tool.run(
        RunsParams(action='create', kind='research', prompt='read', notify=notify),
    )
    assert queued.startswith('Queued run '), queued
    run = UUID(queued.split()[2])
    assert 'job:' in worker.sources
    turn = await worker._claim(False, ('job:',))
    assert turn is not None
    assert turn.claim.run == run
    if status == 'succeeded':
        # Simulate a crash after the isolated answer commits but before the chat gets it.
        async with database.transaction() as session:
            row = await session.get(AgentRunRecord, run)
            assert row is not None
            assert row.conversation_id is not None
            await EventRepository(session, worker.guid, worker.clock).append(
                row.conversation_id,
                [
                    EventDraft(
                        author='agent',
                        agent=scope.agent,
                        agent_run_id=run,
                        body={
                            'text': 'done',
                            'complete': True,
                            'delivery': {'enabled': False},
                        },
                    ),
                ],
            )
        await worker._hand_over(turn)
        recovered = await worker._claim(False, ('job:',))
        assert recovered is not None
        assert recovered.claim.run == run
        assert recovered.claim.number > turn.claim.number
        assert recovered.saved == 'done'
        await worker._end(turn, 'TimeoutError')
        turn = recovered
    elif status == 'cancelled':
        await tool.run(RunsParams(action='cancel', id=str(run)))
    error = 'TimeoutError' if status == 'failed' else None
    await worker._end(turn, error)
    await worker._end(turn, error)
    async with database.transaction() as session:
        row = await session.get(AgentRunRecord, run)
        assert row is not None
        assert row.status == status
        assert row.finished_at is not None
        messages = await session.execute(
            select(
                EventConversationRecord.thread_key,
                EventMessageRecord.status,
                EventRecord,
            )
            .select_from(EventRecord)
            .join(
                EventConversationRecord,
                EventConversationRecord.id == EventRecord.conversation_id,
            )
            .join(EventMessageRecord, EventMessageRecord.event_id == EventRecord.id)
            .where(
                EventRecord.agent_run_id == run,
                EventMessageRecord.direction == 'out',
            ),
        )
        if (
            status == 'cancelled'
            or notify == 'none'
            or (notify == 'failure' and status == 'succeeded')
        ):
            assert messages.all() == []
        else:
            thread, delivery, event = messages.one()
            assert thread == scope.thread_key
            assert delivery == 'pending'
            if status == 'succeeded':
                assert event.author == 'agent'
                assert event.agent == scope.agent
                assert isinstance(event.body, dict)
                assert event.body['text'] == 'done'
            else:
                assert event.kind == 'notice'
