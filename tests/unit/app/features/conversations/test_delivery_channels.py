from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.contracts.channels import MessageUrgency
from app.contracts.notices import Notice
from app.features.conversations.repositories.delivery import DeliveryRepository
from app.features.conversations.sources.sqlalchemy import EventRecord
from lib.guid import GUIDManager


@pytest.mark.parametrize(
    'channel',
    ['web', 'http:3:web:user:abc', 'http', 'unknown', 'tg'],
)
async def test_only_registered_transport_channels_enqueue(channel: str) -> None:
    session = MagicMock()
    session.info = {'outbox_delivery': lambda name: name == 'tg'}
    repository = DeliveryRepository(session, GUIDManager())
    repository._destination = AsyncMock(return_value=(channel, '42'))
    repository.enqueue = AsyncMock(return_value=())
    event = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='message',
        author='agent',
        agent='scout',
        body={'text': 'answer'},
    )
    await repository.enqueue_event(event)
    assert repository.enqueue.await_count == int(channel == 'tg')


@pytest.mark.parametrize(
    ('urgency', 'silent'),
    [(None, True), ('urgent', False), ('normal', False), ('silent', True)],
)
async def test_notice_defaults_to_silent_and_preserves_explicit_urgency(
    urgency: str | None,
    silent: bool,
) -> None:
    session = MagicMock()
    session.info = {'outbox_delivery': lambda _: True}
    repository = DeliveryRepository(session, GUIDManager())
    repository._destination = AsyncMock(return_value=('tg', '42'))
    repository.recipient = AsyncMock(return_value=('en', 'UTC'))
    repository.enqueue = AsyncMock(return_value=())
    event = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='notice',
        author='system',
        body={
            'code': 'legacy_notice',
            'params': {},
            'delivery': {'options': {'urgency': urgency} if urgency else {}},
        },
    )
    await repository.enqueue_event(event)
    assert (
        repository.enqueue.call_args.args[1][0].payload['disable_notification']
        is silent
    )


@pytest.mark.parametrize(
    ('locale', 'asked', 'labels'),
    [
        ('en', 'Is this task done?', ['Approve', 'Reject']),
        ('zh-TW', '這個任務完成了嗎？', ['核准', '拒絕']),
    ],
)
async def test_a_task_card_speaks_the_language_of_its_reader(
    locale: str,
    asked: str,
    labels: list[str],
) -> None:
    session = MagicMock()
    session.info = {'outbox_delivery': lambda _: True}
    repository = DeliveryRepository(session, GUIDManager())
    repository._destination = AsyncMock(return_value=('tg', '42'))
    repository.recipient = AsyncMock(return_value=(locale, 'UTC'))
    repository.enqueue = AsyncMock(return_value=())
    params = {'title': 'Parcel', 'summary': 'It *came* today'}
    event = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        interaction_id=uuid4(),
        seq=1,
        kind='card',
        author='agent',
        agent='scout',
        body={
            'kind': 'review',
            'text': 'stored in English',
            'notice': {'code': 'task.review', 'params': params},
            'choices': [
                {'label': 'Approve', 'value': 'approve'},
                {'label': 'Reject', 'value': 'reject'},
            ],
        },
    )
    await repository.enqueue_event(event)
    [plan] = repository.enqueue.call_args.args[1]
    assert asked in plan.payload['text']
    # NOTE: the model wrote the summary, so its markup is shown and never applied
    assert plan.payload['text'].endswith('It *came* today')
    assert plan.payload['entities'] == []
    buttons = plan.payload['reply_markup']['inline_keyboard']
    assert [button['text'] for row in buttons for button in row] == labels


@pytest.mark.parametrize('explicit', [False, True])
async def test_publish_defaults_system_notices_to_silent(explicit: bool) -> None:
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager
    from unittest.mock import patch

    from app.contracts.channels import MessageOptions
    from app.features.conversations.outbox import OutboxService

    session = MagicMock()
    database = MagicMock()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[MagicMock]:
        yield session

    database.transaction = transaction
    repository = MagicMock()
    repository.get_or_create = AsyncMock(
        return_value=MagicMock(event_conversation_id=uuid4()),
    )
    repository.events.append = AsyncMock(return_value=[MagicMock(id=uuid4())])
    with patch(
        'app.features.conversations.outbox.ConversationRepository',
        return_value=repository,
    ):
        await OutboxService(database, MagicMock(), MagicMock()).publish(
            'tg',
            '42',
            Notice(code='runner_handover'),
            MessageOptions(urgency='normal') if explicit else None,
        )
    draft = repository.events.append.call_args.args[1][0]
    assert draft.body['delivery']['options']['urgency'] == (
        'normal' if explicit else 'silent'
    )


async def test_published_run_artifact_keeps_run_binding() -> None:
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager
    from unittest.mock import patch

    from app.features.conversations.outbox import OutboxService

    session = MagicMock()
    database = MagicMock()
    run, conversation = uuid4(), uuid4()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[MagicMock]:
        yield session

    database.transaction = transaction
    repository = MagicMock()
    repository.for_segment = AsyncMock(
        return_value=MagicMock(event_conversation_id=conversation),
    )
    repository.events.append = AsyncMock(return_value=[MagicMock(id=uuid4())])
    with patch(
        'app.features.conversations.outbox.ConversationRepository',
        return_value=repository,
    ):
        await OutboxService(database, MagicMock(), MagicMock()).publish(
            'tg',
            '42',
            'artifact',
            conversation_id=conversation,
            run_id=run,
        )
    draft = repository.events.append.call_args.args[1][0]
    assert draft.agent_run_id == run


@pytest.mark.parametrize(
    ('source', 'content', 'urgency', 'silent'),
    [
        ('handover', Notice(code='runner_handover'), None, True),
        ('remote failure', Notice(code='remote_agent_failed'), None, True),
        ('unavailable', Notice(code='runner_unavailable'), None, True),
        ('timeout', Notice(code='turn_timeout'), None, True),
        ('step limit', Notice(code='turn_exhausted'), None, True),
        ('cancel', Notice(code='turn_cancelled'), None, True),
        ('processing failure', Notice(code='message_processing_failed'), None, True),
        (
            'artifact failure',
            Notice(code='artifact_refused', params={'name': 'x'}),
            None,
            True,
        ),
        ('input rejection', Notice(code='media_unreadable'), None, True),
        ('command', Notice(code='command.nothing_running'), None, True),
        (
            'runner notify',
            Notice(code='run_notification', params={'text': 'progress'}),
            None,
            True,
        ),
        (
            'runner progress',
            Notice(code='run_still_running', params={'executor': 'local'}),
            'silent',
            True,
        ),
        (
            'run finished',
            Notice(code='run_finished', params={'kind': 'digest'}),
            'normal',
            False,
        ),
        (
            'run summary',
            Notice(
                code='run_finished_with_summary',
                params={'kind': 'digest', 'summary': 'done'},
            ),
            'normal',
            False,
        ),
        (
            'run failed',
            Notice(code='run_failed', params={'kind': 'digest'}),
            'normal',
            False,
        ),
        ('agent partial', '**partial**', None, False),
        ('schedule answer', '**scheduled**', 'normal', False),
        ('trigger fallback', '**triggered**', 'normal', False),
        ('agent say', '**said**', 'normal', False),
        ('agent artifact', '', None, False),
        ('run artifact', '', 'normal', False),
    ],
)
async def test_every_output_source_keeps_its_urgency_and_message_semantics(
    source: str,
    content: str | Notice,
    urgency: MessageUrgency | None,
    silent: bool,
) -> None:
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager
    from unittest.mock import patch

    from app.contracts.channels import MessageOptions, ReplyArtifact
    from app.features.conversations.outbox import OutboxService

    session, database, conversation = MagicMock(), MagicMock(), MagicMock()
    session.info = {'outbox_delivery': lambda _: True}
    conversation.get_or_create = AsyncMock(
        return_value=MagicMock(event_conversation_id=uuid4()),
    )
    conversation.events.append = AsyncMock(return_value=[MagicMock(id=uuid4())])

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[MagicMock]:
        yield session

    database.transaction = transaction
    with patch(
        'app.features.conversations.outbox.ConversationRepository',
        return_value=conversation,
    ):
        await OutboxService(database, GUIDManager(), MagicMock()).publish(
            'tg',
            '42',
            content,
            MessageOptions(urgency=urgency) if urgency else None,
            artifact=ReplyArtifact(
                blob=str(uuid4()),
                kind='document',
                mime='text/plain',
                size=1,
                data=b'x',
            )
            if source.endswith('artifact')
            else None,
        )
    draft = conversation.events.append.call_args.args[1][0]
    structured = isinstance(content, Notice)
    assert draft.kind == ('notice' if structured else 'message'), source
    assert draft.author == ('system' if structured else 'agent'), source
    delivery = DeliveryRepository(session, GUIDManager())
    delivery._destination = AsyncMock(return_value=('tg', '42'))
    delivery.recipient = AsyncMock(return_value=('en', 'UTC'))
    delivery.enqueue = AsyncMock(return_value=())
    session.scalar = AsyncMock(return_value=uuid4())
    event = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        **draft.model_dump(exclude={'blob_ids', 'occurred_at'}),
    )
    await delivery.enqueue_event(event)
    payload = delivery.enqueue.call_args.args[1][0].payload
    assert payload['disable_notification'] is silent, source
    if not structured and not source.endswith('artifact'):
        assert '[System]' not in str(payload['text'])
        assert payload['entities'], source
        assert 'code' not in draft.body


@pytest.mark.parametrize('resolved', [False, True])
@pytest.mark.parametrize('chat', ['-42', '42'])
@pytest.mark.parametrize('linked', [False, True])
async def test_recipient_language_belongs_to_the_explicit_account(
    chat: str,
    linked: bool,
    resolved: bool,
) -> None:
    from types import SimpleNamespace

    account, other = uuid4(), uuid4()
    session = MagicMock()
    session.info = {}
    session.get = AsyncMock(
        return_value=SimpleNamespace(id=account, locale=None, time_zone=None)
        if resolved
        else None,
    )
    own_link = (
        SimpleNamespace(account_id=account, profile={'language_code': 'ja'})
        if linked
        else None
    )
    other_link = SimpleNamespace(account_id=other, profile={'language_code': 'ko'})

    async def link_for(query: MagicMock) -> object:
        params = query.compile().params
        return own_link if account in params.values() else other_link

    session.scalar = AsyncMock(side_effect=link_for)
    repository = DeliveryRepository(session, GUIDManager())
    repository._destination = AsyncMock(return_value=('tg', chat))
    event = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='notice',
        author='system',
        body={'delivery': {'recipient': {'account': str(account)}}},
    )
    locale, _ = await repository.recipient(event)
    assert locale == ('ja' if linked and resolved else 'en')
    if not resolved:
        session.scalar.assert_not_awaited()
    assert all(
        account in call.args[0].compile().params.values()
        for call in session.scalar.await_args_list
    )
