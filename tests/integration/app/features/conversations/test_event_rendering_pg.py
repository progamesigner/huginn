from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ReplyArtifact
from app.contracts.runs import RunOrigin
from app.features.agents.entities import RoutingPolicy, TurnPrompt, TurnRequest
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories import ConversationRepository
from app.features.conversations.sources.sqlalchemy import EventBlobRecord, EventRecord
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.runs.locals import LocalRuns
from lib.guid import GUIDManager
from lib.llm import TextSegment, ToolCallSegment, ToolResultSegment
from lib.temporal import ClockManager
from tests.helpers.conversation_events import read_history
from tests.helpers.records import mapped_tables
from tests.integration.app.features.conversations.test_transcript_store_pg import _store
from tests.integration.app.features.runs.test_event_writers_pg import database_for

pytestmark = pytest.mark.integration


@pytest.fixture(scope='module', autouse=True)
def _models() -> None:
    mapped_tables()


async def test_rendered_history_tool_audit_and_answer_provenance(
    session: AsyncSession,
) -> None:
    guid, clock = GUIDManager(), ClockManager()
    account = UserRecord(
        id=guid.generate(),
        handle=uuid4().hex,
        display_name='Han',
        time_zone='Asia/Taipei',
        created_at=clock.now(),
        updated_at=clock.now(),
    )
    session.add(account)
    await session.flush()
    database = database_for(session)
    store = _store(database)
    request = TurnRequest(
        channel='render-pg',
        chat=uuid4().hex,
        policy=RoutingPolicy(agent='scout'),
        prompts=(
            TurnPrompt(
                text='hello',
                actor='actor',
                account=str(account.id),
                display_name='stale name',
            ),
        ),
    )
    origin = RunOrigin(
        agent='scout',
        actor='actor',
        channel=request.channel,
        chat=request.chat,
        account=str(account.id),
    )
    first = await store.start(
        request,
        'scout',
        origin=origin,
        timeout_s=60,
        runs=LocalRuns(database, guid, clock),
    )
    assert first.input_headers[0].startswith('<message at="')
    assert '+08:00"/>' in first.input_headers[0]
    assert first.time_zone == 'Asia/Taipei'
    calls = (ToolCallSegment(id='call', name='fetch', arguments='中' * 30000),)
    await store.tool_events(first, 'scout', calls, None, ())
    blob = await store.blobs.save('application/pdf', b'pdf', kind='document')
    artifact = ReplyArtifact(
        blob=str(blob.id),
        kind='document',
        mime='application/pdf',
        size=3,
        data=b'pdf',
    )
    await store.tool_events(
        first,
        'scout',
        calls,
        (ToolResultSegment(tool_call_id='call', content='中' * 30000),),
        ((artifact,),),
    )
    answering = {
        'provider': None,
        'model': 'model',
        'executor': 'machine/codex/main',
        'run_id': str(uuid4()),
        'attempt': 2,
        'external_session_id': 'session-1',
    }
    await store.output(
        first.model_copy(update={'answering': answering}),
        'scout',
        'answer',
    )
    second = await store.start(
        request.model_copy(
            update={
                'prompts': (
                    TurnPrompt(text='next', actor='guest', display_name='Guest'),
                ),
            },
        ),
        'scout',
        origin=origin,
        timeout_s=60,
    )
    texts = [
        segment.text
        for message in second.history
        for segment in message.segments
        if isinstance(segment, TextSegment)
    ]
    assert len(texts) == 2
    assert texts[0].startswith('<message at="')
    assert texts[0].endswith('/>\nhello')
    assert texts[1] == 'answer'
    assert second.first_seq == 5
    events = list(
        await session.scalars(
            select(EventRecord)
            .where(EventRecord.conversation_id == first.conversation_id)
            .order_by(EventRecord.seq),
        ),
    )
    call, result, answer = events[1:4]
    assert (call.kind, result.kind) == ('tool_call', 'tool_result')
    assert call.agent_run_id == result.agent_run_id == first.run_id
    assert isinstance(call.body, dict)
    assert isinstance(result.body, dict)
    assert isinstance(answer.body, dict)
    assert call.body['truncated']
    assert result.body['truncated']
    assert isinstance(result.body['result'], str)
    assert len(result.body['result'].encode()) <= 65536
    assert answer.body['answering'] == answering
    assert (
        await session.scalar(
            select(EventBlobRecord.blob_id).where(
                EventBlobRecord.event_id == result.id,
            ),
        )
        == blob.id
    )
    assert answer.body['text'] == 'answer'


async def test_run_result_eligibility_is_static_before_later_agent_messages(
    session: AsyncSession,
) -> None:
    repository = ConversationRepository(session, GUIDManager(), ClockManager())
    chat = await repository.get_or_create('render-static-pg', uuid4().hex)
    assert chat.event_conversation_id is not None
    await repository.events.append(
        chat.event_conversation_id,
        [
            EventDraft(
                author='agent',
                agent='scout',
                kind='run_result',
                body={'run_kind': 'turn', 'text': 'duplicate', 'status': 'succeeded'},
            ),
            EventDraft(
                author='agent',
                agent='worker',
                kind='run_result',
                body={
                    'run_kind': 'prompt',
                    'text': 'background result',
                    'status': 'succeeded',
                },
            ),
            EventDraft(author='agent', agent='scout', body={'text': 'other reply'}),
        ],
    )
    database = database_for(session)
    before = await read_history(database, chat.channel, chat.chat_id)
    assert len(before) == 2
    await repository.events.append(
        chat.event_conversation_id,
        [EventDraft(author='agent', agent='scout', body={'text': 'later reply'})],
    )
    after = await read_history(database, chat.channel, chat.chat_id)
    assert after[:2] == before


async def test_identical_inputs_keep_each_accounts_display_name(
    session: AsyncSession,
) -> None:
    guid, clock = GUIDManager(), ClockManager()
    accounts = [
        UserRecord(
            id=guid.generate(),
            handle=uuid4().hex,
            display_name=name,
            time_zone=zone,
            created_at=clock.now(),
            updated_at=clock.now(),
        )
        for name, zone in (('First', 'UTC'), ('Second', 'Asia/Taipei'))
    ]
    session.add_all(accounts)
    await session.flush()
    store = _store(database_for(session))
    request = TurnRequest(
        channel='render-batch-pg',
        chat=uuid4().hex,
        policy=RoutingPolicy(agent='scout'),
        group=True,
        prompts=tuple(
            TurnPrompt(text='same', actor='actor', account=str(account.id))
            for account in accounts
        ),
    )
    started = await store.start(
        request,
        'scout',
        origin=RunOrigin(
            agent='scout',
            actor='actor',
            channel=request.channel,
            chat=request.chat,
        ),
        timeout_s=60,
    )
    assert 'from="First"/>' in started.input_headers[0]
    assert 'from="Second"/>' in started.input_headers[1]
    assert started.time_zone == 'Asia/Taipei'


@pytest.mark.parametrize('complete', [True, False])
async def test_all_output_artifacts_keep_answering_provenance(
    session: AsyncSession,
    complete: bool,
) -> None:
    from app.features.agents.entities import TranscriptExecution

    repository = ConversationRepository(session, GUIDManager(), ClockManager())
    chat = await repository.get_or_create('render-artifact-provenance', uuid4().hex)
    assert chat.event_conversation_id is not None
    store = _store(database_for(session))
    blob = await store.blobs.save('application/pdf', b'pdf', kind='document')
    artifact = ReplyArtifact(
        blob=str(blob.id),
        kind='document',
        mime='application/pdf',
        size=3,
        data=b'pdf',
    )
    provenance = {
        'run_id': str(uuid4()),
        'attempt': 2,
        'executor': 'machine/codex/main',
        'external_session_id': 'S',
        'model': 'chosen',
    }
    execution = TranscriptExecution.model_validate(
        {
            'conversation_id': chat.event_conversation_id,
            'first_seq': 1,
            'answering': provenance,
        },
    )
    await store.output(
        execution,
        'scout',
        'partial' if not complete else 'done',
        (artifact, artifact),
        complete=complete,
    )
    events = list(
        await session.scalars(
            select(EventRecord)
            .where(EventRecord.conversation_id == chat.event_conversation_id)
            .order_by(EventRecord.seq),
        ),
    )
    assert len(events) == 3
    for event in events:
        assert event.kind == 'message'
        assert isinstance(event.body, dict)
        assert event.body['answering'] == provenance


@pytest.mark.parametrize('source', [None, 'trigger'])
async def test_prompt_source_controls_event_trust_independently_of_actor(
    session: AsyncSession,
    source: str | None,
) -> None:
    prompt = TurnPrompt.model_validate(
        {'text': 'payload', 'actor': 'trigger:spoof', 'source': source},
    )
    request = TurnRequest(
        channel='render-source-pg',
        chat=uuid4().hex,
        policy=RoutingPolicy(agent='scout'),
        prompts=(prompt,),
    )
    store = _store(database_for(session))
    started = await store.start(
        request,
        'scout',
        origin=RunOrigin(
            agent='scout',
            actor=prompt.actor,
            channel=request.channel,
            chat=request.chat,
        ),
        timeout_s=60,
    )
    event = await session.scalar(
        select(EventRecord).where(
            EventRecord.conversation_id == started.conversation_id,
        ),
    )
    assert event is not None
    assert event.kind == ('trigger' if source is not None else 'message')
    assert event.author == ('system' if source is not None else 'user')


async def test_trailing_empty_inputs_do_not_change_previous_visible_time(
    session: AsyncSession,
) -> None:
    from datetime import UTC, datetime

    repository = ConversationRepository(session, GUIDManager(), ClockManager())
    chat = await repository.get_or_create('render-visible-input-pg', uuid4().hex)
    assert chat.event_conversation_id is not None
    before = datetime(2026, 1, 1, tzinfo=UTC)
    await repository.events.append(
        chat.event_conversation_id,
        [
            EventDraft(
                author='agent',
                agent='scout',
                body={'text': 'previous'},
                occurred_at=before,
            ),
        ],
    )
    request = TurnRequest(
        channel=chat.channel,
        chat=chat.chat_id,
        policy=RoutingPolicy(agent='scout'),
        prompts=(
            TurnPrompt(text='visible', actor='user'),
            TurnPrompt(text='', actor='user'),
        ),
    )
    store = _store(database_for(session))
    started = await store.start(
        request,
        'scout',
        origin=RunOrigin(
            agent='scout',
            actor='user',
            channel=chat.channel,
            chat=chat.chat_id,
        ),
        timeout_s=60,
    )
    assert started.previous_at == before


@pytest.mark.parametrize('default_zone', [None, 'Asia/Taipei'])
async def test_transcript_start_uses_utc_when_defaults_are_unregistered(
    session: AsyncSession,
    default_zone: str | None,
) -> None:
    from app.core.config.registry import HuginnConfig
    from app.features.agents.config import DefaultsConfig

    store = _store(database_for(session))
    if default_zone is not None:
        store.config = HuginnConfig(
            sections={
                **store.config.sections,
                'defaults': DefaultsConfig(time_zone=default_zone),
            },
        )
    else:
        assert 'defaults' not in store.config.sections
    request = TurnRequest(
        channel='render-optional-defaults',
        chat=uuid4().hex,
        policy=RoutingPolicy(agent='scout'),
        prompts=(TurnPrompt(text='anonymous input', actor='guest'),),
    )
    execution = await store.start(
        request,
        'scout',
        origin=RunOrigin(
            agent='scout',
            actor='guest',
            channel=request.channel,
            chat=request.chat,
        ),
        timeout_s=60,
    )
    assert execution.time_zone == (default_zone or 'UTC')
    assert execution.first_seq == execution.last_input_seq == 1
