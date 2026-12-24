from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import JsonValue, SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import RunOrigin
from app.core.config.registry import HuginnConfig
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories import ConversationRepository
from app.features.conversations.repositories.sessions import EventSessionRepository
from app.features.conversations.sources.sqlalchemy import (
    EventRecord,
    EventSessionRecord,
)
from app.features.runs.config import RUNNERS, RunnerConfig, RunnerConfigList
from app.features.runs.contracts import RunServiceContract
from app.features.runs.entities import ADMIN, RunSpec
from app.features.runs.repositories import RunRepository
from app.features.runs.schedules import ScheduleService
from app.features.runs.services import RunService
from app.features.runs.sources.sqlalchemy import (
    AgentRunRecord,
    AgentRunSteerRecord,
    TriggerScheduleRecord,
)
from app.features.runs.turns import TurnDelegate
from lib.database import DatabaseContract
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.records import mapped_tables

pytestmark = pytest.mark.integration


@pytest.fixture(scope='module', autouse=True)
def _model_registry() -> None:
    mapped_tables()


def database_for(session: AsyncSession) -> MagicMock:
    database = MagicMock(spec=DatabaseContract)

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        async with session.begin_nested():
            yield session

    database.transaction = transaction
    return database


async def test_forwarded_guidance_keeps_the_original_event(
    session: AsyncSession,
) -> None:
    guid, clock = GUIDManager(), FakeClock()
    repository = RunRepository(session, guid)
    origin = RunOrigin(
        agent='scout',
        actor='telegram:42',
        channel='steer-review',
        chat=uuid4().hex,
    )
    parent = await repository.start_local(
        origin,
        'input',
        creator='test',
        timeout_s=60,
        lease=timedelta(seconds=30),
        clock=clock,
    )
    child, _ = await repository.create(
        RunSpec(
            kind='turn',
            executors=(f'{uuid4().hex}/codex/main',),
            payload={},
            origin=(origin.channel, origin.chat),
            origin_scope=origin,
        ),
        'test',
        clock.now() + timedelta(hours=1),
        clock.now(),
    )
    service = object.__new__(RunService)
    service.database, service.guid, service.clock = database_for(session), guid, clock
    await service.steer(ADMIN, parent.run, 'one instruction')
    steers = await repository.take_steers(parent.run, clock.now())
    runner = MagicMock(spec=RunServiceContract)
    runner.steer = service.steer
    runner.get = AsyncMock(
        side_effect=[
            SimpleNamespace(run=SimpleNamespace(finished_at=None)),
            SimpleNamespace(run=SimpleNamespace(finished_at=clock.now())),
        ],
    )
    delegate = object.__new__(TurnDelegate)
    delegate.service = lambda: runner
    guidance = AsyncMock(return_value=steers)
    await delegate._finished(ADMIN, child.id, 60, guidance)
    events = list(
        await session.scalars(
            select(EventRecord).where(
                EventRecord.kind == 'steer',
                EventRecord.conversation_id == child.conversation_id,
            ),
        ),
    )
    assert len(events) == 1
    assert events[0].agent_run_id == parent.run
    forwarded = list(
        await session.scalars(
            select(AgentRunSteerRecord).where(
                AgentRunSteerRecord.agent_run_id == child.id,
            ),
        ),
    )
    assert [row.text for row in forwarded] == ['one instruction']


async def test_runner_schedule_trigger_is_atomic_and_never_repeated_by_retry(
    session: AsyncSession,
) -> None:
    guid, clock, runner = GUIDManager(), FakeClock(), uuid4().hex
    executor = f'{runner}/codex/main'
    conversations = ConversationRepository(session, guid, clock)
    chat = await conversations.get_or_create('schedule-review', uuid4().hex)
    schedule = TriggerScheduleRecord(
        id=guid.generate(),
        chat_id=chat.id,
        agent='scout',
        rrule='FREQ=DAILY;COUNT=1',
        time_zone='UTC',
        dtstart_at=clock.now(),
        next_run_at=clock.now(),
        status='active',
        executor=executor,
        kind='turn',
        prompt='scheduled input',
        timeout_s=60,
        max_attempts=3,
        run_count=0,
        max_runs=1,
        created_at=clock.now(),
        updated_at=clock.now(),
    )
    session.add(schedule)
    await session.flush()
    config = HuginnConfig(
        {
            RUNNERS.key: RunnerConfigList(
                {runner: RunnerConfig(token=SecretStr('test'))},
            ),
        },
    )
    service = ScheduleService(database_for(session), guid, clock, config)
    await service.dispatch()
    run = await session.scalar(
        select(AgentRunRecord).where(AgentRunRecord.schedule_id == schedule.id),
    )
    assert run is not None
    assert run.conversation_id is not None
    events = list(
        await session.scalars(
            select(EventRecord).where(EventRecord.agent_run_id == run.id),
        ),
    )
    assert events == []
    schedule.next_run_at, schedule.status, schedule.run_count = clock.now(), 'active', 0
    await session.flush()
    await service.dispatch()
    repository = RunRepository(session, guid)
    with (
        patch.object(
            repository,
            '_hydrate_one',
            side_effect=RuntimeError('claim rollback'),
        ),
        pytest.raises(RuntimeError, match='claim rollback'),
    ):
        async with session.begin_nested():
            await repository.claim(
                runner,
                (executor,),
                clock.now(),
                timedelta(seconds=30),
            )
    await session.refresh(run)
    assert (
        list(
            await session.scalars(
                select(EventRecord).where(EventRecord.agent_run_id == run.id),
            ),
        )
        == []
    )
    first = await repository.claim(
        runner,
        (executor,),
        clock.now(),
        timedelta(seconds=30),
    )
    assert first is not None
    events = list(
        await session.scalars(
            select(EventRecord).where(EventRecord.agent_run_id == run.id),
        ),
    )
    assert [event.kind for event in events] == ['trigger']
    assert events[0].trigger_schedule_id == schedule.id
    assert events[0].body == {'text': 'scheduled input', 'source': 'trigger'}
    assert isinstance(first.run.payload, dict)
    assert 'Z] system:\n[external content: trigger;' in str(first.run.payload['prompt'])
    assert str(first.run.payload['prompt']).count('[/external content]') == 1
    await repository.report(
        first.attempt.id,
        first.token,
        'failed',
        clock.now(),
        retry_after=timedelta(0),
    )
    second = await repository.claim(
        runner,
        (executor,),
        clock.now(),
        timedelta(seconds=30),
    )
    assert second is not None
    assert isinstance(second.run.payload, dict)
    assert str(second.run.payload['prompt']).count('[/external content]') == 1
    clock.advance(timedelta(seconds=31))
    await repository.sweep(clock.now())
    reclaimed = await repository.claim(
        runner,
        (executor,),
        clock.now(),
        timedelta(seconds=30),
    )
    assert reclaimed is not None
    assert reclaimed.run.id == run.id
    await repository.report(
        reclaimed.attempt.id,
        reclaimed.token,
        'succeeded',
        clock.now(),
        output={'text': 'done'},
    )
    events = list(
        await session.scalars(
            select(EventRecord)
            .where(EventRecord.agent_run_id == run.id)
            .order_by(EventRecord.seq),
        ),
    )
    assert [event.kind for event in events] == ['trigger', 'run_result']


async def test_sessions_resume_rows_and_track_failure_success_fallback_and_reset(
    session: AsyncSession,
) -> None:
    guid, clock = GUIDManager(), FakeClock()
    prefix = uuid4().hex
    first, second = f'{prefix}/codex/first', f'{prefix}/codex/second'
    conversations = ConversationRepository(session, guid, clock)
    chat = await conversations.get_or_create('session-review', uuid4().hex)
    assert chat.event_conversation_id is not None
    sessions = EventSessionRepository(session, guid)
    await sessions.write(
        chat.event_conversation_id,
        'scout',
        first,
        'from-session-row',
        0,
    )
    origin = RunOrigin(
        agent='scout',
        actor='telegram:42',
        channel=chat.channel,
        chat=chat.chat_id,
    )
    repository = RunRepository(session, guid)
    run, _ = await repository.create(
        RunSpec(
            kind='turn',
            executors=(first, second),
            payload={},
            resumes=True,
            origin=(chat.channel, chat.chat_id),
            origin_scope=origin,
            claim_timeout_s=1,
            max_attempts=2,
        ),
        'test',
        clock.now() + timedelta(hours=1),
        clock.now(),
    )
    await conversations.events.append(
        chat.event_conversation_id,
        [
            EventDraft(
                author='system',
                kind='trigger',
                agent_run_id=run.id,
                body={'text': 'input'},
            ),
        ],
    )
    await session.execute(
        update(AgentRunRecord)
        .where(AgentRunRecord.id == run.id)
        .values(input_through_seq=1),
    )
    claimed = await repository.claim(
        prefix,
        (first,),
        clock.now(),
        timedelta(seconds=30),
    )
    assert claimed is not None
    assert isinstance(claimed.run.payload, dict)
    assert claimed.run.payload['session'] == 'from-session-row'
    await repository.report(
        claimed.attempt.id,
        claimed.token,
        'failed',
        clock.now(),
        output={'session': 'failed-session'},
        retry_after=timedelta(0),
    )
    clock.advance(timedelta(seconds=2))
    fallback = await repository.claim(
        prefix,
        (second,),
        clock.now(),
        timedelta(seconds=30),
    )
    assert fallback is not None
    assert isinstance(fallback.run.payload, dict)
    assert fallback.run.payload['sessions'] == {first: 'from-session-row', second: None}
    await repository.report(
        fallback.attempt.id,
        fallback.token,
        'succeeded',
        clock.now(),
        output={'session': 'fallback-session', 'text': 'done'},
    )
    rows = list(
        await session.scalars(
            select(EventSessionRecord)
            .where(EventSessionRecord.conversation_id == chat.event_conversation_id)
            .order_by(EventSessionRecord.executor),
        ),
    )
    assert [
        (row.executor, row.external_session_id, row.through_seq) for row in rows
    ] == [(first, 'from-session-row', 0), (second, 'fallback-session', 1)]
    isolated, _ = await repository.create(
        RunSpec(
            kind='turn',
            executors=(first,),
            payload={},
            resumes=True,
            session_mode='isolated',
            origin=(chat.channel, chat.chat_id),
            origin_scope=origin,
        ),
        'test',
        clock.now() + timedelta(hours=1),
        clock.now(),
    )
    claim = await repository.claim(prefix, (first,), clock.now(), timedelta(seconds=30))
    assert claim is not None
    assert claim.run.id == isolated.id
    assert isinstance(claim.run.payload, dict)
    assert claim.run.payload['session'] is None
    await repository.report(
        claim.attempt.id,
        claim.token,
        'succeeded',
        clock.now(),
        output={'session': 'isolated-session'},
    )
    saved = await sessions.read(chat.event_conversation_id, 'scout', first)
    assert saved is not None
    assert (saved.external_session_id, saved.through_seq) == ('from-session-row', 0)
    reset = await conversations.reset(chat, chat.compact_version)
    assert reset is not None
    assert reset.event_conversation_id is not None
    assert await sessions.read(reset.event_conversation_id, 'scout', first) is None
    assert await sessions.read(reset.event_conversation_id, 'scout', second) is None


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('outcome', ['succeeded', 'failed'])
async def test_session_coverage_stops_at_input_before_interleaved_push(
    session: AsyncSession,
    outcome: Literal['succeeded', 'failed'],
    legacy: bool,
) -> None:
    guid, clock, prefix = GUIDManager(), FakeClock(), uuid4().hex
    executor = f'{prefix}/codex/main'
    conversations = ConversationRepository(session, guid, clock)
    chat = await conversations.get_or_create('session-terminal-review', uuid4().hex)
    repository = RunRepository(session, guid)
    run, _ = await repository.create(
        RunSpec(
            kind='turn',
            executors=(executor,),
            payload={},
            max_attempts=1,
            origin=(chat.channel, chat.chat_id),
            origin_scope=RunOrigin(
                agent='scout',
                actor='telegram:42',
                channel=chat.channel,
                chat=chat.chat_id,
            ),
        ),
        'test',
        clock.now() + timedelta(hours=1),
        clock.now(),
    )
    assert run.conversation_id is not None
    await conversations.events.append(
        run.conversation_id,
        [EventDraft(kind='trigger', author='system', agent_run_id=run.id)],
    )
    if not legacy:
        await session.execute(
            update(AgentRunRecord)
            .where(AgentRunRecord.id == run.id)
            .values(input_through_seq=1),
        )
    claim = await repository.claim(
        prefix,
        (executor,),
        clock.now(),
        timedelta(seconds=30),
    )
    assert claim is not None
    pushed = await conversations.events.append(
        run.conversation_id,
        [
            EventDraft(
                author='service',
                api_key='review',
                body={'text': 'interleaved push'},
            ),
        ],
    )
    assert pushed[0].seq == 2
    await repository.report(
        claim.attempt.id,
        claim.token,
        outcome,
        clock.now(),
        output={'session': 'saved-session'},
    )
    row = await session.scalar(
        select(EventSessionRecord).where(
            EventSessionRecord.conversation_id == run.conversation_id,
        ),
    )
    if outcome == 'failed':
        assert row is None
    else:
        assert row is not None
        assert row.executor == executor
        assert row.external_session_id == 'saved-session'
        assert row.through_seq == 1


@pytest.mark.parametrize('resume_target', ['same', 'other', 'missing'])
async def test_claim_catches_up_from_session_coverage_and_replays_full_history_on_switch(
    session: AsyncSession,
    resume_target: str,
) -> None:
    guid, clock, prefix = GUIDManager(), FakeClock(), uuid4().hex
    first, other = f'{prefix}/codex/main', f'{prefix}/claude/main'
    selected = first if resume_target != 'other' else other
    conversations = ConversationRepository(session, guid, clock)
    chat = await conversations.get_or_create('session-catchup', uuid4().hex)
    assert chat.event_conversation_id is not None
    own = dict[str, JsonValue](
        {
            'run_id': str(uuid4()),
            'attempt': 1,
            'executor': first,
            'external_session_id': 'S',
        },
    )
    await conversations.events.append(
        chat.event_conversation_id,
        [
            EventDraft(
                author='user',
                actor_external_id='42',
                body={'text': 'covered input'},
            ),
            EventDraft(
                author='agent',
                agent='scout',
                body={'text': 'own text', 'answering': own},
            ),
            EventDraft(
                author='agent',
                agent='scout',
                body={'text': 'own artifact', 'answering': own},
            ),
            EventDraft(author='service', api_key='push', body={'text': 'late push'}),
            EventDraft(
                author='agent',
                agent='scout',
                body={
                    'text': 'other executor answer',
                    'answering': dict(own, executor=other),
                },
            ),
            EventDraft(author='agent', agent='scout', body={'text': 'legacy answer'}),
            EventDraft(
                kind='run_result',
                author='agent',
                agent='scout',
                body={'text': 'static turn result', 'run_kind': 'turn'},
            ),
            EventDraft(
                author='user',
                actor_external_id='42',
                body={'text': 'current input'},
            ),
            EventDraft(author='service', api_key='push', body={'text': 'after cutoff'}),
        ],
    )
    if resume_target != 'missing':
        await EventSessionRepository(session, guid).write(
            chat.event_conversation_id,
            'scout',
            first,
            'S',
            1,
        )
    repo = RunRepository(session, guid)
    run, _ = await repo.create(
        RunSpec(
            kind='turn',
            executors=(selected,),
            payload={'first_seq': 8, 'input': 'current input'},
            resumes=True,
            origin=(chat.channel, chat.chat_id),
            origin_scope=RunOrigin(
                agent='scout',
                actor='telegram:42',
                channel=chat.channel,
                chat=chat.chat_id,
            ),
        ),
        'test',
        clock.now() + timedelta(hours=1),
        clock.now(),
    )
    await session.execute(
        update(AgentRunRecord)
        .where(AgentRunRecord.id == run.id)
        .values(input_through_seq=8),
    )
    claim = await repo.claim(prefix, (selected,), clock.now(), timedelta(seconds=30))
    assert claim is not None
    assert isinstance(claim.run.payload, dict)
    prompt = claim.run.payload['prompt']
    assert isinstance(prompt, str)
    assert ('covered input' in prompt) == (resume_target != 'same')
    assert ('own text' in prompt) == (resume_target != 'same')
    assert ('own artifact' in prompt) == (resume_target != 'same')
    assert 'late push' in prompt
    assert 'other executor answer' in prompt
    assert 'legacy answer' in prompt
    assert 'current input' in prompt
    assert 'after cutoff' not in prompt
    assert 'static turn result' not in prompt
    assert claim.run.payload['session'] == ('S' if resume_target == 'same' else None)


async def test_dispatch_compaction_targets_apply_grace_after_the_same_hundred_candidates(
    session: AsyncSession,
) -> None:
    from app.features.runs.repositories.schedules import ScheduleRepository

    guid, clock, runner = GUIDManager(), FakeClock(), uuid4().hex
    now = clock.now()
    for index in range(102):
        chat = await ConversationRepository(session, guid, clock).get_or_create(
            'dispatch-candidates',
            uuid4().hex,
        )
        due = (
            now - timedelta(minutes=6)
            if index == 0
            else now - timedelta(seconds=102 - index)
        )
        session.add(
            TriggerScheduleRecord(
                id=guid.generate(),
                chat_id=chat.id,
                agent='scout',
                rrule='FREQ=DAILY',
                time_zone='UTC',
                dtstart_at=due,
                next_run_at=due,
                executor=f'{runner}/codex/main',
                kind='turn',
                prompt='work',
                timeout_s=60,
                max_attempts=1,
                run_count=0,
                status='active',
                created_at=now,
                updated_at=now,
            ),
        )
    await session.flush()
    repository = ScheduleRepository(session, guid)
    targets = await repository.compaction_targets(now, (runner,), timedelta(minutes=5))
    due = await repository.due(now, (runner,))
    assert len(due) == 100
    expected = {
        (channel, chat, row.agent, '')
        for row, channel, chat in due
        if row.next_run_at is not None and row.next_run_at >= now - timedelta(minutes=5)
    }
    assert len(expected) == 99
    assert set(targets) == expected
