import asyncio
from collections.abc import AsyncGenerator
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from typing import Literal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.channels import ActionButton
from app.features.conversations.delivery import Delivery, DeliveryError
from app.features.conversations.delivery_worker import DeliveryWorker
from app.features.conversations.repositories.ownership import (
    EventOwnershipRepository,
    OwnedMessage,
)
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.interactions.entities import Choice, InteractionSpec
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.repositories import InteractionRepository
from app.features.interactions.services import InteractionService
from app.features.messages.event_auth import EventPrincipal
from app.features.messages.event_schemas import CreateEvent, Revision
from app.features.messages.events import EventHTTP
from app.features.messages.exceptions import (
    IdempotencyMismatchError,
    MessageNotFoundError,
)
from app.features.messages.receipts import MessageReceipts
from lib.database import DatabaseManager
from tests.helpers.clock import FakeClock
from tests.integration.app.features.interactions import test_interactions_pg

from .test_event_http_pg import http_service, principal

setup = test_interactions_pg.setup
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]
type Lifecycle = tuple[EventHTTP, EventPrincipal, DeliveryWorker, AsyncMock]


@pytest.fixture
async def lifecycle(session: AsyncSession) -> AsyncGenerator[Lifecycle]:
    channel = 'lifecycle-' + uuid4().hex
    http = http_service(session, channel)
    http.clock = FakeClock(http.clock.now())
    caller = principal()
    from app.contracts.auth import ApiMessageTarget

    caller = EventPrincipal(
        replace(caller.client, messages=ApiMessageTarget(channel, '42')),
    )
    session.info['delivery_receipts'] = MessageReceipts(http.guid).settled

    async def sent(delivery: Delivery) -> str | None:
        return (
            uuid4().hex if delivery.plan.operation in ('message', 'artifact') else None
        )

    send = AsyncMock(side_effect=sent)
    worker = DeliveryWorker(http.database, http.guid, channel, send)
    try:
        yield http, caller, worker, send
    finally:
        await worker.drain()
        await http.dispose()


async def drain(worker: DeliveryWorker) -> None:
    for _ in range(32):
        if not await worker.deliver_once():
            return
    pytest.fail('Delivery did not settle')


async def owned(
    http: EventHTTP,
    caller: EventPrincipal,
    identifier: UUID,
) -> OwnedMessage:
    async with http.database.session() as session:
        result = await EventOwnershipRepository(
            session,
            http.guid,
            http.clock.now(),
        ).find(
            caller.client.key,
            identifier,
        )
        assert result is not None
        return result


def decision(value: str = 'yes') -> ActionButton:
    return ActionButton(kind='decision', label=value.title(), value=value)


async def test_unkeyed_event_ownership_survives_receipt_retention_and_noops_do_not_append(
    lifecycle: Lifecycle,
    session: AsyncSession,
) -> None:
    http, caller, worker, send = lifecycle
    first, _ = await http.create(CreateEvent(text='hello'), caller, None)
    await drain(worker)
    assert isinstance(http.clock, FakeClock)
    http.clock.advance(timedelta(hours=25))
    revised, _ = await http.mutate(
        first.event.id,
        caller,
        'revision',
        Revision(text='updated'),
    )
    assert revised.receipt is not None
    assert revised.receipt.delivery_status == 'pending'
    await drain(worker)
    current = await owned(http, caller, first.event.id)
    assert isinstance(current.content, dict)
    assert current.content['text'] == 'updated'
    repeated, unchanged = await http.mutate(
        first.event.id,
        caller,
        'revision',
        Revision(text='updated'),
    )
    assert unchanged
    assert repeated.event.id == revised.event.id
    deleted, _ = await http.mutate(first.event.id, caller, 'retraction')
    await drain(worker)
    again, unchanged = await http.mutate(first.event.id, caller, 'retraction')
    assert unchanged
    assert again.event.id == deleted.event.id
    from app.core.exceptions import InvalidRequestError

    with pytest.raises(InvalidRequestError):
        await http.mutate(first.event.id, caller, 'revision', Revision(text='too late'))
    assert send.await_count == 3
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(
                EventRecord.conversation_id == first.event.conversation_id,
            ),
        )
        == 3
    )


@pytest.mark.parametrize('operation', ['revision', 'retraction', 'cancellation'])
async def test_mutations_replay_pending_and_settled_receipts_without_rewriting_history(
    lifecycle: Lifecycle,
    session: AsyncSession,
    operation: Literal['revision', 'retraction', 'cancellation'],
) -> None:
    http, caller, worker, send = lifecycle
    first, _ = await http.create(
        CreateEvent(kind='card', text='Before', actions=(decision(),)),
        caller,
        None,
    )
    await drain(worker)
    row = await session.get(EventRecord, first.event.id)
    assert row is not None
    before = row.api_key, deepcopy(row.body)
    identifier = (
        first.event.interaction_id if operation == 'cancellation' else first.event.id
    )
    assert identifier is not None
    body = Revision(text='After') if operation == 'revision' else None
    changed, _ = await http.mutate(identifier, caller, operation, body, key='once')
    assert changed.receipt is not None
    assert changed.receipt.delivery_status == 'pending'
    assert (await http.mutate(identifier, caller, operation, body, key='once'))[
        0
    ] == changed
    assert send.await_count == 1
    await drain(worker)
    repeated, replayed = await http.mutate(
        identifier,
        caller,
        operation,
        body,
        key='once',
    )
    assert replayed
    assert repeated.event.id == changed.event.id
    assert repeated.receipt is not None
    assert repeated.receipt.delivery_status == 'sent'
    assert (
        repeated.receipt.status
        == {
            'revision': 'updated',
            'retraction': 'deleted',
            'cancellation': 'cancelled',
        }[operation]
    )
    assert send.await_count == 2
    await session.refresh(row)
    assert (row.api_key, row.body) == before
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(
                EventRecord.conversation_id == first.event.conversation_id,
            ),
        )
        == 2
    )
    if operation == 'revision':
        with pytest.raises(IdempotencyMismatchError):
            await http.mutate(
                identifier,
                caller,
                operation,
                Revision(text='Different'),
                key='once',
            )


@pytest.mark.parametrize('operation', ['revision', 'retraction'])
@pytest.mark.parametrize('foreign', ['key', 'channel', 'chat', 'agent', 'missing'])
async def test_event_mutations_hide_foreign_ownership(
    lifecycle: Lifecycle,
    operation: Literal['revision', 'retraction'],
    foreign: str,
) -> None:
    from app.contracts.auth import ApiMessageTarget
    from app.core.exceptions import AppError

    http, caller, worker, send = lifecycle
    first, _ = await http.create(
        CreateEvent(text='private', agent='scout'),
        caller,
        None,
    )
    await drain(worker)
    client = caller.client
    assert client.messages is not None
    if foreign == 'key':
        client = replace(client, key='other')
    elif foreign == 'agent':
        client = replace(client, agents=frozenset())
    elif foreign in {'channel', 'chat'}:
        client = replace(
            client,
            messages=ApiMessageTarget(
                'other' if foreign == 'channel' else client.messages.channel,
                'other' if foreign == 'chat' else client.messages.chat,
            ),
        )
    with pytest.raises(AppError) as error:
        await http.mutate(
            uuid4() if foreign == 'missing' else first.event.id,
            EventPrincipal(client),
            operation,
            Revision(text='foreign') if operation == 'revision' else None,
        )
    assert error.value.status == 404
    assert send.await_count == 1


@pytest.mark.parametrize('operation', ['revision', 'retraction'])
async def test_failed_delivery_keeps_committed_text_but_failed_deletion_restores_mutability(
    lifecycle: Lifecycle,
    session: AsyncSession,
    operation: Literal['revision', 'retraction'],
) -> None:
    http, caller, worker, send = lifecycle
    first, _ = await http.create(
        CreateEvent(kind='card', text='Before', actions=(decision(),)),
        caller,
        None,
    )
    await drain(worker)
    changed, _ = await http.mutate(
        first.event.id,
        caller,
        operation,
        Revision(text='Committed') if operation == 'revision' else None,
        key='failed',
    )
    send.side_effect = DeliveryError('HTTP_400')
    await drain(worker)
    repeated, _ = await http.mutate(
        first.event.id,
        caller,
        operation,
        Revision(text='Committed') if operation == 'revision' else None,
        key='failed',
    )
    assert repeated.event.id == changed.event.id
    assert repeated.receipt is not None
    assert repeated.receipt.status == 'committed_delivery_failed'
    current = await owned(http, caller, first.event.id)
    assert not current.deleted
    if operation == 'revision':
        assert isinstance(current.content, dict)
        assert current.content['text'] == 'Committed'
        assert current.interaction_id is not None
        interaction = await InteractionRepository(session, http.guid, http.anchors).get(
            current.interaction_id,
        )
        assert interaction.prompt == 'Committed'
    send.side_effect = lambda delivery: (
        uuid4().hex if delivery.plan.operation in ('message', 'artifact') else None
    )
    await http.mutate(first.event.id, caller, 'revision', Revision(text='Retry works'))
    await drain(worker)
    current = await owned(http, caller, first.event.id)
    assert isinstance(current.content, dict)
    assert current.content['text'] == 'Retry works'


@pytest.mark.parametrize('label', [None, 'Merged'])
async def test_system_cancel_and_api_labels_survive_text_edits_and_reset_on_replacement(
    lifecycle: Lifecycle,
    session: AsyncSession,
    label: str | None,
) -> None:
    http, caller, worker, send = lifecycle
    first, _ = await http.create(
        CreateEvent(kind='card', text='Choose', actions=(decision(),)),
        caller,
        None,
    )
    await drain(worker)
    original = await owned(http, caller, first.event.id)
    assert original.interaction_id is not None
    repository = InteractionRepository(session, http.guid, http.anchors)
    await repository.cancel_one(original.interaction_id, http.clock.now())
    await drain(worker)
    assert (await owned(http, caller, first.event.id)).snapshot() == original.snapshot()
    await http.mutate(original.interaction_id, caller, 'cancellation', label=label)
    await drain(worker)
    for index, text in enumerate(('Updated question', 'Summary')):
        if index:
            assert isinstance(http.clock, FakeClock)
            http.clock.advance(timedelta(hours=25))
        await http.mutate(first.event.id, caller, 'revision', Revision(text=text))
        await drain(worker)
        current = await owned(http, caller, first.event.id)
        assert current.closed_label == label
        assert current.closed_label_code == (
            'label.auto_handled' if label is None else None
        )
        assert send.await_args is not None
        keyboard = send.await_args.args[0].plan.payload['reply_markup'][
            'inline_keyboard'
        ]
        assert keyboard[0][0]['text'] == (label or 'Handled automatically')
    await http.mutate(
        first.event.id,
        caller,
        'revision',
        Revision(actions=(decision('new'),)),
    )
    await drain(worker)
    replaced = await owned(http, caller, first.event.id)
    assert replaced.closed_label is replaced.closed_label_code is None
    assert replaced.interaction_id is not None
    assert replaced.interaction_id != original.interaction_id
    await http.mutate(replaced.interaction_id, caller, 'cancellation', label='Done')
    await drain(worker)
    assert (await owned(http, caller, first.event.id)).closed_label == 'Done'


@pytest.mark.parametrize('extra', [timedelta(0), timedelta(seconds=1)])
async def test_event_ownership_expires_strictly_after_thirty_days(
    lifecycle: Lifecycle,
    extra: timedelta,
) -> None:
    http, caller, worker, _ = lifecycle
    first, _ = await http.create(CreateEvent(text='hello'), caller, None)
    await drain(worker)
    assert isinstance(http.clock, FakeClock)
    http.clock.advance(timedelta(days=30) + extra)
    if extra:
        with pytest.raises(MessageNotFoundError):
            await http.mutate(first.event.id, caller, 'retraction')
    else:
        await http.mutate(first.event.id, caller, 'retraction')


async def test_expired_card_cannot_add_an_api_owner_snapshot(
    lifecycle: Lifecycle,
    session: AsyncSession,
) -> None:
    http, caller, worker, _ = lifecycle
    first, _ = await http.create(
        CreateEvent(kind='card', text='Before', actions=(decision(),)),
        caller,
        None,
    )
    await drain(worker)
    row = await session.get(EventRecord, first.event.id)
    assert row is not None
    before = row.api_key, deepcopy(row.body)
    previous = await owned(http, caller, first.event.id)
    assert previous.interaction_id is not None
    assert isinstance(http.clock, FakeClock)
    http.clock.advance(timedelta(days=2))
    repository = InteractionRepository(session, http.guid, http.anchors)
    await repository.expire(http.clock.now())
    with pytest.raises(InteractionRefusedError):
        await http.mutate(
            previous.interaction_id,
            caller,
            'cancellation',
            label='Too late',
        )
    assert (await owned(http, caller, first.event.id)).closed_label is None
    await session.refresh(row)
    assert (row.api_key, row.body) == before
    revisions = list(
        await session.scalars(
            select(EventRecord).where(EventRecord.target_id == row.id),
        ),
    )
    assert revisions
    assert all(
        isinstance(event.body, dict) and 'owner' not in event.body
        for event in revisions
    )


@pytest.mark.parametrize('change', ['target', 'urgency', 'actions', 'agent'])
async def test_unsettled_event_key_rejects_changed_target_or_delivery_request(
    lifecycle: Lifecycle,
    session: AsyncSession,
    change: str,
) -> None:
    from app.features.messages.event_schemas import EventTarget

    http, caller, _, send = lifecycle
    body = CreateEvent(text='same text')
    first, _ = await http.create(body, caller, 'once')
    changed = (
        body.model_copy(
            update={
                'target': EventTarget(
                    channel=caller.client.messages.channel,
                    chat='other',
                ),
            },
        )
        if change == 'target' and caller.client.messages is not None
        else body.model_copy(update={'urgency': 'silent'})
        if change == 'urgency'
        else body.model_copy(
            update={
                'actions': (
                    ActionButton(
                        kind='link',
                        label='Open',
                        value='https://example.com',
                    ),
                ),
            },
        )
        if change == 'actions'
        else body.model_copy(update={'agent': 'scout'})
    )
    if change == 'target':
        from app.features.messages.exceptions import ForbiddenTargetError

        with pytest.raises(ForbiddenTargetError):
            await http.create(changed, caller, 'once')
    else:
        with pytest.raises(IdempotencyMismatchError):
            await http.create(changed, caller, 'once')
    assert (await http.create(body, caller, 'once'))[0].event.id == first.event.id
    send.assert_not_awaited()
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(
                EventRecord.conversation_id == first.event.conversation_id,
            ),
        )
        == 1
    )


async def test_event_replay_stays_bound_to_its_original_conversation_after_reset(
    lifecycle: Lifecycle,
    session: AsyncSession,
) -> None:
    from app.features.conversations.repositories import ConversationRepository
    from app.features.conversations.sources.sqlalchemy import EventConversationRecord

    http, caller, _, send = lifecycle
    body = CreateEvent(text='one input')
    first, _ = await http.create(body, caller, 'once')
    segment = await session.get(EventConversationRecord, first.event.conversation_id)
    assert segment is not None
    repository = ConversationRepository(session, http.guid, http.clock)
    assert caller.client.messages is not None
    chat = await repository.get_or_create(
        caller.client.messages.channel,
        caller.client.messages.chat,
    )
    replacement = await repository.reset(chat, chat.compact_version)
    assert replacement is not None
    replay, repeated = await http.create(body, caller, 'once')
    assert repeated
    assert replay.event.id == first.event.id
    assert replay.event.conversation_id != replacement.event_conversation_id
    send.assert_not_awaited()


@pytest.mark.parametrize(
    'scenario',
    [
        'plain',
        'pending',
        'links_only',
        'expired',
        'system_cancelled',
        'answered',
        'refused_swap',
        'refused_remove',
        'refused_delete',
        'closed_conversation',
        'http_created',
        'superseded',
    ],
)
async def test_card_anchor_invariants_across_event_operation_sequences(
    lifecycle: Lifecycle,
    session: AsyncSession,
    scenario: str,
) -> None:
    from app.features.conversations.repositories.delivery import DeliveryRepository
    from app.features.identities.sources.sqlalchemy import UserRecord
    from app.features.interactions.entities import InteractionResponse

    http, caller, worker, send = lifecycle
    repository = InteractionRepository(session, http.guid, http.anchors)
    account = uuid4()
    session.add(
        UserRecord(
            id=account,
            handle=account.hex,
            display_name='Reader',
            created_at=http.clock.now(),
            updated_at=http.clock.now(),
        ),
    )
    await session.flush()
    links = (ActionButton(kind='link', label='PR', value='https://example.com/42'),)
    if scenario in {'http_created', 'superseded'}:
        from app.features.messages.schemas import PushMessageRequest

        assert caller.client.messages is not None
        card, _ = await repository.create(
            caller.client.messages.channel,
            caller.client.messages.chat,
            InteractionSpec(
                kind='ask_user',
                prompt='PR 42',
                agent='scout',
                choices=(Choice(label='Yes', value='yes'),)
                if scenario == 'http_created'
                else (),
                api_key=caller.client.key,
                context={'pr': 42},
                request=PushMessageRequest(
                    text='PR 42',
                    agent='scout',
                    context={'pr': 42},
                    actions=(decision(),) if scenario == 'http_created' else (),
                ).model_dump(mode='json'),
            ),
            http.clock.now(),
            http.clock.now() + timedelta(days=1),
        )
        assert card.anchor_id is not None
        first = await http.get(card.anchor_id, caller)
    else:
        first, _ = await http.create(
            CreateEvent(
                kind='message' if scenario == 'plain' else 'card',
                text='PR 42',
                agent='scout',
                context={'pr': 42},
                actions=() if scenario == 'plain' else (decision(), *links),
            ),
            caller,
            None,
        )
    await drain(worker)
    root = await owned(http, caller, first.event.id)
    message = root.external_message_id
    assert message is not None
    initial = await session.get(EventRecord, first.event.id)
    assert initial is not None
    snapshot = deepcopy(initial.body)
    retired = []
    anchors = {}

    async def check() -> OwnedMessage:
        session.expire_all()
        current = await owned(http, caller, first.event.id)
        assert current.id == first.event.id
        assert current.external_message_id == message
        assert isinstance(current.content, dict)
        assert current.content['agent'] == 'scout'
        assert current.content['context'] == {'pr': 42}
        controller = await DeliveryRepository(session, http.guid).controller(
            first.event.id,
        )
        assert (
            controller.interaction_id if controller else None
        ) == current.interaction_id
        for identifier in current.interaction_ids:
            item = await repository.get(identifier)
            if identifier not in anchors:
                anchors[identifier] = item.anchor_id
            assert item.anchor_id == anchors[identifier]
            if identifier == current.interaction_id:
                assert item.external_message_id == message
                if current.deleted:
                    assert item.status != 'pending'
        for identifier in retired:
            item = await repository.get(identifier)
            assert item.status in {'cancelled', 'resolved', 'consumed', 'expired'}
            assert item.external_message_id == f'interaction:{item.id}'
            with pytest.raises(InteractionRefusedError):
                await repository.resolve(
                    identifier,
                    account,
                    InteractionResponse(index=0, via='button')
                    if item.choices
                    else InteractionResponse(text='Yes', via='text'),
                    http.clock.now(),
                )
        await session.refresh(initial)
        assert initial.body == snapshot
        return current

    current = await check()
    if scenario in {'expired', 'system_cancelled', 'answered'}:
        assert current.interaction_id is not None
        if scenario == 'expired':
            assert isinstance(http.clock, FakeClock)
            http.clock.advance(timedelta(days=2))
            await repository.expire(http.clock.now())
        elif scenario == 'system_cancelled':
            await repository.cancel_one(current.interaction_id, http.clock.now())
        else:
            await repository.resolve(
                current.interaction_id,
                account,
                InteractionResponse(index=0, value='yes', via='button'),
                http.clock.now(),
            )
        await drain(worker)
    if scenario == 'superseded':
        assert caller.client.messages is not None
        await repository.create(
            caller.client.messages.channel,
            caller.client.messages.chat,
            InteractionSpec(kind='ask_user', prompt='Another question', agent='scout'),
            http.clock.now(),
            http.clock.now() + timedelta(days=1),
        )
        await drain(worker)
    if scenario == 'closed_conversation':
        await http.history(session, caller.client).close(first.event.conversation_id)
        await drain(worker)
    operations = (
        'remove',
        'text',
        'add',
        'cancel',
        'text',
        'swap',
        'answer',
        'remove',
        'add',
        'swap',
        'delete',
        'delete',
    )
    if scenario.startswith('refused_'):
        operations = (scenario,)
    elif scenario == 'links_only':
        operations = ('links', 'remove', 'add_links')
    elif scenario == 'http_created':
        operations = ('remove', 'add')
    elif scenario == 'superseded':
        operations = ('add',)
    for step, operation in enumerate(operations):
        current = await check()
        previous = current.interaction_id
        if operation == 'answer':
            assert previous is not None
            await repository.resolve(
                previous,
                account,
                InteractionResponse(index=0, value='no', via='api'),
                http.clock.now(),
            )
        elif operation == 'cancel':
            assert previous is not None
            await http.mutate(previous, caller, 'cancellation', label='Merged')
        else:
            retract = operation in {'delete', 'refused_delete'}
            actions = (
                ()
                if operation in {'remove', 'refused_remove'}
                else links
                if operation == 'links'
                else (decision(), *links)
                if operation == 'add_links'
                else (decision(),)
                if operation == 'add'
                else (ActionButton(kind='decision', label=f'No {step}', value='no'),)
            )
            body = (
                None
                if retract
                else Revision(text=f'PR 42 step {step}')
                if operation == 'text'
                else Revision(actions=actions)
            )
            changed, unchanged = await http.mutate(
                first.event.id,
                caller,
                'retraction' if retract else 'revision',
                body,
            )
            if operation in {'swap', 'refused_swap'} or (
                operation in {'remove', 'refused_remove', 'links'}
                and previous is not None
            ):
                assert not unchanged
            if previous is not None and operation not in {
                'text',
                'delete',
                'refused_delete',
            }:
                retired.append(previous)
            if operation.startswith('refused_'):
                send.side_effect = DeliveryError('HTTP_400')
                await drain(worker)
                failed = await http.get(changed.event.id, caller)
                assert failed.receipt is not None
                assert failed.receipt.delivery_status == 'failed'
                assert not (await owned(http, caller, first.event.id)).deleted
        await drain(worker)
        current = await check()
        if operation in {'remove', 'links', 'refused_remove'}:
            assert current.interaction_id is None
        elif operation in {'add', 'add_links', 'swap', 'refused_swap'}:
            assert current.interaction_id is not None
            assert (await repository.get(current.interaction_id)).status == 'pending'


async def test_http_card_replacement_keeps_custom_expiry_urgency_and_root(
    lifecycle: Lifecycle,
    session: AsyncSession,
) -> None:
    from app.features.messages.schemas import PushMessageRequest

    http, caller, worker, send = lifecycle
    assert caller.client.messages is not None
    repository = InteractionRepository(session, http.guid, http.anchors)
    card, _ = await repository.create(
        caller.client.messages.channel,
        caller.client.messages.chat,
        InteractionSpec(
            kind='options',
            prompt='Choose',
            choices=(Choice(label='Old', value='old'),),
            api_key=caller.client.key,
            urgency='silent',
            request=PushMessageRequest(text='Choose', urgency='silent').model_dump(
                mode='json',
            )
            | {'expires_in_s': 600},
        ),
        http.clock.now(),
        http.clock.now() + timedelta(seconds=600),
    )
    assert card.anchor_id is not None
    await drain(worker)
    assert isinstance(http.clock, FakeClock)
    http.clock.advance(timedelta(seconds=60))
    changed, _ = await http.mutate(
        card.anchor_id,
        caller,
        'revision',
        Revision(actions=(decision('new'),)),
    )
    await drain(worker)
    current = await owned(http, caller, card.anchor_id)
    assert current.interaction_id is not None
    replacement = await repository.get(current.interaction_id)
    assert replacement.expires_at == http.clock.now() + timedelta(seconds=600)
    assert isinstance(current.content, dict)
    assert current.content['expires_in_s'] == 600
    assert current.content['urgency'] == 'silent'
    assert changed.receipt is not None
    assert changed.receipt.anchor_id == card.anchor_id
    assert send.await_args is not None
    row = await session.get(EventRecord, changed.event.id)
    assert row is not None
    assert isinstance(row.body, dict)
    metadata = row.body['delivery']
    assert isinstance(metadata, dict)
    options = metadata['options']
    assert isinstance(options, dict)
    assert options['urgency'] == 'silent'


async def test_delayed_answer_keyboard_cannot_overwrite_a_replacement(
    lifecycle: Lifecycle,
    session: AsyncSession,
) -> None:
    from app.features.identities.sources.sqlalchemy import UserRecord
    from app.features.interactions.entities import InteractionResponse

    http, caller, worker, send = lifecycle
    account = uuid4()
    session.add(
        UserRecord(
            id=account,
            handle=account.hex,
            display_name='Reader',
            created_at=http.clock.now(),
            updated_at=http.clock.now(),
        ),
    )
    await session.flush()
    first, _ = await http.create(
        CreateEvent(kind='card', text='Choose', actions=(decision(),)),
        caller,
        None,
    )
    await drain(worker)
    assert first.event.interaction_id is not None
    repository = InteractionRepository(session, http.guid, http.anchors)
    previous = await repository.resolve(
        first.event.interaction_id,
        account,
        InteractionResponse(index=0, value='yes', via='button'),
        http.clock.now(),
    )
    changed, _ = await http.mutate(
        first.event.id,
        caller,
        'revision',
        Revision(actions=(decision('new'),)),
    )
    before = await session.scalar(
        select(func.count())
        .select_from(EventRecord)
        .where(EventRecord.conversation_id == first.event.conversation_id),
    )
    await repository._queue_actions(previous, 'Stale answer', http.clock.now())
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(EventRecord.conversation_id == first.event.conversation_id),
        )
        == before
    )
    await drain(worker)
    current = await owned(http, caller, first.event.id)
    assert current.interaction_id is not None
    assert current.interaction_id != previous.id
    assert (await repository.get(current.interaction_id)).status == 'pending'
    assert changed.event.interaction_id == current.interaction_id
    assert send.await_args is not None
    markup = send.await_args.args[0].plan.payload['reply_markup']
    assert (
        markup['inline_keyboard'][0][0]['callback_data']
        == f'i:{current.interaction_id.hex}:0'
    )


@pytest.mark.parametrize('operation', ['revision', 'retraction', 'cancellation'])
@pytest.mark.parametrize('failure', [RuntimeError, asyncio.CancelledError])
async def test_failed_mutation_rolls_back_ownership_and_releases_the_same_key(
    lifecycle: Lifecycle,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    operation: Literal['revision', 'retraction', 'cancellation'],
    failure: type[BaseException],
) -> None:
    from app.features.conversations.repositories.events import EventRepository
    from app.features.messages.sources.sqlalchemy import PushRecord

    http, caller, worker, _ = lifecycle
    first, _ = await http.create(
        CreateEvent(kind='card', text='Before', actions=(decision(),)),
        caller,
        None,
    )
    await drain(worker)
    snapshot = (await owned(http, caller, first.event.id)).snapshot()
    identifier = (
        first.event.interaction_id if operation == 'cancellation' else first.event.id
    )
    assert identifier is not None
    body = Revision(text='After') if operation == 'revision' else None
    with monkeypatch.context() as patch:
        patch.setattr(
            EventRepository,
            'append',
            AsyncMock(side_effect=failure('append failed')),
        )
        with pytest.raises(failure):
            await http.mutate(identifier, caller, operation, body, key='retry')
    assert (await owned(http, caller, first.event.id)).snapshot() == snapshot
    assert (
        await session.scalar(
            select(func.count())
            .select_from(PushRecord)
            .where(PushRecord.idempotency_key == 'retry'),
        )
        == 0
    )
    changed, replayed = await http.mutate(
        identifier,
        caller,
        operation,
        body,
        key='retry',
    )
    assert not replayed
    assert changed.event.id != first.event.id
    await drain(worker)


async def test_answer_keyboard_releases_its_transaction_before_transport_timeout(
    setup: tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.contracts.auth import ApiMessageTarget
    from app.features.messages.interactions import CreateInteraction, InteractionHTTP
    from app.features.messages.push_store import PushStore

    interactions, database, account, notifier, clock = setup
    async with database.session() as session:
        http = http_service(session, 'assistant')
    http.database = database
    http.clock = clock
    caller = principal()
    caller = EventPrincipal(
        replace(caller.client, messages=ApiMessageTarget('assistant', str(account))),
    )
    store = PushStore(lambda: database, http.guid, clock)
    card, _ = await InteractionHTTP(interactions, AsyncMock(), store).create(
        CreateInteraction(
            kind='options',
            prompt='Choose',
            choices=({'label': 'Yes', 'value': 'yes'},),
        ),
        caller.client,
        None,
    )
    assert card.anchor_id is not None
    database.session_info['outbox_delivery'] = lambda channel: channel == 'assistant'
    for factory in database.session_makers.values():
        factory.configure(info=database.session_info)
    entered = asyncio.Event()
    deadlines = []
    timeout = asyncio.timeout

    def capture_timeout(delay: float | None) -> asyncio.Timeout:
        deadline = timeout(None)
        deadlines.append(deadline)
        return deadline

    async def blocked(*args: object, **kwargs: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        'app.features.interactions.services._lock_deadline',
        capture_timeout,
    )
    notifier.set_actions.side_effect = blocked
    task = asyncio.create_task(interactions.lock(card, 'Closed'))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            changed, _ = await http.mutate(
                card.anchor_id,
                caller,
                'revision',
                Revision(actions=()),
            )
            assert changed.event.id != card.anchor_id
            assert len(deadlines) == 1
            deadlines[0].reschedule(asyncio.get_running_loop().time())
            await task
        assert deadlines[0].expired()
        current = await interactions.get(card.id)
        assert current.external_message_id == f'interaction:{card.id}'
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await http.dispose()


@pytest.mark.parametrize('kind', ['message', 'card'])
async def test_retraction_cancels_current_card_without_retiring_its_root_mapping(
    lifecycle: Lifecycle,
    session: AsyncSession,
    kind: Literal['message', 'card'],
) -> None:
    http, caller, worker, _ = lifecycle
    first, _ = await http.create(
        CreateEvent(
            kind=kind,
            text='Choose',
            actions=(decision(),) if kind == 'card' else (),
        ),
        caller,
        None,
    )
    await drain(worker)
    if kind == 'message':
        await http.mutate(
            first.event.id,
            caller,
            'revision',
            Revision(actions=(decision(),)),
        )
        await drain(worker)
    original = await owned(http, caller, first.event.id)
    assert original.interaction_id is not None
    await http.mutate(
        first.event.id,
        caller,
        'revision',
        Revision(actions=(decision('new'),)),
    )
    await drain(worker)
    current = await owned(http, caller, first.event.id)
    assert current.interaction_id is not None
    assert current.interaction_id != original.interaction_id
    assert current.external_message_id is not None
    repository = InteractionRepository(session, http.guid, http.anchors)
    card = await repository.get(current.interaction_id)
    for _ in range(2):
        await http.mutate(first.event.id, caller, 'retraction')
        await drain(worker)
        session.expire_all()
        deleted = await owned(http, caller, first.event.id)
        assert deleted.deleted
        assert deleted.interaction_id == current.interaction_id
        assert deleted.external_message_id == current.external_message_id
        retained = await repository.get(current.interaction_id)
        assert retained.status == 'cancelled'
        assert retained.anchor_id == card.anchor_id
        assert retained.external_message_id == current.external_message_id
        retired = await repository.get(original.interaction_id)
        assert retired.status == 'cancelled'
        assert retired.external_message_id == f'interaction:{original.interaction_id}'
