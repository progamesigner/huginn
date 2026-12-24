from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.delivery import Delivery
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories.delivery import DeliveryRepository
from app.features.conversations.sources.sqlalchemy import (
    EventMessageRecord,
    EventRecord,
)
from tests.integration.app.features.conversations.test_event_store_pg import (
    _chat,
    _events,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _delivery_channels(session: AsyncSession) -> None:
    session.info['outbox_delivery'] = lambda channel: (
        channel in ('event-test', 'control-test')
    )


async def test_agent_output_enqueues_parts_in_append_transaction(
    session: AsyncSession,
) -> None:
    events = _events(session)
    conversation = await events.open_conversation(await _chat(session))
    output = (
        await events.append(
            conversation.id,
            [EventDraft(author='agent', agent='scout', body={'text': 'x' * 5000})],
        )
    )[0]
    rows = list(
        await session.scalars(
            select(EventMessageRecord)
            .where(EventMessageRecord.event_id == output.id)
            .order_by(EventMessageRecord.part),
        ),
    )
    assert len(rows) == 2
    assert all(row.status == 'pending' for row in rows)
    assert (
        ''.join(str(Delivery.model_validate(row).plan.payload['text']) for row in rows)
        == 'x' * 5000
    )


async def test_target_mutations_remain_in_ended_conversation(
    session: AsyncSession,
) -> None:
    events = _events(session)
    conversation = await events.open_conversation(await _chat(session))
    target = (
        await events.append(
            conversation.id,
            [EventDraft(author='service', api_key='push', body={'text': 'old'})],
        )
    )[0]
    await events.end_conversation(conversation.id)
    for kind in ('reaction', 'revision', 'retraction'):
        mutation = (
            await events.append(
                conversation.id,
                [
                    EventDraft(
                        author='service',
                        api_key='push',
                        kind=kind,
                        target_id=target.id,
                        body={'text': 'edited', 'emoji': '👍'},
                    ),
                ],
            )
        )[0]
        assert mutation.conversation_id == conversation.id
        assert await session.scalar(
            select(EventMessageRecord.id).where(
                EventMessageRecord.event_id == mutation.id,
            ),
        )


@pytest.mark.parametrize('asserted_user', [None, 'user'])
async def test_http_outputs_have_events_without_telegram_outbox(
    session: AsyncSession,
    asserted_user: str | None,
) -> None:
    from app.features.conversations.repositories.repository import (
        ConversationRepository,
    )
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager

    repository = ConversationRepository(session, GUIDManager(), ClockManager())
    from app.contracts.auth import ApiClient
    from app.core.channels import conversation_channel

    channel = conversation_channel(
        ApiClient(key='web', agents=frozenset(), asserted_user=asserted_user),
    )
    conversation = await repository.get_or_create(channel, str(uuid4()))
    assert conversation.event_conversation_id
    output = (
        await repository.events.append(
            conversation.event_conversation_id,
            [EventDraft(author='agent', agent='scout', body={'text': 'hello'})],
        )
    )[0]
    assert (
        await session.scalar(
            select(EventMessageRecord.id).where(
                EventMessageRecord.event_id == output.id,
            ),
        )
        is None
    )


async def test_revision_growth_uses_new_parts_for_later_edits(
    session: AsyncSession,
) -> None:
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from lib.guid import GUIDManager

    events = _events(session)
    conversation = await events.open_conversation(await _chat(session))
    target = (
        await events.append(
            conversation.id,
            [EventDraft(author='service', api_key='push', body={'text': 'old'})],
        )
    )[0]
    revision = (
        await events.append(
            conversation.id,
            [
                EventDraft(
                    author='service',
                    api_key='push',
                    kind='revision',
                    target_id=target.id,
                    body={'text': 'x' * 5000},
                ),
            ],
        )
    )[0]
    repository = DeliveryRepository(session, GUIDManager())
    parts = await repository.message_parts(target.id)
    assert [(part.event_id, part.part) for part in parts] == [
        (target.id, 0),
        (revision.id, 1),
    ]
    next_revision = (
        await events.append(
            conversation.id,
            [
                EventDraft(
                    author='service',
                    api_key='push',
                    kind='revision',
                    target_id=target.id,
                    body={'text': 'y' * 5000},
                ),
            ],
        )
    )[0]
    rows = await repository.for_event(next_revision.id)
    assert [row.plan.operation for row in rows] == ['edit', 'edit']
    assert rows[1].plan.payload['_target_event'] == str(revision.id)


async def test_cancel_pending_card_queues_actions_in_same_transaction(
    session: AsyncSession,
) -> None:
    from datetime import timedelta

    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from app.features.interactions.entities import Choice, InteractionSpec
    from app.features.interactions.repositories import InteractionRepository
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager

    guid, clock = GUIDManager(), ClockManager()
    repository = InteractionRepository(
        session,
        guid,
        InteractionAnchorService(guid, clock),
    )
    card, _ = await repository.create(
        'event-test',
        str(uuid4()),
        InteractionSpec(
            kind='ask_user',
            prompt='Continue?',
            choices=(Choice(label='Yes', value='yes'),),
        ),
        clock.now(),
        clock.now() + timedelta(hours=1),
    )
    assert card.external_message_id == f'interaction:{card.id}'
    await repository.cancel_one(card.id, clock.now())
    revisions = await session.scalars(
        select(EventRecord).where(
            EventRecord.conversation_id == card.conversation_id,
            EventRecord.kind == 'revision',
        ),
    )
    revision = list(revisions)[-1]
    rows = await DeliveryRepository(session, guid).for_event(revision.id)
    assert rows[0].status == 'pending'
    assert rows[0].plan.operation == 'actions'
    assert 'Cancelled' in str(rows[0].plan.payload['reply_markup'])


async def test_plain_read_strips_invalid_buttons_without_parent_locks(
    session: AsyncSession,
) -> None:
    from datetime import timedelta

    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from app.features.interactions.entities import Choice, InteractionSpec
    from app.features.interactions.repositories import InteractionRepository
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager

    guid, clock = GUIDManager(), ClockManager()
    repository = InteractionRepository(
        session,
        guid,
        InteractionAnchorService(guid, clock),
    )
    card, _ = await repository.create(
        'event-test',
        str(uuid4()),
        InteractionSpec(
            kind='ask_user',
            prompt='Continue?',
            choices=(Choice(label='Yes', value='yes'),),
        ),
        clock.now(),
        clock.now() + timedelta(hours=1),
    )
    outbox = DeliveryRepository(session, guid)
    assert card.anchor_id is not None
    delivery = (await outbox.for_event(card.anchor_id))[0]
    assert 'i:' in str((await outbox.prepare(delivery))['reply_markup'])
    await repository.cancel_one(card.id, clock.now())
    assert (await outbox.prepare(delivery))['reply_markup'] == {'inline_keyboard': []}


@pytest.mark.usefixtures('_migrated')
async def test_worker_sends_only_committed_output_and_keeps_receipt(
    database_url: str,
) -> None:
    from sqlalchemy import delete

    from app.features.conversations.delivery_worker import DeliveryWorker
    from app.features.conversations.outbox import OutboxService
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from app.features.conversations.sources.sqlalchemy import ConversationRecord
    from lib.database import DatabaseManager
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager
    from tests.helpers.records import mapped_tables

    mapped_tables()
    database = DatabaseManager(
        {None: database_url},
        session_info={'outbox_delivery': lambda _: True},
    )
    guid, clock = GUIDManager(), ClockManager()
    chat = str(uuid4())
    channel = f'writer-{uuid4().hex}'
    accepted = []
    try:
        event = await OutboxService(database, guid, clock).publish(
            channel,
            chat,
            'committed',
        )

        async def send(delivery: Delivery) -> str | None:
            async with database.session() as observer:
                record = await observer.get(EventRecord, delivery.event_id)
                assert record is not None
                assert isinstance(record.body, dict)
                assert record.kind == 'message'
                assert record.author == 'agent'
                assert record.agent == 'unknown'
                assert record.body['text'] == 'committed'
                assert 'code' not in record.body
            accepted.append(delivery.event_id)
            return '123456'

        worker = DeliveryWorker(database, guid, channel, send)
        assert await worker.deliver_once()
        assert accepted == [event]
        async with database.session() as observer:
            receipt = await DeliveryRepository(observer, guid).lookup(
                channel,
                chat,
                '123456',
            )
            assert receipt is not None
            assert receipt.event_id == event
            assert receipt.status == 'sent'
    finally:
        async with database.transaction() as cleanup:
            await cleanup.execute(
                delete(ConversationRecord).where(
                    ConversationRecord.channel == channel,
                    ConversationRecord.chat_id == chat,
                ),
            )
        await database.dispose()


async def test_inbound_reaction_uses_received_mapping(session: AsyncSession) -> None:
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from lib.guid import GUIDManager

    events = _events(session)
    conversation = await events.open_conversation(await _chat(session))
    incoming = (
        await events.append(
            conversation.id,
            [EventDraft(author='user', actor_external_id='42', body={'text': 'hi'})],
        )
    )[0]
    repository = DeliveryRepository(session, GUIDManager())
    await repository.received(incoming.id, '321')
    reaction = (
        await events.append(
            conversation.id,
            [
                EventDraft(
                    kind='reaction',
                    author='system',
                    target_id=incoming.id,
                    body={'emoji': '👍'},
                ),
            ],
        )
    )[0]
    rows = await repository.for_event(reaction.id)
    assert len(rows) == 1
    assert (await repository.prepare(rows[0]))['message_id'] == '321'


async def test_closed_run_strips_inflight_buttons_and_queues_clear(
    session: AsyncSession,
) -> None:
    from app.contracts.channels import ActionButton, MessageOptions
    from app.contracts.runs import ANCHOR, RunOrigin
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from app.features.runs.entities import ADMIN
    from app.features.runs.repositories import RunRepository
    from app.features.runs.services import RunService
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager
    from tests.integration.app.features.runs.test_event_writers_pg import database_for

    guid, clock = GUIDManager(), ClockManager()
    runs = RunRepository(session, guid)
    claim = await runs.start_local(
        RunOrigin(agent='scout', actor='42', channel='control-test', chat=str(uuid4())),
        'input',
        creator='test',
        timeout_s=60,
        lease=timedelta(seconds=30),
        clock=clock,
    )
    run = claim.run
    detail = await runs.detail(ADMIN, run)
    assert detail is not None
    assert detail.run.conversation_id is not None
    options = MessageOptions(
        actions=(
            ActionButton(label='Cancel', kind='decision', value=f'/cancel {run}'),
        ),
    )
    notice = (
        await _events(session).append(
            detail.run.conversation_id,
            [
                EventDraft(
                    kind='notice',
                    author='system',
                    agent_run_id=run,
                    body={
                        'code': 'run_notification',
                        'params': {'text': 'Working'},
                        'delivery': {
                            'kind': ANCHOR,
                            'context': {'run': str(run)},
                            'options': options.model_dump(mode='json'),
                        },
                    },
                ),
            ],
        )
    )[0]
    from app.features.runs.delivery import RunDelivery

    async def run_status(identifier: UUID) -> str | None:
        return await RunDelivery().status(session, identifier)

    repository = DeliveryRepository(session, guid)
    delivery = (await repository.for_event(notice.id))[0]
    assert (await repository.prepare(delivery, run_status=run_status))['reply_markup']
    closed = await runs.cancel(ADMIN, run, clock.now())
    assert closed is not None
    service = object.__new__(RunService)
    service.database, service.guid, service.clock = database_for(session), guid, clock
    await service._queue_controls(session, closed)
    assert (await repository.prepare(delivery, run_status=run_status))[
        'reply_markup'
    ] == {
        'inline_keyboard': [],
    }
    revisions = list(
        await session.scalars(
            select(EventRecord).where(EventRecord.target_id == notice.id),
        ),
    )
    assert len(revisions) == 1
    assert (await repository.for_event(revisions[0].id))[0].plan.operation == 'actions'


async def test_replacement_controller_survives_reset_and_action_removal(
    session: AsyncSession,
) -> None:
    from datetime import timedelta

    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.conversations.outbox import OutboxService
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from app.features.interactions.entities import InteractionSpec
    from app.features.interactions.repositories import InteractionRepository
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager
    from tests.integration.app.features.runs.test_event_writers_pg import database_for

    guid, clock, chat = GUIDManager(), ClockManager(), str(uuid4())
    anchors = InteractionAnchorService(guid, clock)
    repository = InteractionRepository(session, guid, anchors)
    original, _ = await repository.create(
        'event-test',
        chat,
        InteractionSpec(kind='ask_user', prompt='Old?'),
        clock.now(),
        clock.now() + timedelta(hours=1),
    )
    assert original.anchor_id is not None
    events = _events(session)
    assert original.conversation_id is not None
    await events.end_conversation(original.conversation_id)
    replacement, _ = await repository.create(
        'event-test',
        chat,
        InteractionSpec(kind='ask_user', prompt='New?'),
        clock.now(),
        clock.now() + timedelta(hours=1),
        target=original.anchor_id,
    )
    assert replacement.anchor_id is not None
    service = OutboxService(database_for(session), guid, clock)
    await service.revise(
        session,
        original.anchor_id,
        text='New?',
        controller_set=True,
        interaction=replacement.id,
    )
    outbox = DeliveryRepository(session, guid)
    owner = await outbox.controller(original.anchor_id)
    assert owner is not None
    assert owner.interaction_id == replacement.id
    await service.revise(session, original.anchor_id, text='Plain', controller_set=True)
    assert await outbox.controller(replacement.anchor_id) is None


async def test_inbound_placeholder_is_adopted_when_execution_starts(
    session: AsyncSession,
) -> None:
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from lib.guid import GUIDManager

    events = _events(session)
    segment = await events.open_conversation(await _chat(session))
    placeholder = (
        await events.append(
            segment.id,
            [
                EventDraft(
                    author='user',
                    actor_external_id='42',
                    body={'text': 'input', 'non_replay': True},
                ),
            ],
        )
    )[0]
    outbox = DeliveryRepository(session, GUIDManager())
    first = await outbox.received(placeholder.id, '123')
    replay = (
        await events.append(
            segment.id,
            [EventDraft(author='user', actor_external_id='42', body={'text': 'input'})],
        )
    )[0]
    adopted = await outbox.received(replay.id, '123')
    assert adopted.id == first.id
    assert adopted.event_id == replay.id
    assert (await outbox.for_event(placeholder.id)) == ()


async def test_uncertain_replacement_commits_one_generation_and_moves_alias(
    session: AsyncSession,
) -> None:
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from app.contracts.channels import (
        ChannelNotifierContract,
        MessageDeliveryUncertainError,
        MessageOptions,
    )
    from app.features.conversations.interaction_anchors import InteractionAnchorService
    from app.features.interactions.entities import Choice, InteractionSpec
    from app.features.interactions.exceptions import CommittedInteractionMutationError
    from app.features.interactions.repositories import InteractionRepository
    from app.features.interactions.services import InteractionService
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager
    from tests.helpers.logging import make_logger
    from tests.integration.app.features.runs.test_event_writers_pg import database_for

    guid, clock, chat = GUIDManager(), ClockManager(), str(uuid4())
    anchors = InteractionAnchorService(guid, clock)
    repository = InteractionRepository(session, guid, anchors)
    original, _ = await repository.create(
        'event-test',
        chat,
        InteractionSpec(
            kind='options',
            prompt='Old?',
            choices=(Choice(label='Old', value='old'),),
        ),
        clock.now(),
        clock.now() + timedelta(hours=1),
    )
    await repository.delivered(original.id, '101')
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.edit.side_effect = MessageDeliveryUncertainError('pending')
    service = InteractionService(
        lambda: database_for(session),
        guid,
        clock,
        lambda: notifier,
        anchors=anchors,
        logger=make_logger(),
    )
    spec = InteractionSpec(
        kind='options',
        prompt='New?',
        choices=(Choice(label='New', value='new'),),
    )
    with pytest.raises(CommittedInteractionMutationError) as committed:
        await service.replace_message(
            'event-test',
            chat,
            '101',
            original.id,
            spec,
            'New?',
            MessageOptions(),
        )
    assert committed.value.pending
    replacement = committed.value.interaction
    assert replacement is not None
    mappings = await DeliveryRepository(session, guid).lookup('event-test', chat, '101')
    assert mappings is not None
    controller = await DeliveryRepository(session, guid).controller(mappings.event_id)
    assert controller is not None
    assert controller.interaction_id == replacement.id
    from app.features.interactions.sources.sqlalchemy import InteractionRecord

    rows = list(
        await session.scalars(
            select(InteractionRecord).where(
                InteractionRecord.chat_id == original.chat_id,
            ),
        ),
    )
    assert len(rows) == 2
    assert sum(row.status == 'pending' for row in rows) == 1
    assert replacement.id != original.id
    notifier.edit.assert_awaited_once()


async def test_mapped_agent_decision_queues_actions_for_last_part(
    session: AsyncSession,
) -> None:
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from app.contracts.channels import ActionButton, InboundMessage, MessageOptions
    from app.features.channels.telegram.gateways import OutboxGateway
    from app.features.conversations.outbox import OutboxService
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from lib.guid import GUIDManager
    from lib.temporal import ClockManager

    guid, clock = GUIDManager(), ClockManager()
    events = _events(session)
    conversation = await events.open_conversation(await _chat(session))
    options = MessageOptions(
        actions=(ActionButton(label='Approve', kind='decision', value='approve'),),
    )
    target = (
        await events.append(
            conversation.id,
            [
                EventDraft(
                    author='agent',
                    agent='scout',
                    body={
                        'text': 'x' * 5000,
                        'delivery': {'options': options.model_dump(mode='json')},
                    },
                ),
            ],
        )
    )[0]
    repository = DeliveryRepository(session, guid)
    for external in ('101', '102'):
        row = await repository.claim('event-test')
        assert row is not None
        assert await repository.complete(row, external)

    database = MagicMock()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        yield session

    database.transaction = transaction
    outbox = MagicMock()
    outbox.service.return_value = OutboxService(database, guid, clock)
    gateway, marker = AsyncMock(), AsyncMock()
    await OutboxGateway(gateway, outbox, legacy_decision=marker).acknowledge(
        InboundMessage(
            channel='event-test',
            chat=(await repository.for_event(target.id))[0].external_chat_id,
            event='press',
            id='102',
            kind='callback',
            text='approve',
            reply_to='102',
            callback_query_id='cb',
            decision_label='Approve',
        ),
    )
    revision = await session.scalar(
        select(EventRecord).where(EventRecord.target_id == target.id),
    )
    assert revision is not None
    assert revision.kind == 'revision'
    assert isinstance(revision.body, dict)
    assert revision.body['actions_only'] is True
    rows = await repository.for_event(revision.id)
    assert len(rows) == 1
    assert rows[0].plan.operation == 'actions'
    assert rows[0].plan.target_part == 1
    assert rows[0].plan.payload['reply_markup'] == {
        'inline_keyboard': [[{'text': '✓ Approve', 'callback_data': 'huginn:chosen'}]],
    }
    marker.assert_not_awaited()


async def test_artifact_failure_and_explanation_roll_back_together(
    session: AsyncSession,
) -> None:
    import asyncio

    from app.features.conversations.delivery import DeliveryError, DeliveryPlan
    from lib.guid import GUIDManager

    events = _events(session)
    conversation = await events.open_conversation(await _chat(session))
    source = (
        await events.append(
            conversation.id,
            [
                EventDraft(
                    author='agent',
                    agent='scout',
                    body={'text': 'File', 'delivery': {'enabled': False}},
                ),
            ],
        )
    )[0]
    repository = DeliveryRepository(session, GUIDManager())
    await repository.enqueue(
        source.id,
        [DeliveryPlan(operation='artifact', payload={'name': 'report.pdf', 'size': 1})],
    )
    async with asyncio.timeout(8):
        delivery = await repository.claim('event-test')
        assert delivery is not None
        async with session.begin_nested() as savepoint:
            assert await repository.fail(delivery, DeliveryError('HTTP_400'), jitter=0)
            assert (await repository.for_event(source.id))[0].status == 'failed'
            notes = await session.scalars(
                select(EventRecord).where(
                    EventRecord.body['code'].as_string() == 'artifact_refused',
                    EventRecord.target_id == source.id,
                ),
            )
            note = notes.one()
            assert isinstance(note.body, dict)
            assert note.body['params'] == {'name': 'report.pdf'}
            assert 'text' not in note.body
            explanation = (await repository.for_event(note.id))[0]
            assert 'report.pdf' in str(explanation.plan.payload['text'])
            assert 'refused' in str(explanation.plan.payload['text'])
            assert explanation.status == 'pending'
            await savepoint.rollback()
    assert (await repository.for_event(source.id))[0].status == 'sending'
    assert not list(
        await session.scalars(
            select(EventRecord).where(EventRecord.target_id == source.id),
        ),
    )


@pytest.mark.parametrize('fault', ['timeout', 'disconnect'])
@pytest.mark.parametrize('phase', ['complete', 'fail'])
async def test_outcome_timeout_persists_without_resending(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    fault: str,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from sqlalchemy.exc import OperationalError

    from app.features.conversations.delivery import DeliveryError
    from app.features.conversations.delivery_worker import DeliveryWorker
    from lib.guid import GUIDManager
    from tests.integration.app.features.runs.test_event_writers_pg import database_for

    events = _events(session)
    conversation = await events.open_conversation(await _chat(session))
    event = (
        await events.append(
            conversation.id,
            [EventDraft(author='agent', agent='scout', body={'text': 'Only once'})],
        )
    )[0]
    original = getattr(DeliveryRepository, phase)
    calls = 0

    async def delayed(
        repository: DeliveryRepository,
        *args: object,
        **kwargs: object,
    ) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            if fault == 'disconnect':
                raise OperationalError(None, None, Exception('Connection lost'))
            raise TimeoutError('Injected pool wait')
        return await original(repository, *args, **kwargs)

    monkeypatch.setattr(DeliveryRepository, phase, delayed)
    sender = AsyncMock(return_value='777')
    if phase == 'fail':
        sender.side_effect = DeliveryError('HTTP_400')
    worker = DeliveryWorker(database_for(session), GUIDManager(), 'event-test', sender)
    async with asyncio.timeout(8):
        assert await worker.deliver_once()
    sender.assert_awaited_once()
    assert calls == 2
    rows = await DeliveryRepository(session, GUIDManager()).for_event(event.id)
    assert len(rows) == 1
    assert rows[0].status == ('sent' if phase == 'complete' else 'failed')
    assert rows[0].attempts == 1
    assert rows[0].external_message_id == ('777' if phase == 'complete' else None)


async def test_dispose_during_send_persists_sent_row_without_replay(
    session: AsyncSession,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from app.features.channels.telegram.outbox import TelegramOutbox
    from app.features.conversations.delivery_worker import DeliveryWorker
    from lib.guid import GUIDManager
    from tests.helpers.clock import FakeClock
    from tests.integration.app.features.runs.test_event_writers_pg import database_for

    events = _events(session)
    conversation = await events.open_conversation(await _chat(session))
    event = (
        await events.append(
            conversation.id,
            [EventDraft(author='agent', agent='scout', body={'text': 'Only once'})],
        )
    )[0]
    started, finish = asyncio.Event(), asyncio.Event()

    async def send(delivery: Delivery) -> str:
        assert delivery.event_id == event.id
        started.set()
        await finish.wait()
        return '777'

    sender = AsyncMock(side_effect=send)
    worker = DeliveryWorker(database_for(session), GUIDManager(), 'event-test', sender)
    outbox = TelegramOutbox(*(MagicMock() for _ in range(6)), clock=FakeClock())
    outbox.workers['event-test'] = worker
    task = asyncio.create_task(worker.run())
    outbox.tasks = [task]
    cleanup = [task]
    try:
        async with asyncio.timeout(8):
            await started.wait()
            shutdown = asyncio.create_task(outbox.dispose())
            cleanup.append(shutdown)
            await worker.stopping.wait()
            await asyncio.sleep(0)
            assert task.cancelling() == 0
            assert not shutdown.done()
            finish.set()
            await shutdown
            rows = await DeliveryRepository(session, GUIDManager()).for_event(event.id)
        assert len(rows) == 1
        assert rows[0].status == 'sent'
        assert rows[0].external_message_id == '777'
        assert rows[0].attempts == 1
        assert rows[0].ambiguous_replays == 0
        sender.assert_awaited_once()
        assert not task.cancelled()
    finally:
        finish.set()
        for pending in cleanup:
            pending.cancel()
        await asyncio.gather(*cleanup, return_exceptions=True)
