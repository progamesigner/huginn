import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import select

from app.contracts.channels import TurnEnding
from app.contracts.runs import (
    DelegatedTurn,
    DelegatedTurnError,
    ExecutorSelection,
    RunnerUnavailableError,
    WorkerToolsContract,
)
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AGENTS
from app.features.agents.entities import TurnOutput, TurnScope
from app.features.agents.services import AgentRunner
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
from app.features.runs.turns import TurnDelegate
from app.features.runs.worker import WorkerMCP
from app.features.tools.runs.config import RunsToolConfig
from app.features.tools.runs.tool import RunsParams, build_runs
from app.providers import HuginnProvider
from lib.database import DatabaseContract, DatabaseManager
from lib.llm import CompletionChunk, CompletionRequest, LLMContract, TextChunk
from lib.redis import RedisContract
from tests.helpers.redis import FakeClient, make_redis
from tests.helpers.settings import app_with, make_settings
from tests.integration.app.features.tasks import test_tasks_pg
from tests.integration.app.features.turns.test_integrated_turns_pg import Model

pytestmark = pytest.mark.integration


@pytest.fixture
def model() -> Model:
    return Model()


@pytest.fixture
async def jobs(
    model: Model,
    tmp_path: Path,
    _migrated: None,
    database_url: str,
) -> AsyncIterator[tuple[DatabaseManager, RunServiceContract, TurnWorker]]:
    database = DatabaseManager(
        {None: database_url},
        session_info={'outbox_delivery': lambda channel: channel == 'doraemon'},
    )
    path = tmp_path / 'huginn.yaml'
    path.write_text(
        json.dumps(
            {
                'version': 2,
                'providers': test_tasks_pg.CONFIG['providers'],
                'defaults': test_tasks_pg.CONFIG['defaults'],
                'agents': {
                    'scout': {
                        'description': 'Scout',
                        'instructions': 'Help',
                        'tools': ['runs'],
                    },
                },
                'tools': {'runs': {'kind': 'runs'}},
            },
        ),
    )
    app = app_with(make_settings(config_file=path)).build(HuginnProvider())
    with (
        app.use(DatabaseContract, database),
        app.use(LLMContract, model),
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
    assert 'next step' in await disabled.run(
        RunsParams(action='steer', id=run, prompt='check'),
    )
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


async def test_only_allowed_agents_can_start_jobs_and_nest_five_levels(
    jobs: tuple[DatabaseManager, RunServiceContract, TurnWorker],
) -> None:
    database, service, _ = jobs
    scope = _topic()
    create = RunsParams(
        action='create',
        kind='research',
        prompt='read',
        executor='huginn',
    )
    restricted = RunsToolConfig(kind='runs', executors=('desk/code/main',))
    assert 'may not queue' in await build_runs(service, restricted, scope).run(create)
    allowed = RunsToolConfig(kind='runs', executors=('huginn',))
    deep = scope.model_copy(update={'run_depth': 5})
    assert 'five' in await build_runs(service, allowed, deep).run(create)
    last = build_runs(service, allowed, scope.model_copy(update={'run_depth': 4}))
    queued = await last.run(create.model_copy(update={'executor': None}))
    assert queued.startswith('Queued run '), queued
    run = queued.split()[2]
    async with database.transaction() as session:
        row = await session.get(AgentRunRecord, UUID(run))
        assert row is not None
        assert row.depth == 5
        assert row.max_attempts == 3
    other = build_runs(service, allowed, scope.model_copy(update={'thread_key': '18'}))
    assert run not in await other.run(RunsParams(action='list'))
    assert 'does not exist' in await other.run(RunsParams(action='cancel', id=run))
    await last.run(RunsParams(action='cancel', id=run))


async def test_an_isolated_job_uses_its_steer_and_replies_once_as_the_agent(
    jobs: tuple[DatabaseManager, RunServiceContract, TurnWorker],
    model: Model,
) -> None:
    database, service, worker = jobs
    scope = _topic()
    tool = build_runs(service, RunsToolConfig(kind='runs'), scope)
    queued = await tool.run(RunsParams(action='create', kind='research', prompt='read'))
    run = queued.split()[2]
    await tool.run(RunsParams(action='steer', id=run, prompt='compare editions'))
    model.script = ['two editions']
    turn = await worker._claim(False, ('job:',))
    assert turn is not None
    assert turn.claim.run == UUID(run)
    assert await worker._answer(turn) is None
    await worker._end(turn, None)
    assert len(model.requests) == 1
    assert 'compare editions' in str(model.requests[0].messages)
    assert 'two editions' in await tool.run(RunsParams(action='get', id=run))
    async with database.transaction() as session:
        parent = await session.get(AgentRunRecord, UUID(run))
        assert parent is not None
        child = (
            await session.scalars(
                select(AgentRunRecord).where(AgentRunRecord.parent_run_id == parent.id),
            )
        ).one()
        assert child.conversation_id != parent.conversation_id
        assert child.parent_claim == turn.claim.number
        assert child.depth == 1
        assert child.agent == scope.agent
        assert isinstance(child.origin_scope, dict)
        assert child.origin_scope['denied_tools'] == ['fetch']
        assert child.origin_scope['memory_scope'] == scope.memory_scope
        event, message = (
            await session.execute(
                select(EventRecord, EventMessageRecord)
                .join(EventMessageRecord, EventMessageRecord.event_id == EventRecord.id)
                .where(EventRecord.agent_run_id.in_([child.id, parent.id])),
            )
        ).one()
        assert event.author == 'agent'
        assert event.agent_run_id == parent.id
        assert event.conversation_id == parent.conversation_id
        assert message.status == 'pending'


@pytest.fixture
async def job_chat(
    _migrated: None,
    database_url: str,
    redis_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[test_tasks_pg.Chat]:
    config = {
        **test_tasks_pg.CONFIG,
        'tools': {
            **test_tasks_pg.CONFIG['tools'],
            'runs': {'kind': 'runs', 'executors': ['huginn']},
        },
    }
    monkeypatch.setattr(test_tasks_pg, 'CONFIG', config)
    async with test_tasks_pg.open_chat(database_url, redis_url, tmp_path) as chat:
        yield chat


def _delegate_jobs(chat: test_tasks_pg.Chat) -> None:
    agents = chat.container.resolve(HuginnConfig).section(AGENTS).root
    agents['scout'] = agents['scout'].model_copy(
        update={'use': (ExecutorSelection(executor=test_tasks_pg.EXECUTOR),)},
    )


async def test_a_job_whose_model_is_busy_fails(job_chat: test_tasks_pg.Chat) -> None:
    class Busy(Exception):
        status_code = 429

    def busy() -> str:
        raise Busy

    chat = job_chat
    await chat.say(('runs', {'action': 'create', 'kind': 'read', 'prompt': 'read'}))
    chat.model.plan = [busy]
    worker = chat.container.resolve(TurnWorker)
    turn = await worker._claim(False, ('job:',))
    assert turn is not None
    await worker._process(turn)
    async with chat.database.session() as session:
        job = await session.get(AgentRunRecord, turn.claim.run)
    assert job is not None
    assert (job.status, job.error) == ('failed', 'runner_unavailable')


@pytest.mark.parametrize('explicit', [True, False])
@pytest.mark.parametrize('delegated', [True, False])
async def test_a_chat_turn_hands_work_to_its_own_agent_and_task(
    job_chat: test_tasks_pg.Chat,
    explicit: bool,
    delegated: bool,
) -> None:
    chat = job_chat
    task = await chat.make()
    stranger = TurnScope(
        actor='guest',
        agent='scout',
        channel='assistant',
        chat=chat.name,
    )
    refused = await build_runs(
        chat.runs,
        RunsToolConfig(kind='runs'),
        stranger,
    ).run(
        RunsParams(action='create', kind='read', prompt='read', task=task.id),
    )
    assert 'does not exist' in refused
    told = await chat.say(
        (
            'runs',
            {
                'action': 'create',
                'kind': 'research',
                'prompt': 'compare',
                'task': str(task.id),
            },
        ),
    )
    assert 'Queued run' in told
    worker = chat.container.resolve(TurnWorker)
    turn = await worker._claim(False, ('job:',))
    assert turn is not None
    arguments = dict[str, JsonValue](action='create', kind='check', prompt='verify')
    if explicit:
        arguments['task'] = str(task.id)
    claimed = None
    if delegated:
        _delegate_jobs(chat)
        async with asyncio.timeout(20), asyncio.TaskGroup() as group:
            group.create_task(worker._process(turn))
            claimed = await chat.runs.claim('box', [test_tasks_pg.EXECUTOR], 10)
            assert claimed is not None
            origin = WorkerMCP._origin(claimed.run)
            assert origin is not None
            tools = chat.container.resolve(WorkerToolsContract)
            result = await tools.call(origin, 'runs', arguments)
            await chat.runs.report(
                claimed.attempt.id,
                claimed.token,
                'succeeded',
                output={'text': 'job answer'},
            )
        assert 'Queued run' in result, result
    else:
        chat.model.plan = [('runs', arguments), 'job answer']
        await worker._process(turn)
    async with chat.database.transaction() as session:
        job = await session.get(AgentRunRecord, turn.claim.run)
        assert job is not None
        assert job.status == 'succeeded'
        assert job.parent_run_id == chat.person.run
        assert job.parent_claim is None
        assert job.task_id == task.id
        assert job.account_id == chat.account
        assert job.output == {'text': 'job answer'}
        child = (
            await session.scalars(
                select(AgentRunRecord).where(
                    AgentRunRecord.parent_run_id == job.id,
                ),
            )
        ).one()
        assert child.task_id == task.id
        assert child.account_id == chat.account
        assert child.agent == job.agent
        assert child.conversation_id != job.conversation_id
        if claimed is not None:
            runner = await session.get(AgentRunRecord, claimed.run.id)
            assert runner is not None
            assert runner.parent_run_id == child.id
            assert runner.parent_claim == child.claim
            child = runner
        nested = (
            await session.scalars(
                select(AgentRunRecord).where(
                    AgentRunRecord.parent_run_id == child.id,
                ),
            )
        ).one()
        assert nested.task_id == task.id
        assert nested.account_id == job.account_id
        assert nested.conversation_id == job.conversation_id
        assert nested.depth == 2


async def test_stopping_a_job_while_it_answers_leaves_no_reply(
    jobs: tuple[DatabaseManager, RunServiceContract, TurnWorker],
    model: Model,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, service, worker = jobs
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def waiting(request: CompletionRequest) -> AsyncIterator[CompletionChunk]:
        started.set()
        try:
            await asyncio.Event().wait()
            yield TextChunk(text='late')
        finally:
            stopped.set()

    monkeypatch.setattr(model, 'stream', waiting)
    tool = build_runs(service, RunsToolConfig(kind='runs'), _topic())
    queued = await tool.run(RunsParams(action='create', kind='read', prompt='read'))
    run = queued.split()[2]
    turn = await worker._claim(False, ('job:',))
    assert turn is not None
    assert turn.claim.run == UUID(run)
    worker.watch = 0.05
    async with asyncio.timeout(15), asyncio.TaskGroup() as group:
        group.create_task(worker._process(turn))
        await started.wait()
        await tool.run(RunsParams(action='cancel', id=run))
    assert stopped.is_set()
    async with database.transaction() as session:
        job = await session.get(AgentRunRecord, UUID(run))
        assert job is not None
        assert job.status == 'cancelled'
        assert job.finished_at is not None
        assert (
            await session.scalar(
                select(EventRecord.id).where(EventRecord.agent_run_id == job.id),
            )
            is None
        )


async def test_nested_jobs_report_to_the_original_topic(
    jobs: tuple[DatabaseManager, RunServiceContract, TurnWorker],
    model: Model,
) -> None:
    database, service, worker = jobs
    scope = _topic()
    tool = build_runs(service, RunsToolConfig(kind='runs'), scope)
    queued = await tool.run(
        RunsParams(action='create', kind='research', prompt='read', notify='none'),
    )
    parent = UUID(queued.split()[2])
    model.script = [
        ('runs', {'action': 'create', 'kind': 'check', 'prompt': 'verify'}),
        ('runs', {'action': 'list'}),
        'private',
        'verified',
    ]
    for _ in range(2):
        turn = await worker._claim(False, ('job:',))
        assert turn is not None
        await worker._process(turn)
    async with database.transaction() as session:
        root = await session.get(AgentRunRecord, parent)
        assert root is not None
        result = (
            await session.scalars(
                select(EventRecord)
                .join(EventMessageRecord, EventMessageRecord.event_id == EventRecord.id)
                .where(EventRecord.conversation_id == root.conversation_id),
            )
        ).one()
        assert isinstance(result.body, dict)
        assert result.body['text'] == 'verified'
        assert result.agent_run_id != parent
        listed = str(model.requests[2].messages[-1].segments)
        assert str(result.agent_run_id) in listed
        assert str(parent) not in listed


@pytest.mark.parametrize(
    ('ending', 'text'),
    [('timeout', ''), ('exhausted', 'partial')],
)
@pytest.mark.parametrize(
    ('notify', 'recover'),
    [('finish', False), ('failure', True), ('none', True)],
)
async def test_an_interrupted_job_reports_failure_even_after_takeover(
    jobs: tuple[DatabaseManager, RunServiceContract, TurnWorker],
    monkeypatch: pytest.MonkeyPatch,
    ending: TurnEnding,
    text: str,
    notify: RunNotify,
    recover: bool,
) -> None:
    database, service, worker = jobs
    tool = build_runs(service, RunsToolConfig(kind='runs'), _topic())
    queued = await tool.run(
        RunsParams(action='create', kind='read', prompt='read', notify=notify),
    )
    run = UUID(queued.split()[2])
    answer = AsyncMock(return_value=TurnOutput(text=text, ending=ending))
    monkeypatch.setattr(AgentRunner, 'run', answer)
    turn = await worker._claim(False, ('job:',))
    assert turn is not None
    assert turn.claim.run == run
    assert await worker._answer(turn) is None
    if recover:
        await worker._hand_over(turn)
        turn = await worker._claim(False, ('job:',))
        assert turn is not None
        assert turn.saved == text
        assert await worker._answer(turn) is None
    await worker._end(turn, 'TimeoutError' if notify == 'none' else None)
    answer.assert_awaited_once()
    async with database.transaction() as session:
        job = await session.get(AgentRunRecord, run)
        assert job is not None
        assert job.status == 'failed'
        assert job.error == f'turn_{ending}'
        messages = await session.execute(
            select(EventRecord.kind, EventMessageRecord.status)
            .join(EventMessageRecord, EventMessageRecord.event_id == EventRecord.id)
            .where(EventRecord.agent_run_id == run),
        )
        assert messages.all() == ([] if notify == 'none' else [('notice', 'pending')])


async def test_job_timeout_after_activity_does_not_claim_a_restart(
    jobs: tuple[DatabaseManager, RunServiceContract, TurnWorker],
) -> None:
    database, service, worker = jobs
    tool = build_runs(service, RunsToolConfig(kind='runs'), _topic())
    queued = await tool.run(RunsParams(action='create', kind='read', prompt='read'))
    run = UUID(queued.split()[2])
    turn = await worker._claim(False, ('job:',))
    assert turn is not None
    assert turn.claim.run == run
    async with database.transaction() as session:
        row = await session.get(AgentRunRecord, run)
        assert row is not None
        assert row.conversation_id is not None
        await EventRepository(session, worker.guid, worker.clock).append(
            row.conversation_id,
            [
                EventDraft(
                    author='agent',
                    agent=row.agent,
                    agent_run_id=run,
                    body={
                        'text': 'partial',
                        'complete': False,
                        'delivery': {'enabled': False},
                    },
                ),
            ],
        )
    await worker._end(turn, 'TimeoutError')
    async with database.transaction() as session:
        notice = (
            await session.scalars(
                select(EventRecord).where(
                    EventRecord.agent_run_id == run,
                    EventRecord.kind == 'notice',
                ),
            )
        ).one()
        assert isinstance(notice.body, dict)
        assert notice.body['code'] == 'run_failed_midway'


@pytest.mark.parametrize('notify', ['finish', 'failure'])
@pytest.mark.parametrize(
    'outcome',
    ['runner_unavailable', 'remote_agent_failed', 'complete'],
)
async def test_job_takeover_distinguishes_delegation_failure_from_empty_success(
    job_chat: test_tasks_pg.Chat,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    notify: RunNotify,
) -> None:
    chat = job_chat
    told = await chat.say(
        (
            'runs',
            {'action': 'create', 'kind': 'read', 'prompt': 'read', 'notify': notify},
        ),
    )
    assert 'Queued run' in told
    _delegate_jobs(chat)
    delegate = AsyncMock(return_value=DelegatedTurn(text=''))
    if outcome == 'runner_unavailable':
        delegate.side_effect = RunnerUnavailableError('busy')
    elif outcome == 'remote_agent_failed':
        delegate.side_effect = DelegatedTurnError('failed')
    monkeypatch.setattr(TurnDelegate, 'run', delegate)
    worker = chat.container.resolve(TurnWorker)
    first = await worker._claim(False, ('job:',))
    assert first is not None
    assert await worker._answer(first) is None
    await worker._hand_over(first)
    second = await worker._claim(False, ('job:',))
    assert second is not None
    assert second.saved == ''
    await worker._process(second)
    delegate.assert_awaited_once()
    async with chat.database.transaction() as session:
        job = await session.get(AgentRunRecord, first.claim.run)
        assert job is not None
        if outcome == 'complete':
            assert job.status == 'succeeded'
            return
        assert job.status == 'failed'
        assert job.error == outcome
        notice = (
            await session.scalars(
                select(EventRecord)
                .join(
                    EventMessageRecord,
                    EventMessageRecord.event_id == EventRecord.id,
                )
                .where(
                    EventRecord.agent_run_id == job.id,
                    EventRecord.kind == 'notice',
                ),
            )
        ).one()
        assert isinstance(notice.body, dict)
        assert notice.body['lines'] == [{'code': outcome, 'params': {}}]
