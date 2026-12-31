import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import override
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, update

from app.contracts.channels import ReplyArtifact
from app.contracts.runs import CardQueueContract, RunClaim, RunOrigin
from app.core.config.registry import HuginnConfig
from app.features.agents.config import AgentConfig, AgentConfigList
from app.features.agents.entities import (
    PromptAttachment,
    RoutingContext,
    RoutingPolicy,
    TranscriptExecution,
    TurnPrompt,
    TurnRequest,
)
from app.features.blobs.config import BlobsConfig
from app.features.blobs.contracts import BlobServiceContract
from app.features.blobs.services import BlobService
from app.features.blobs.sources.sqlalchemy import BlobRecord
from app.features.conversations.config import CompactionConfig
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories import ConversationRepository
from app.features.conversations.services import (
    ConversationTranscriptStore,
)
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventBlobRecord,
    EventRecord,
)
from app.features.identities.sources.sqlalchemy import UserRecord
from app.features.runs.locals import LocalRuns
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.database import DatabaseContract, DatabaseManager
from lib.guid import GUIDManager
from lib.llm import (
    LLMClient,
    LLMContract,
    Message,
    ModelRef,
    ProviderConfig,
    TextChunk,
    TextSegment,
)
from lib.temporal import ClockManager
from tests.helpers.conversation_events import read_history
from tests.helpers.logging import make_logger
from tests.unit.app.features.agents.test_agent_runner import FakeLLM
from tests.unit.app.features.subagents.test_subagents import Models

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

_PHOTO = b'\xff\xd8\xff\xe0 not really a jpeg'
_VOICE = b'OggS not really an ogg'
_CHART = b'\x89PNG not really a png'


def _chart(blob: str) -> ReplyArtifact:
    return ReplyArtifact(
        blob=blob,
        kind='image',
        mime='image/png',
        size=len(_CHART),
        data=_CHART,
        name='chart.png',
    )


_CHAT = '42'


@pytest.fixture(autouse=True)
async def isolated_chat(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[None]:
    monkeypatch.setitem(globals(), '_CHAT', uuid4().hex)
    yield
    database = DatabaseManager({None: database_url})
    try:
        async with database.transaction() as session:
            await session.execute(
                delete(ConversationRecord).where(
                    ConversationRecord.channel == 'support_bot',
                    ConversationRecord.chat_id == _CHAT,
                ),
            )
            await session.execute(delete(UserRecord).where(UserRecord.handle == _CHAT))
    finally:
        await database.dispose()


class NoModels(LLMContract):
    @override
    def client_for(self, ref: ModelRef) -> LLMClient | None:
        return None

    @override
    def provider_for(self, ref: ModelRef) -> ProviderConfig | None:
        return None


def _store(
    database: DatabaseContract,
    models: LLMContract | None = None,
) -> ConversationTranscriptStore:
    return ConversationTranscriptStore(
        database,
        GUIDManager(),
        ClockManager(),
        models or NoModels(),
        HuginnConfig(
            sections={
                'blobs': BlobsConfig(),
                'compaction': CompactionConfig(),
                'agents': AgentConfigList(
                    {'scout': AgentConfig(description='d', instructions='i')},
                ),
            },
        ),
        BlobService(database, GUIDManager(), ClockManager()),
        logger=make_logger(),
    )


def _prompt(text: str) -> TurnPrompt:
    return TurnPrompt(text=text, actor='user:1')


def _photo(
    hint: str = '[image: image/jpeg 8x8]',
    data: bytes = _PHOTO,
) -> PromptAttachment:
    return PromptAttachment(
        kind='image',
        mime='image/jpeg',
        reference='file-1',
        unique='unique-1',
        data=data,
        hint=hint,
    )


def _history_body(text: str) -> str:
    if text.startswith('<external '):
        lines = text.splitlines()
        return '\n'.join(lines[1:-1]) if len(lines) >= 2 else ''
    if text.startswith('<message '):
        return text.split('\n', 1)[1] if '\n' in text else ''
    return text


def _texts(messages: Sequence[Message]) -> list[tuple[str, str]]:
    return [
        (message.role, _history_body(segment.text))
        for message in messages
        for segment in message.segments
        if isinstance(segment, TextSegment)
    ]


def _request(*prompts: TurnPrompt) -> TurnRequest:
    return TurnRequest(
        channel='support_bot',
        chat=_CHAT,
        policy=RoutingPolicy(agent='scout'),
        prompts=tuple(prompts),
    )


async def _assert_retry_session_coverage(
    database: DatabaseContract,
    execution: TranscriptExecution,
    channel: str,
    chat: str,
    expected: tuple[str, ...] = (),
) -> None:
    from datetime import timedelta

    from app.features.conversations.repositories.sessions import EventSessionRepository
    from app.features.conversations.sources.sqlalchemy import EventSessionRecord
    from app.features.runs.entities import RunSpec
    from app.features.runs.repositories import RunRepository

    guid, clock, runner = GUIDManager(), ClockManager(), uuid4().hex
    executor = f'{runner}/codex/main'
    assert execution.run_id is not None
    assert execution.last_input_seq > 0
    async with database.transaction() as session:
        parent = await session.get(AgentRunRecord, execution.run_id)
        assert parent is not None
        assert parent.input_through_seq == execution.last_input_seq
        await EventSessionRepository(session, guid).write(
            execution.conversation_id,
            'scout',
            executor,
            'old-session',
            execution.first_seq - 1,
        )
        repository = RunRepository(session, guid)
        child, _ = await repository.create(
            RunSpec(
                kind='turn',
                executors=(executor,),
                payload={'prompt': 'retry', 'first_seq': execution.first_seq},
                resumes=True,
                origin=(channel, chat),
                origin_scope=RunOrigin(
                    agent='scout',
                    actor='test',
                    channel=channel,
                    chat=chat,
                    run_id=execution.run_id,
                    run_claim=execution.claim,
                    conversation_id=execution.conversation_id,
                ),
            ),
            'test',
            None,
            clock.now(),
        )
        claimed = await repository.claim(
            runner,
            (executor,),
            clock.now(),
            timedelta(seconds=30),
        )
        assert claimed is not None
        assert claimed.run.id == child.id
        if expected:
            assert isinstance(claimed.run.payload, dict)
            prompt = str(claimed.run.payload['prompt'])
            positions = [prompt.index(text) for text in expected]
            assert positions == sorted(positions)
            assert 'legacy duplicate' not in prompt
        await repository.report(
            claimed.attempt.id,
            claimed.token,
            'succeeded',
            clock.now(),
            output={'session': 'new-session', 'text': 'done'},
        )
        row = await session.scalar(
            select(EventSessionRecord).where(
                EventSessionRecord.conversation_id == execution.conversation_id,
                EventSessionRecord.executor == executor,
            ),
        )
        assert row is not None
        assert row.through_seq == execution.last_input_seq
        assert row.external_session_id == 'new-session'
        if expected:
            events = await ConversationRepository(session, guid, clock).events.append(
                execution.conversation_id,
                [
                    EventDraft(
                        author='service',
                        api_key='push',
                        body={'text': 'follow-up push'},
                    ),
                    EventDraft(
                        author='user',
                        actor_external_id='test',
                        body={'text': 'next input'},
                    ),
                ],
            )
            following, _ = await repository.create(
                RunSpec(
                    kind='turn',
                    executors=(executor,),
                    payload={'first_seq': events[-1].seq},
                    resumes=True,
                    origin=(channel, chat),
                    origin_scope=RunOrigin(
                        agent='scout',
                        actor='test',
                        channel=channel,
                        chat=chat,
                    ),
                ),
                'test',
                None,
                clock.now(),
            )
            await session.execute(
                update(AgentRunRecord)
                .where(AgentRunRecord.id == following.id)
                .values(input_through_seq=events[-1].seq),
            )
            resumed = await repository.claim(
                runner,
                (executor,),
                clock.now(),
                timedelta(seconds=30),
            )
            assert resumed is not None
            assert isinstance(resumed.run.payload, dict)
            assert resumed.run.payload['session'] == 'new-session'
            text = str(resumed.run.payload['prompt'])
            assert 'follow-up push' in text
            assert 'next input' in text
            assert all(part not in text for part in expected)
            await repository.report(
                resumed.attempt.id,
                resumed.token,
                'succeeded',
                clock.now(),
                output={'session': 'new-session'},
            )


async def test_start_commits_input_and_run_before_output_and_cuts_off_history(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    try:
        store = _store(database)
        runs = LocalRuns(database, GUIDManager(), ClockManager())
        origin = RunOrigin(
            agent='scout',
            actor='user:1',
            channel='support_bot',
            chat=_CHAT,
        )
        first = await store.start(
            _request(_prompt('input')),
            'scout',
            origin=origin,
            timeout_s=60,
            runs=runs,
        )
        assert first.history == ()
        assert first.first_seq == 1
        recent, _ = await store.recent_turns('support_bot', _CHAT, 10)
        assert recent[0].agent == 'scout'
        assert recent[0].answer == ''
        async with database.transaction() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(AgentRunRecord)
                    .where(AgentRunRecord.conversation_id == first.conversation_id),
                )
                == 1
            )
            repository = ConversationRepository(session, GUIDManager(), ClockManager())
            await repository.events.append(
                first.conversation_id,
                [EventDraft(author='service', api_key='key', body={'text': 'push'})],
            )
        await store.output(first, 'scout', 'answer')
        second = await store.start(
            _request(_prompt('next')),
            'scout',
            origin=origin,
            timeout_s=60,
            runs=runs,
        )
        assert _texts(second.history) == [
            ('user', 'input'),
            ('assistant', 'push'),
            ('assistant', 'answer'),
        ]
        assert second.first_seq == 4
        assert _texts(first.history) == []
    finally:
        await database.dispose()


async def test_failed_input_start_rolls_back_run_blobs_and_events(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    try:
        store = _store(database)
        store.blobs = AsyncMock(spec=BlobServiceContract)
        store.blobs.store.side_effect = RuntimeError('blob unavailable')
        origin = RunOrigin(
            agent='scout',
            actor='user:1',
            channel='support_bot',
            chat=_CHAT,
        )
        async with database.session() as session:
            before = {
                table: await session.scalar(select(func.count()).select_from(table))
                for table in (AgentRunRecord, EventRecord, BlobRecord)
            }
        with pytest.raises(RuntimeError, match='blob unavailable'):
            await store.start(
                _request(
                    TurnPrompt(text='input', actor='user:1', attachments=(_photo(),)),
                ),
                'scout',
                origin=origin,
                timeout_s=60,
                runs=LocalRuns(database, GUIDManager(), ClockManager()),
            )
        async with database.session() as session:
            for record in (AgentRunRecord, EventRecord, BlobRecord):
                assert (
                    await session.scalar(select(func.count()).select_from(record))
                    == before[record]
                )
    finally:
        await database.dispose()


async def test_media_and_extracted_document_blobs_have_fk_references(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    try:
        store = _store(database)
        prompt = TurnPrompt(
            text='',
            actor='telegram:42',
            attachments=(
                _photo(),
                PromptAttachment(
                    kind='document',
                    mime='application/pdf',
                    reference='pdf',
                    unique='pdf',
                    data=b'%PDF',
                    hint='document',
                    document_text='extracted text',
                ),
            ),
        )
        started = await store.start(
            _request(prompt),
            'scout',
            origin=RunOrigin(
                agent='scout',
                actor='telegram:42',
                channel='support_bot',
                chat=_CHAT,
            ),
            timeout_s=60,
        )
        assert started.history == ()
        async with database.session() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventBlobRecord)
                    .join(EventRecord, EventBlobRecord.event_id == EventRecord.id)
                    .where(EventRecord.conversation_id == started.conversation_id),
                )
                == 3
            )
            events = list(
                await session.scalars(
                    select(EventRecord)
                    .where(EventRecord.conversation_id == started.conversation_id)
                    .order_by(EventRecord.seq),
                ),
            )
            assert all(
                isinstance(event.body, dict)
                and 'blob' not in event.body
                and 'extracted_blob' not in event.body
                for event in events
            )
        async with database.session() as session:
            repository = ConversationRepository(session, GUIDManager(), ClockManager())
            chat = await repository.find_by_chat('support_bot', _CHAT)
            assert chat is not None
            assert len(await repository.load_document_blob_ids(chat)) == 1
        assert _texts(await read_history(database, 'support_bot', _CHAT)) == [
            ('user', '[image: image/jpeg 8x8]'),
        ]
    finally:
        await database.dispose()


async def test_a_routing_export_may_outlast_the_transaction_timeout(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('lib.database.manager._TRANSACTION_TIMEOUT', '1s')
    database = DatabaseManager({None: database_url})
    channel = f'export-{uuid4().hex}'
    try:
        async with database.transaction() as session:
            repository = ConversationRepository(session, GUIDManager(), ClockManager())
            chat = await repository.get_or_create(channel, _CHAT)
            assert chat.event_conversation_id is not None
            rows = await repository.events.append(
                chat.event_conversation_id,
                [
                    EventDraft(
                        author='user',
                        actor_external_id='1',
                        body={'text': 'hi'},
                    )
                    for _ in range(101)
                ],
            )
        exported = list[str]()
        async for sample in _store(database).routing_samples(
            channel,
            datetime(2000, 1, 1, tzinfo=UTC),
            1,
        ):
            if not exported:
                await asyncio.sleep(1.2)
            exported.append(sample.id)
        assert exported == [str(row.id) for row in rows]
    finally:
        await database.dispose()


async def test_late_output_stays_in_the_segment_where_execution_started(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    try:
        store = _store(database)
        origin = RunOrigin(
            agent='scout',
            actor='user:1',
            channel='support_bot',
            chat=_CHAT,
        )
        started = await store.start(
            _request(_prompt('old')),
            'scout',
            origin=origin,
            timeout_s=60,
            runs=LocalRuns(database, GUIDManager(), ClockManager()),
        )
        async with database.transaction() as session:
            repository = ConversationRepository(session, GUIDManager(), ClockManager())
            chat = await repository.get_or_create('support_bot', _CHAT)
            assert await repository.reset(chat, chat.compact_version) is not None
        await store.output(started, 'scout', 'late')
        assert await read_history(database, 'support_bot', _CHAT) == ()
        async with database.session() as session:
            rows = list(
                await session.scalars(
                    select(EventRecord)
                    .where(EventRecord.conversation_id == started.conversation_id)
                    .order_by(EventRecord.seq),
                ),
            )
            assert [
                event.body['text'] for event in rows if isinstance(event.body, dict)
            ] == ['old', 'late']
    finally:
        await database.dispose()


@pytest.mark.parametrize('agent', [None, 'scout'])
async def test_card_answer_waits_for_execution_and_uses_the_start_cutoff(
    database_url: str,
    agent: str | None,
) -> None:
    from uuid import uuid4

    from app.contracts.channels import InboundMessage
    from app.contracts.runs import ScheduledTurnContract
    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.identities.sources.sqlalchemy import UserRecord
    from app.features.interactions.entities import InteractionSpec, ResponseInput
    from app.features.interactions.services import InteractionService

    database = DatabaseManager({None: database_url})
    guid, clock = GUIDManager(), ClockManager()
    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.accepts = lambda _: True
    queue = AsyncMock(spec=CardQueueContract)
    service = InteractionService(
        lambda: database,
        guid,
        clock,
        lambda: None,
        logger=make_logger(),
        anchors=InteractionAnchorService(guid, clock),
        turns=lambda: turns,
        queue=lambda: queue,
    )
    account = uuid4()
    store = _store(database)
    try:
        async with database.transaction() as session:
            session.add(
                UserRecord(
                    id=account,
                    handle=_CHAT,
                    display_name='Person',
                    created_at=clock.now(),
                    updated_at=clock.now(),
                ),
            )
        card, _ = await service.create(
            'support_bot',
            _CHAT,
            InteractionSpec(
                kind='ask_user',
                prompt='Continue?',
                api_key='key',
                agent=agent,
                chat_turn=agent is None,
            ),
        )
        resolved = await service.resolve(
            card.id,
            account,
            ResponseInput(text='yes'),
            channel='support_bot',
            chat=_CHAT,
            inbound=(
                InboundMessage(
                    channel='support_bot',
                    chat=_CHAT,
                    event='7',
                    id='7',
                    kind='telegram',
                    text='yes',
                ),
                'scout',
            )
            if agent is None
            else None,
        )
        assert queue.answer.await_count == int(agent is None)
        assert queue.enqueue_card.await_count == int(agent is not None)
        async with database.session() as session:
            rows = list(
                await session.scalars(
                    select(EventRecord)
                    .where(EventRecord.conversation_id == card.conversation_id)
                    .order_by(EventRecord.seq),
                ),
            )
            assert [row.kind for row in rows] == ['card', 'revision']
            assert isinstance(rows[1].body, dict)
            assert rows[1].body['non_replay'] is True
            card_event = rows[0].id
        executions = []
        if agent is not None:
            resolved = await service.get(card.id)
            assert resolved.status == 'resolved'
            async with database.session() as session:
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(EventRecord)
                        .where(
                            EventRecord.kind == 'answer',
                            EventRecord.conversation_id == card.conversation_id,
                        ),
                    )
                    == 0
                )
        async with database.transaction() as session:
            repository = ConversationRepository(session, guid, clock)
            assert card.conversation_id is not None
            await repository.events.append(
                card.conversation_id,
                [
                    EventDraft(
                        author='agent',
                        agent='scout',
                        body={'text': 'A finished while waiting'},
                    ),
                ],
            )

        async def execute() -> None:
            origin = RunOrigin(
                agent='scout',
                actor='telegram:42',
                channel='support_bot',
                chat=_CHAT,
                account=str(account),
            )
            execution = await store.start(
                _request(
                    TurnPrompt(
                        text='yes',
                        actor='telegram:42',
                        account=str(account),
                        interaction_id=card.id,
                    ),
                ).model_copy(update={'conversation_id': card.conversation_id}),
                'scout',
                origin=origin,
                timeout_s=60,
                runs=LocalRuns(database, guid, clock),
            )
            executions.append(execution)

        await execute()
        assert _texts(executions[0].history)[-1] == (
            'assistant',
            'A finished while waiting',
        )
        async with database.session() as session:
            answers = list(
                await session.scalars(
                    select(EventRecord).where(
                        EventRecord.author == 'user',
                        EventRecord.conversation_id == card.conversation_id,
                    ),
                ),
            )
            assert len(answers) == 1
            assert answers[0].kind == 'answer'
            assert answers[0].interaction_id == card.id
            assert answers[0].reply_to_id == card_event
            assert executions[0].first_seq == answers[0].seq
    finally:
        await service.dispose()
        await database.dispose()


@pytest.mark.parametrize('cancelled', [False, True])
async def test_queued_answer_is_not_consumed_before_start_and_failed_start_reuses_it(
    database_url: str,
    cancelled: bool,
) -> None:

    from app.contracts.runs import ScheduledTurnContract
    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.interactions.entities import InteractionSpec, ResponseInput
    from app.features.interactions.services import InteractionService
    from tests.helpers.conversation_events import start_card

    database = DatabaseManager({None: database_url})
    guid, clock, account = GUIDManager(), ClockManager(), uuid4()
    turns = AsyncMock(spec=ScheduledTurnContract)
    turns.accepts = lambda _: True
    service = InteractionService(
        lambda: database,
        guid,
        clock,
        lambda: None,
        logger=make_logger(),
        anchors=InteractionAnchorService(guid, clock),
        turns=lambda: turns,
        queue=lambda: AsyncMock(spec=CardQueueContract),
    )
    try:
        async with database.transaction() as session:
            session.add(
                UserRecord(
                    id=account,
                    handle=_CHAT,
                    display_name='Person',
                    created_at=clock.now(),
                    updated_at=clock.now(),
                ),
            )
        card, _ = await service.create(
            'support_bot',
            _CHAT,
            InteractionSpec(kind='ask_user', prompt='Continue?', agent='scout'),
        )
        resolved = await service.resolve(
            card.id,
            account,
            ResponseInput(text='yes'),
            channel='support_bot',
            chat=_CHAT,
        )
        assert (await service.get(card.id)).status == 'resolved'
        async with database.session() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventRecord)
                    .where(
                        EventRecord.kind == 'answer',
                        EventRecord.interaction_id == card.id,
                    ),
                )
                == 0
            )
        await service.dispose()
        assert (await service.get(card.id)).status == 'resolved'
        first = await start_card(database, resolved, account)
        consumed = await service.get(card.id)
        assert consumed.status == 'consumed'
        assert first.claim is not None
        if cancelled:
            from app.features.runs.entities import ADMIN
            from app.features.runs.repositories import RunRepository

            async with database.transaction() as session:
                await RunRepository(session, guid).cancel(
                    ADMIN,
                    first.claim.run,
                    clock.now(),
                )
        await LocalRuns(database, guid, clock).finish(
            first.claim,
            'cancelled' if cancelled else 'failed',
            'model failed after start',
        )
        assert (await service.get(card.id)).status == 'consumed'
        if cancelled:
            from datetime import timedelta

            from app.features.interactions.sources.sqlalchemy import InteractionRecord

            async with database.transaction() as session:
                await session.execute(
                    update(InteractionRecord)
                    .where(InteractionRecord.id == card.id)
                    .values(resolved_at=clock.now() - timedelta(minutes=6)),
                )
            for _ in range(3):
                await service.sweep()
            with pytest.raises(ValueError, match='already started'):
                await start_card(database, consumed, account)
            async with database.session() as session:
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(AgentRunRecord)
                        .where(AgentRunRecord.interaction_id == card.id),
                    )
                    == 1
                )
            async with database.transaction() as session:
                await session.execute(
                    delete(AgentRunRecord).where(AgentRunRecord.id == first.run_id),
                )
            with pytest.raises(ValueError, match='already started'):
                await start_card(database, consumed, account)
            return
        async with database.transaction() as session:
            await ConversationRepository(session, guid, clock).events.append(
                first.conversation_id,
                [
                    EventDraft(
                        author='user',
                        account_id=account,
                        interaction_id=card.id,
                        agent_run_id=first.run_id,
                        body={'text': '[reused document]', 'media_kind': 'document'},
                    ),
                ],
            )
        async with database.transaction() as session:
            await ConversationRepository(session, guid, clock).events.append(
                first.conversation_id,
                [
                    EventDraft(
                        author='service',
                        api_key='push',
                        body={'text': 'interleaved push'},
                    ),
                    EventDraft(
                        author='agent',
                        agent='sage',
                        body={'text': 'other output'},
                    ),
                ],
            )
        async with database.transaction() as session:
            await ConversationRepository(session, guid, clock).events.append(
                first.conversation_id,
                [
                    EventDraft(
                        kind='run_result',
                        author='agent',
                        agent='scout',
                        agent_run_id=first.run_id,
                        body={'text': 'legacy duplicate'},
                    ),
                ],
            )
        store = _store(database)
        second = await store.start(
            _request(
                TurnPrompt(
                    text=consumed.answer_text(),
                    actor='telegram:42',
                    account=str(account),
                    interaction_id=consumed.id,
                ),
                _prompt('coalesced input'),
            ),
            'scout',
            origin=RunOrigin(
                agent='scout',
                actor='telegram:42',
                channel='support_bot',
                chat=_CHAT,
                account=str(account),
            ),
            timeout_s=60,
            runs=LocalRuns(database, guid, clock),
        )
        assert second.run_id != first.run_id
        assert second.first_seq == first.first_seq
        assert second.last_input_seq > first.last_input_seq
        from app.features.agents.entities import TurnInput
        from app.features.agents.services import _build_messages
        from lib.llm import ModelCapabilities

        rendered = list(
            _build_messages(
                TurnInput(
                    instructions='',
                    prompts=(
                        TurnPrompt(text=consumed.answer_text(), actor='telegram:42'),
                        _prompt('coalesced input'),
                    ),
                    input_order=second.input_order,
                    input_headers=second.input_headers,
                    prior_turns=second.history,
                    model='test',
                    now=clock.now(),
                    channel='support_bot',
                    capabilities=ModelCapabilities(),
                ),
                logger=make_logger(),
            ),
        )
        text = '\n'.join(
            segment.text
            for message in rendered
            for segment in message.segments
            if isinstance(segment, TextSegment)
        )
        expected = (
            consumed.answer_text(),
            '[reused document]',
            'interleaved push',
            'other output',
            'coalesced input',
        )
        positions = [text.index(part) for part in expected]
        assert positions == sorted(positions)
        assert 'legacy duplicate' not in text
        await _assert_retry_session_coverage(
            database,
            second,
            'support_bot',
            _CHAT,
            expected,
        )
        async with database.session() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventRecord)
                    .where(
                        EventRecord.kind == 'answer',
                        EventRecord.interaction_id == card.id,
                    ),
                )
                == 1
            )
    finally:
        await service.dispose()
        await database.dispose()


async def test_router_retries_when_output_commits_while_it_is_waiting(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    guid, clock = GUIDManager(), ClockManager()
    origin = RunOrigin(
        agent='scout',
        actor='telegram:42',
        channel='support_bot',
        chat=_CHAT,
    )
    from app.features.agents.entities import SelectionPolicy

    contexts = []
    try:
        async with database.transaction() as session:
            repo = ConversationRepository(session, guid, clock)
            chat = await repo.get_or_create('support_bot', _CHAT)
            assert chat.event_conversation_id is not None
            conversation_id = chat.event_conversation_id
            await repo.events.append(
                conversation_id,
                [
                    EventDraft(
                        author='user',
                        actor_external_id='42',
                        body={'text': 'old input'},
                    ),
                    EventDraft(author='agent', agent='scout', body={'text': 'before'}),
                ],
            )

        async def route(context: RoutingContext) -> tuple[RunOrigin, int]:
            contexts.append(context)
            if len(contexts) == 1:
                async with database.transaction() as session:
                    await ConversationRepository(session, guid, clock).events.append(
                        conversation_id,
                        [
                            EventDraft(
                                author='agent',
                                agent='scout',
                                body={'text': 'late output'},
                            ),
                        ],
                    )
            return origin, 60

        request = _request(_prompt('next')).model_copy(
            update={
                'policy': RoutingPolicy(
                    selection=SelectionPolicy(fallback='scout', history_turns=2),
                ),
            },
        )
        execution = await _store(database).start(
            request,
            'scout',
            origin=origin,
            timeout_s=60,
            runs=LocalRuns(database, guid, clock),
            route=route,
        )
        assert len(contexts) == 2
        assert contexts[0].turns[-1].answer == 'before'
        assert contexts[1].turns[-1].answer == 'before\nlate output'
        assert _texts(execution.history)[-1] == ('assistant', 'late output')
        assert execution.first_seq == 4
        async with database.session() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(EventRecord)
                    .where(
                        EventRecord.conversation_id == conversation_id,
                        EventRecord.author == 'user',
                    ),
                )
                == 2
            )
    finally:
        await database.dispose()


@pytest.mark.parametrize('choice', [0, 1])
async def test_proposal_approve_and_reject_are_agent_card_and_nonreplayed_answer(
    database_url: str,
    choice: int,
) -> None:
    from app.contracts.channels import ChannelNotifierContract, SentMessage
    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.interactions.entities import ActionProposal, ResponseInput
    from app.features.interactions.services import InteractionService

    database = DatabaseManager({None: database_url})
    guid, clock, account = GUIDManager(), ClockManager(), uuid4()
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.notify.return_value = SentMessage(external_id=uuid4().hex)
    service = InteractionService(
        lambda: database,
        guid,
        clock,
        lambda: notifier,
        logger=make_logger(),
        anchors=InteractionAnchorService(guid, clock),
    )
    try:
        async with database.transaction() as session:
            session.add(
                UserRecord(
                    id=account,
                    handle=_CHAT,
                    display_name='Person',
                    created_at=clock.now(),
                    updated_at=clock.now(),
                ),
            )
        card, _ = await service.create(
            'support_bot',
            _CHAT,
            ActionProposal(
                account=account,
                author_agent='worker',
                prompt='Approve?',
                payload={'operation': 'test'},
            ),
        )
        assert (await service.get(card.id)).agent is None
        await service.resolve(
            card.id,
            account,
            ResponseInput(index=choice),
            channel='support_bot',
            chat=_CHAT,
            via='button',
        )
        async with database.session() as session:
            rows = list(
                await session.scalars(
                    select(EventRecord)
                    .where(EventRecord.interaction_id == card.id)
                    .order_by(EventRecord.seq),
                ),
            )
            assert [row.kind for row in rows] == ['card', 'answer']
            assert rows[0].author == 'agent'
            assert rows[0].agent == 'worker'
            assert rows[1].reply_to_id == rows[0].id
        assert await read_history(database, 'support_bot', _CHAT) == ()
    finally:
        await service.dispose()
        await database.dispose()


async def test_delivery_anchor_and_user_history_point_to_the_execution(
    database_url: str,
) -> None:
    from app.contracts.auth import ApiClient, ApiMessageTarget
    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.conversations.repositories.anchors import AnchorRepository
    from app.features.messages.conversation_http import ConversationHTTP

    database = DatabaseManager({None: database_url})
    guid, clock = GUIDManager(), ClockManager()
    store = _store(database)
    try:
        execution = await store.start(
            _request(_prompt('question')),
            'scout',
            origin=RunOrigin(
                agent='scout',
                actor='telegram:42',
                channel='support_bot',
                chat=_CHAT,
            ),
            timeout_s=60,
            runs=LocalRuns(database, guid, clock),
        )
        async with database.session() as session:
            reader = ConversationHTTP(
                session,
                guid,
                clock,
                HuginnConfig(sections={}),
                ApiClient(
                    key='transcript-reader',
                    agents=frozenset({'scout'}),
                    messages=ApiMessageTarget(channel='support_bot', chat=_CHAT),
                ),
                InteractionAnchorService(guid, clock),
            )
            assert (
                await reader.get(execution.conversation_id)
            ).id == execution.conversation_id
            run = await session.get(AgentRunRecord, execution.run_id)
            assert run is not None
            assert run.agent == 'scout'
            history = await reader.events(execution.conversation_id, 50)
            assert history.data[0].run_id == execution.run_id
            assert history.data[0].author == 'user'
        output = await store.output(execution, 'scout', 'answer')
        event_id = output.text
        assert event_id is not None
        await store.delivered(
            'support_bot',
            _CHAT,
            event_id,
            'scout',
            ('telegram-output',),
        )
        async with database.session() as session:
            anchor = await AnchorRepository(session, guid).lookup(
                'support_bot',
                _CHAT,
                'telegram-output',
                clock.now(),
            )
            assert anchor is not None
            assert anchor.event_id == event_id
            reader.session = session
            history = await reader.events(execution.conversation_id, 50)
            assert history.data[0].run_id == execution.run_id
            assert history.data[-1].author_name == 'scout'
            assert history.data[-1].id == event_id
        async with database.transaction() as session:
            await session.execute(
                delete(AgentRunRecord).where(AgentRunRecord.id == execution.run_id),
            )
        async with database.session() as session:
            reader.session = session
            history = await reader.events(execution.conversation_id, 50)
            assert history.data[0].run_id is None
            assert history.data[-1].author_name == 'scout'
            await session.execute(delete(EventRecord).where(EventRecord.id == event_id))
            listing = await reader.listing(None, None, 50, None)
            segment = next(
                item for item in listing.data if item.id == execution.conversation_id
            )
            assert segment.agent is None
            assert segment.preview == 'question'
    finally:
        await database.dispose()


@pytest.mark.parametrize('isolated', [False, True])
async def test_native_trigger_retry_keeps_one_input_and_original_child_binding(
    database_url: str,
    isolated: bool,
) -> None:
    database = DatabaseManager({None: database_url})
    guid, clock = GUIDManager(), ClockManager()
    channel = f'trigger:{uuid4().hex}' if isolated else 'support_bot'
    try:
        runs = LocalRuns(database, guid, clock)
        parent = await runs.start(
            RunOrigin(
                agent='scout',
                actor='trigger:review',
                channel='support_bot',
                chat=_CHAT,
            ),
            'input',
            source='trigger',
            timeout_s=60,
        )
        request = TurnRequest(
            channel=channel,
            chat=_CHAT,
            policy=RoutingPolicy(agent='scout'),
            claim=parent if not isolated else None,
            parent=parent if isolated else None,
            prompts=(
                TurnPrompt(
                    text='trigger input',
                    actor='trigger:review',
                    source='trigger',
                ),
            ),
        )
        origin = RunOrigin(
            agent='scout',
            actor='trigger:review',
            channel=channel,
            chat=_CHAT,
        )
        first = await _store(database).start(
            request,
            'scout',
            origin=origin,
            timeout_s=60,
            runs=runs if isolated else None,
        )
        assert first.claim is not None
        if isolated:
            await runs.finish(first.claim, 'failed', 'execution failed')
        second = await _store(database).start(
            request,
            'scout',
            origin=origin,
            timeout_s=60,
            runs=runs if isolated else None,
        )
        assert second.first_seq == first.first_seq
        assert second.conversation_id == first.conversation_id
        assert second.last_input_seq == first.last_input_seq
        await _assert_retry_session_coverage(database, second, channel, _CHAT)
        async with database.session() as session:
            events = list(
                await session.scalars(
                    select(EventRecord).where(
                        EventRecord.conversation_id == first.conversation_id,
                        EventRecord.kind == 'trigger',
                    ),
                ),
            )
            assert len(events) == 1
            if isolated:
                child = await session.get(AgentRunRecord, second.run_id)
                assert child is not None
                assert (child.parent_run_id, child.parent_claim) == (parent.run, 1)
    finally:
        if isolated:
            async with database.transaction() as session:
                await session.execute(
                    delete(ConversationRecord).where(
                        ConversationRecord.channel == channel,
                        ConversationRecord.chat_id == _CHAT,
                    ),
                )
        await database.dispose()


@pytest.mark.parametrize('isolated', [False, True])
async def test_trigger_recovers_committed_output_and_anchors_delivery_without_regenerating(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    isolated: bool,
) -> None:
    from datetime import timedelta

    from pydantic import SecretStr

    from app.contracts.channels import (
        ChannelNotifierContract,
        ChannelReplyContract,
        MessageOptions,
        SentMessage,
    )
    from app.contracts.runs import TurnSource
    from app.features.agents.contracts import TurnServiceContract
    from app.features.conversations.repositories.anchors import AnchorRepository
    from app.features.runs.background import TurnWorker
    from app.features.runs.services import Signals
    from app.features.triggers.config import GitHubTriggerConfig
    from app.features.triggers.repositories.deliveries import DeliveryRepository
    from app.features.triggers.services import TriggerTurns
    from tests.helpers.clock import FakeClock

    database = DatabaseManager({None: database_url})
    guid, clock, run_id = GUIDManager(), FakeClock(), uuid4()
    name = f'recovery-{_CHAT}'
    runs = LocalRuns(database, guid, clock)
    store = _store(database)
    turns = AsyncMock(spec=TurnServiceContract)
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.notify.return_value = SentMessage(external_id='recovered-answer')
    saved = []

    async def model(request: TurnRequest, reply: ChannelReplyContract) -> None:
        execution = await store.start(
            request,
            'scout',
            origin=RunOrigin(
                agent='scout',
                actor=f'trigger:{name}',
                channel=request.channel,
                chat=request.chat,
            ),
            timeout_s=60,
            runs=runs if isolated else None,
        )
        saved.append(await store.output(execution, 'scout', 'one durable answer'))
        await reply.on_text('one durable answer')
        await reply.finish()

    turns.handle.side_effect = model
    handler = TriggerTurns(
        lambda: database,
        lambda: turns,
        lambda: notifier,
        lambda: runs,
        clock,
        make_logger(),
    )
    worker = TurnWorker(
        [TurnSource('trigger:', lambda: False, handler.answer)],
        lambda: database,
        MagicMock(),
        lambda: None,
        Signals(),
        guid,
        clock,
        make_logger(),
        watch=0.01,
    )
    original = DeliveryRepository.record_answer
    fail = True

    async def checkpoint(
        repository: DeliveryRepository,
        claim: RunClaim,
        answer: str,
        now: datetime,
    ) -> None:
        nonlocal fail
        if fail:
            fail = False
            raise RuntimeError('checkpoint failed after output committed')
        await original(repository, claim, answer, now)

    monkeypatch.setattr(DeliveryRepository, 'record_answer', checkpoint)
    try:
        async with database.transaction() as session:
            await DeliveryRepository(session).accept(
                run_id,
                name,
                uuid4(),
                'digest',
                GitHubTriggerConfig(
                    kind='github',
                    secret=SecretStr('test'),
                    repository='test/repo',
                    agent='scout',
                    channel='support_bot',
                    chat=_CHAT,
                    session='per_delivery' if isolated else 'shared',
                ),
                'trigger input',
                clock.now(),
            )
        assert await worker.process()
        assert turns.handle.await_count == 1
        assert len(saved) == 1
        clock.advance(timedelta(seconds=31))
        assert await worker.process()
        assert turns.handle.await_count == 1
        assert not await worker.process()
        notifier.notify.assert_awaited_once_with(
            'support_bot',
            _CHAT,
            'one durable answer',
            options=MessageOptions(urgency='normal'),
            event_id=notifier.notify.call_args.kwargs['event_id'],
        )
        assert notifier.notify.call_args.kwargs['event_id'] is not None
        async with database.session() as session:
            completed = list(
                await session.scalars(
                    select(EventRecord).where(
                        EventRecord.author == 'agent',
                        EventRecord.body['complete'].as_boolean().is_(True),
                        EventRecord.id == saved[0].text,
                    ),
                ),
            )
            assert len(completed) == 1
            anchor = await AnchorRepository(session, guid).lookup(
                'support_bot',
                _CHAT,
                'recovered-answer',
                clock.now(),
            )
            assert anchor is not None
            result = await session.get(EventRecord, anchor.event_id)
            assert result is not None
            assert result.id == notifier.notify.call_args.kwargs['event_id']
            assert result.kind == ('run_result' if isolated else 'message')
            if not isolated:
                assert result.id == saved[0].text
            assert result.agent_run_id == run_id
            assert isinstance(result.body, dict)
            assert result.body['text'] == 'one durable answer'
            run = await session.get(AgentRunRecord, run_id)
            assert run is not None
            assert run.status == 'succeeded'
    finally:
        await worker.dispose()
        async with database.transaction() as session:
            await session.execute(
                delete(ConversationRecord).where(
                    ConversationRecord.channel == f'trigger:{name}',
                ),
            )
        await database.dispose()


async def test_text_image_and_document_anchors_resolve_to_their_own_saved_events(
    database_url: str,
) -> None:

    from app.contracts.channels import InboundMessage
    from app.features.agents.services import TurnHandler
    from app.features.channels.telegram.gateways import BufferedReply
    from app.features.conversations.delivery_worker import DeliveryWorker
    from app.features.conversations.repositories.anchors import AnchorRepository

    database = DatabaseManager(
        {None: database_url},
        session_info={'outbox_delivery': lambda _: True},
    )
    store = _store(database)
    guid, clock = GUIDManager(), ClockManager()
    try:
        request = _request(_prompt('draw and export'))
        execution = await store.start(
            request,
            'scout',
            origin=RunOrigin(
                agent='scout',
                actor='telegram:42',
                channel='support_bot',
                chat=_CHAT,
            ),
            timeout_s=60,
        )
        image = await store.blobs.save('image/png', _CHART, kind='image')
        document = await store.blobs.save(
            'application/pdf',
            b'%PDF test',
            kind='document',
        )
        artifacts = (
            _chart(str(image.id)),
            ReplyArtifact(
                blob=str(document.id),
                kind='document',
                mime='application/pdf',
                size=9,
                data=b'%PDF test',
            ),
        )
        reply = BufferedReply(
            AsyncMock(),
            InboundMessage(
                channel='support_bot',
                chat=_CHAT,
                id='input',
                event='input',
                kind='message',
                text='draw and export',
            ),
        )
        await reply.on_text('answer')
        for artifact in artifacts:
            await reply.on_artifact(artifact)
        handler = object.__new__(TurnHandler)
        handler.store = store
        await handler._complete(
            request.model_copy(update={'execution': execution}),
            reply,
            'scout',
            'answer',
            artifacts,
        )
        external = iter(('77', '78', '79'))

        async def send(delivery: object) -> str:
            return next(external)

        worker = DeliveryWorker(database, guid, 'support_bot', send)
        for _ in range(3):
            assert await worker.deliver_once()
        assert not await worker.deliver_once()
        async with database.session() as session:
            identifiers, bodies = set(), []
            for message in ('77', '78', '79'):
                anchor = await AnchorRepository(session, guid).lookup(
                    'support_bot',
                    _CHAT,
                    message,
                    clock.now(),
                )
                assert anchor is not None
                row = await session.get(EventRecord, anchor.event_id)
                assert row is not None
                assert isinstance(row.body, dict)
                identifiers.add(row.id)
                bodies.append(row.body)
            assert len(identifiers) == 3
            assert bodies[0]['text'] == 'answer'
            assert bodies[1]['media_kind'] == 'image'
            assert bodies[2]['media_kind'] == 'document'
    finally:
        await database.dispose()


async def test_preparing_without_compaction_changes_nothing_else(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    llm = FakeLLM([[TextChunk(text='{"summary":"short"}')]])
    ref = ModelRef(model='parent', provider='upstream')
    try:
        store = _store(database, Models(llm))
        origin = RunOrigin(
            agent='scout',
            actor='user:1',
            channel='support_bot',
            chat=_CHAT,
        )
        for index in range(15):
            turn = await store.start(
                _request(_prompt(f'{index} ' + 'long history ' * 3000)),
                'scout',
                origin=origin,
                timeout_s=60,
            )
            await store.output(turn, 'scout', f'answer {index}')
        current = await store.start(
            _request(_prompt('/digest')),
            'scout',
            origin=origin,
            timeout_s=60,
        )
        plain = await store.prepare(current, 'scout', ref, compact=False)
        assert not llm.requests
        assert len(plain.history) == 30
        assert (
            plain.model_copy(
                update={'history': current.history, 'summary_seq': current.summary_seq},
            )
            == current
        )

        compacted = await store.prepare(current, 'scout', ref)
        assert len(llm.requests) == 1
        assert len(compacted.history) < len(plain.history)
    finally:
        await database.dispose()


async def test_preparing_keeps_the_senders_and_local_times_of_a_group(
    database_url: str,
) -> None:
    database, clock = DatabaseManager({None: database_url}), ClockManager()
    account = uuid4()
    llm = FakeLLM([[TextChunk(text='{"summary":"short"}')]])
    ref = ModelRef(model='parent', provider='upstream')
    prompt = TurnPrompt(
        text='long history ' * 3000,
        actor='user:1',
        account=str(account),
    )
    request = _request(prompt).model_copy(update={'group': True})
    origin = RunOrigin(
        agent='scout',
        actor='user:1',
        channel='support_bot',
        chat=_CHAT,
    )
    try:
        async with database.transaction() as session:
            session.add(
                UserRecord(
                    id=account,
                    handle=_CHAT,
                    display_name='Person',
                    time_zone='Asia/Taipei',
                    created_at=clock.now(),
                    updated_at=clock.now(),
                ),
            )
        store = _store(database, Models(llm))
        for _ in range(15):
            turn = await store.start(request, 'scout', origin=origin, timeout_s=60)
            await store.output(turn, 'scout', 'answer')
        current = await store.start(request, 'scout', origin=origin, timeout_s=60)
        plain = await store.prepare(current, 'scout', ref, compact=False)
        assert plain.history == current.history
        first = str(plain.history[0])
        assert 'from="Person"' in first
        assert '+08:00"' in first

        compacted = await store.prepare(current, 'scout', ref)
        for told in (llm.requests[0].messages[1:-1], compacted.history):
            asked = [str(item) for item in told if '<message ' in str(item)]
            assert asked
            assert all('from="Person"' in item for item in asked)
            assert all('+08:00"' in item for item in asked)
    finally:
        await database.dispose()


async def test_group_outputs_share_a_claim_and_only_the_conclusion_settles_it(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    try:
        store = _store(database)
        started = await store.start(
            _request(_prompt('topic')),
            'scout',
            origin=RunOrigin(
                agent='scout',
                actor='user:1',
                channel='support_bot',
                chat=_CHAT,
            ),
            timeout_s=60,
            runs=LocalRuns(database, GUIDManager(), ClockManager()),
        )
        assert started.claim is not None
        await store.output(started, 'scout', 'proposal', complete=False)
        async with database.session() as session:
            repository = ConversationRepository(session, GUIDManager(), ClockManager())
            assert await repository.events.completed_output([started.claim.run]) is None
        await store.output(started, 'editor', 'review', complete=False)
        output = await store.output(started, 'scout', 'summary')
        async with database.session() as session:
            records = await session.scalars(
                select(EventRecord)
                .where(
                    EventRecord.conversation_id == started.conversation_id,
                    EventRecord.author == 'agent',
                )
                .order_by(EventRecord.seq),
            )
            assert [
                (event.agent, event.body['text'])
                for event in records
                if isinstance(event.body, dict)
            ] == [
                ('scout', 'proposal'),
                ('editor', 'review'),
                ('scout', 'summary'),
            ]
            repository = ConversationRepository(session, GUIDManager(), ClockManager())
            event = await repository.events.completed_output([started.claim.run])
            assert event is not None
            assert event.id == output.text
    finally:
        await database.dispose()
