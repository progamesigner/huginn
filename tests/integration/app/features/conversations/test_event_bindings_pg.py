from datetime import timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import RunOrigin
from app.features.conversations.events import EventDraft
from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.repositories.anchors import AnchorRepository
from app.features.conversations.repositories.delivery import DeliveryRepository
from app.features.conversations.repositories.events import EventRepository
from app.features.conversations.repositories.repository import ConversationRepository
from app.features.interactions.entities import InteractionSpec
from app.features.interactions.repositories import InteractionRepository
from app.features.interactions.sources.sqlalchemy import InteractionRecord
from app.features.runs.entities import RunSpec
from app.features.runs.repositories import RunRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.records import mapped_tables

pytestmark = pytest.mark.integration


async def test_create_paths_bind_once_and_keep_parents_across_reset(
    session: AsyncSession,
) -> None:
    mapped_tables()
    clock, guid = FakeClock(), GUIDManager()
    chat = await ConversationRepository(session, guid, clock).get_or_create(
        'binding-test',
        str(uuid4()),
    )
    events = EventRepository(session, guid, clock)
    original = await events.open_conversation(chat.id)
    runs = RunRepository(session, guid)
    origin = RunOrigin(
        agent='scout',
        actor='telegram:42',
        channel='binding-test',
        chat=chat.chat_id,
    )
    local = await runs.start_local(
        origin,
        'hello',
        creator='test',
        timeout_s=60,
        lease=timedelta(seconds=30),
        clock=clock,
    )
    spec = RunSpec(
        kind='work',
        executors=('test/codex/main',),
        payload={},
        origin=('binding-test', chat.chat_id),
        idempotency_key=str(uuid4()),
    )
    run, created = await runs.create(spec, 'test', None, clock.now())
    assert created
    assert run.conversation_id == original.id
    assert run.chat_id == chat.id
    local_record = await session.get(AgentRunRecord, local.run)
    assert local_record is not None
    assert local_record.conversation_id == original.id
    await events.end_conversation(original.id)
    repeated, created = await runs.create(spec, 'test', None, clock.now())
    assert not created
    assert repeated.conversation_id == original.id
    assert (
        await session.scalar(
            text('SELECT count(*) FROM conversation WHERE chat_id = :chat'),
            {'chat': chat.id},
        )
        == 1
    )
    replacement = await events.open_conversation(chat.id)
    anchors = InteractionAnchorService(guid, clock)
    interactions = InteractionRepository(session, guid, anchors)
    card, _ = await interactions.create(
        'binding-test',
        chat.chat_id,
        InteractionSpec(
            kind='ask_user',
            prompt='Continue?',
            run_claim=local,
        ),
        clock.now(),
        clock.now() + timedelta(days=1),
    )
    assert card.conversation_id == original.id
    assert card.chat_id == chat.id
    independent, _ = await interactions.create(
        'binding-test',
        chat.chat_id,
        InteractionSpec(kind='ask_user', prompt='New?'),
        clock.now(),
        clock.now() + timedelta(days=1),
    )
    assert independent.conversation_id == replacement.id
    assert (
        await events.append(
            original.id,
            [
                EventDraft(
                    author='system',
                    agent_run_id=local.run,
                    interaction_id=card.id,
                ),
            ],
        )
    )[0].seq == 2
    recorded = await events.read(original.id)
    assert [event.kind for event in recorded] == ['card', 'message']
    assert recorded[0].interaction_id == card.id
    for target, parent in [(replacement.id, local.run), (original.id, run.id)]:
        if target == original.id:
            fresh = await runs.start_local(
                origin,
                'new',
                creator='test',
                timeout_s=60,
                lease=timedelta(seconds=30),
                clock=clock,
            )
            parent = fresh.run
        with pytest.raises(ValueError, match='same conversation'):
            await events.append(
                target,
                [EventDraft(author='system', agent_run_id=parent)],
            )
    assert [event.kind for event in await events.read(original.id)] == [
        'card',
        'message',
    ]
    replacement_events = await events.read(replacement.id)
    assert [event.kind for event in replacement_events] == ['card']
    assert replacement_events[0].interaction_id == independent.id


@pytest.mark.parametrize('parent', ['agent_run', 'interaction'])
async def test_composite_binding_fk_rejects_cross_chat(
    session: AsyncSession,
    parent: str,
) -> None:
    mapped_tables()
    clock, guid = FakeClock(), GUIDManager()
    chats = ConversationRepository(session, guid, clock)
    one = await chats.get_or_create('binding-test', str(uuid4()))
    two = await chats.get_or_create('binding-test', str(uuid4()))
    conversation = await EventRepository(session, guid, clock).open_conversation(one.id)
    if parent == 'agent_run':
        statement = text(
            "INSERT INTO agent_run (id, chat_id, conversation_id, agent, runtime_kind, kind, workspace_key, prompt, timeout_s, created_by, created_at, updated_at) VALUES (:id, :chat, :conversation, 'scout', 'api', 'turn', 'test', 'question', 60, 'test', now(), now())",
        )
    else:
        statement = text(
            "INSERT INTO interaction (id, chat_id, conversation_id, kind, prompt, expires_at, created_at, updated_at) VALUES (:id, :chat, :conversation, 'ask_user', 'question', now(), now(), now())",
        )
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                statement,
                {'id': uuid4(), 'chat': two.id, 'conversation': conversation.id},
            )


async def test_anchor_event_pointer_survives_detach_and_upsert(
    session: AsyncSession,
) -> None:
    mapped_tables()
    clock, guid = FakeClock(), GUIDManager()
    service = InteractionAnchorService(guid, clock)
    repository = InteractionRepository(session, guid, service)
    card, _ = await repository.create(
        'binding-test',
        str(uuid4()),
        InteractionSpec(kind='ask_user', prompt='Question?'),
        clock.now(),
        clock.now() + timedelta(days=1),
    )
    assert card.conversation_id is not None
    events = await EventRepository(session, guid, clock).read(card.conversation_id)
    event = next(
        event
        for event in events
        if event.kind == 'card' and event.interaction_id == card.id
    )
    await service.delivered(session, card.id, 'external:42')
    await service.detach(session, card.id, preserve_reply=True)
    mappings = DeliveryRepository(session, guid)
    record = await mappings.lookup('binding-test', card.chat, 'external:42')
    assert record is not None
    assert record.event_id == event.id
    await AnchorRepository(session, guid).record(
        'binding-test',
        card.chat,
        'external:42',
        'external_push',
        clock.now(),
    )
    record = await mappings.lookup('binding-test', card.chat, 'external:42')
    assert record is not None
    assert record.event_id == event.id
    assert (await service.find(session, identifier=card.id))[0].id == event.id


async def test_unbound_parent_and_mixed_batch_do_not_allocate_seq(
    session: AsyncSession,
) -> None:
    mapped_tables()
    clock, guid = FakeClock(), GUIDManager()
    chat = await ConversationRepository(session, guid, clock).get_or_create(
        'binding-test',
        str(uuid4()),
    )
    events = EventRepository(session, guid, clock)
    conversation = await events.open_conversation(chat.id)
    parent = InteractionRecord(
        id=uuid4(),
        chat_id=chat.id,
        kind='ask_user',
        prompt='legacy',
        expires_at=clock.now() + timedelta(days=1),
        created_at=clock.now(),
        updated_at=clock.now(),
    )
    session.add(parent)
    await session.flush()
    for ended in [False, True]:
        if ended:
            await events.end_conversation(conversation.id)
        with pytest.raises(ValueError, match='same conversation'):
            await events.append(
                conversation.id,
                [EventDraft(author='system', interaction_id=parent.id)],
            )
    parent.conversation_id = conversation.id
    await session.flush()
    with pytest.raises(ValueError, match='existing work'):
        await events.append(
            conversation.id,
            [
                EventDraft(author='system', interaction_id=parent.id),
                EventDraft(author='system'),
            ],
        )
    assert await events.read(conversation.id) == []


async def test_retained_api_card_reuses_its_event_and_checks_full_request_fingerprint(
    session: AsyncSession,
) -> None:
    guid, clock = GUIDManager(), FakeClock()
    anchors = InteractionAnchorService(guid, clock)
    repository = InteractionRepository(session, guid, anchors)
    target = uuid4().hex
    spec = InteractionSpec(
        kind='ask_user',
        prompt='same text',
        api_key=target,
        idempotency_key='messages:retry',
        request_fingerprint='original-delivery-options',
    )
    first, _ = await repository.create(
        'card-retry',
        target,
        spec,
        clock.now(),
        clock.now() + timedelta(days=1),
    )
    await repository.cancel_one(first.id, clock.now())
    repeated, _ = await repository.create(
        'card-retry',
        target,
        spec,
        clock.now(),
        clock.now() + timedelta(days=1),
    )
    assert repeated.id == first.id
    assert repeated.status == 'pending'
    with pytest.raises(ValueError, match='Idempotency conflict'):
        await repository.create(
            'card-retry',
            target,
            spec.model_copy(update={'request_fingerprint': 'changed-copy-action'}),
            clock.now(),
            clock.now() + timedelta(days=1),
        )
    assert first.conversation_id is not None
    events = await EventRepository(session, guid, clock).read(first.conversation_id)
    assert [event.kind for event in events] == ['card', 'revision']
    assert events[0].interaction_id == first.id
    assert events[1].target_id == events[0].id
    assert isinstance(events[1].body, dict)
    assert events[1].body['non_replay'] is True


async def test_tool_child_run_keeps_its_parent_conversation_after_new(
    session: AsyncSession,
) -> None:
    clock, guid = FakeClock(), GUIDManager()
    conversations = ConversationRepository(session, guid, clock)
    chat = await conversations.get_or_create('child-run-review', uuid4().hex)
    origin = RunOrigin(
        agent='scout',
        actor='telegram:42',
        channel=chat.channel,
        chat=chat.chat_id,
    )
    repository = RunRepository(session, guid)
    parent = await repository.start_local(
        origin,
        'input',
        creator='test',
        timeout_s=60,
        lease=timedelta(seconds=30),
        clock=clock,
    )
    reset = await conversations.reset(chat, chat.compact_version)
    assert reset is not None
    child, _ = await repository.create(
        RunSpec(
            kind='work',
            executors=(f'{uuid4().hex}/codex/main',),
            payload={},
            origin=(chat.channel, chat.chat_id),
            origin_scope=origin.model_copy(
                update={'run_id': parent.run, 'run_claim': parent},
            ),
        ),
        'test',
        None,
        clock.now(),
    )
    assert child.conversation_id == chat.event_conversation_id
    assert child.conversation_id != reset.event_conversation_id
    record = await session.get(AgentRunRecord, child.id)
    assert record is not None
    assert record.parent_run_id == parent.run


@pytest.mark.parametrize('legacy_kind', ['message', 'notice'])
async def test_legacy_interaction_uses_backfilled_mapping_without_anchor_table(
    session: AsyncSession,
    legacy_kind: str,
) -> None:
    from app.contracts.channels import MessageOptions
    from app.features.conversations.outbox import OutboxService
    from app.features.conversations.sources.sqlalchemy import EventRecord

    clock, guid = FakeClock(), GUIDManager()
    anchors = InteractionAnchorService(guid, clock)
    repository = InteractionRepository(session, guid, anchors)
    card, _ = await repository.create(
        'binding-test',
        str(uuid4()),
        InteractionSpec(kind='ask_user', prompt='Legacy?'),
        clock.now(),
        clock.now() + timedelta(days=1),
    )
    assert card.anchor_id is not None
    event = await session.get(EventRecord, card.anchor_id)
    assert event is not None
    event.kind = legacy_kind
    event.interaction_id = None
    await session.flush()
    mappings = DeliveryRepository(session, guid)
    await mappings.record_receipt(
        event.id,
        'legacy:42',
        {
            'legacy': True,
            'interaction_id': str(card.id),
            'agent': 'scout',
            'operation': 'message',
            'payload': {'text': 'Legacy?'},
        },
    )
    current = await repository.get(card.id)
    assert current.anchor_id == event.id
    assert current.external_message_id == 'legacy:42'
    assert current.agent == 'scout'
    controller = await mappings.controller(event.id)
    assert controller is not None
    assert controller.interaction_id == card.id
    await repository.cancel_one(card.id, clock.now())
    await OutboxService(MagicMock(), guid, clock).revise(
        session,
        event.id,
        options=MessageOptions(),
        controller_set=True,
    )
    assert await mappings.controller(event.id) is None
    retired = await repository.get(card.id)
    assert retired.external_message_id == f'interaction:{card.id}'
    assert retired.status == 'cancelled'
