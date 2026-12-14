from collections.abc import AsyncGenerator
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.contracts.auth import ApiClient, ApiMessageTarget
from app.contracts.channels import ActionButton, MessageMutationUnavailableError
from app.features.conversations.services import ConversationAnchorService
from app.features.interactions.entities import ResponseInput
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.services import InteractionService
from app.features.messages.exceptions import (
    IdempotencyInProgressError,
    IdempotencyMismatchError,
    MessageNotFoundError,
)
from app.features.messages.interactions import CreateInteraction, InteractionHTTP
from app.features.messages.lifecycle import MessageLifecycle
from app.features.messages.push import PushMessages
from app.features.messages.push_store import PushStore
from app.features.messages.schemas import (
    CancelInteractionRequest,
    EditMessageRequest,
    PushMessageRequest,
)
from app.features.messages.sources.sqlalchemy import OwnedMessageRecord
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.integration.app.features.interactions import test_interactions_pg

setup = test_interactions_pg.setup

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

type Setup = tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock]
type LifecycleSetup = tuple[PushMessages, MessageLifecycle, PushStore, ApiClient]


@pytest.fixture
async def lifecycle_setup(setup: Setup) -> AsyncGenerator[LifecycleSetup]:
    interactions, database, account, notifier, clock = setup
    store = PushStore(lambda: database, GUIDManager(), clock)
    client = ApiClient(
        key=uuid4().hex,
        agents=frozenset({'scout'}),
        messages=ApiMessageTarget(channel='assistant', chat=str(account)),
    )
    sender = PushMessages(
        notifier,
        ConversationAnchorService(database, GUIDManager(), clock),
        GUIDManager(),
        store,
        interactions,
    )
    try:
        yield sender, MessageLifecycle(store, notifier, interactions), store, client
    finally:
        async with database.transaction() as session:
            await session.execute(
                delete(OwnedMessageRecord).where(
                    OwnedMessageRecord.api_key == client.key,
                ),
            )


async def test_creation_without_header_records_durable_ownership(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    receipt, replayed = await sender.send(
        PushMessageRequest(text='hello'),
        client,
        None,
    )
    assert not replayed
    foreign = ApiClient(key='foreign', agents=client.agents, messages=client.messages)
    with pytest.raises(MessageNotFoundError):
        await lifecycle.mutate(receipt.anchor_id, foreign, 'delete', None, None)
    setup[4].advance(timedelta(hours=25))
    await store.sweep()
    result = await lifecycle.mutate(
        receipt.anchor_id,
        client,
        'edit',
        EditMessageRequest(text='updated'),
        None,
    )
    assert result.status == 'updated'
    async with store.owned(client.key, receipt.anchor_id) as owned:
        assert owned is not None
        assert PushMessageRequest.model_validate(owned.content).text == 'updated'


async def test_idempotency_is_durable_and_retains_first_result(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(PushMessageRequest(text='hello'), client, None)
    edit = EditMessageRequest(text='updated')
    first = await lifecycle.mutate(receipt.anchor_id, client, 'edit', edit, 'job')
    replica = MessageLifecycle(store, setup[3], setup[0])
    second = await replica.mutate(receipt.anchor_id, client, 'edit', edit, 'job')
    assert first == second
    setup[3].edit.assert_awaited_once()
    with pytest.raises(IdempotencyMismatchError):
        await replica.mutate(
            receipt.anchor_id,
            client,
            'edit',
            EditMessageRequest(text='different'),
            'job',
        )
    deleted = await replica.mutate(receipt.anchor_id, client, 'delete', None, 'job')
    assert deleted.status == 'deleted'
    assert (
        await replica.mutate(receipt.anchor_id, client, 'delete', None, 'job')
        == deleted
    )
    setup[3].delete.assert_awaited_once()


@pytest.mark.parametrize('agent', [None, 'scout'])
async def test_cancel_http_interaction_blocks_later_answers(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
    agent: str | None,
) -> None:
    _sender, lifecycle, store, client = lifecycle_setup
    interactions, _database, account, _notifier, _clock = setup
    http = InteractionHTTP(interactions, AsyncMock(), store)
    asked, _ = await http.create(
        CreateInteraction(kind='ask_user', prompt='Continue?', agent=agent),
        client,
        None,
    )
    result = await lifecycle.mutate(
        asked.id,
        client,
        'cancel',
        CancelInteractionRequest(label='Merged'),
        'cancel',
    )
    assert result.status == 'cancelled'
    assert (await interactions.get(asked.id)).status == 'cancelled'
    with pytest.raises(InteractionRefusedError):
        await interactions.resolve(
            asked.id,
            account,
            ResponseInput(text='Yes'),
            channel=asked.channel,
            chat=asked.chat,
        )
    assert (
        await lifecycle.mutate(
            asked.id,
            client,
            'cancel',
            CancelInteractionRequest(label='Merged'),
            'cancel',
        )
        == result
    )


async def test_replacement_closes_stale_callbacks(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(
        PushMessageRequest(
            text='Choose',
            actions=(ActionButton(kind='decision', label='Old', value='old'),),
        ),
        client,
        None,
    )
    async with store.owned(client.key, receipt.anchor_id) as owned:
        assert owned is not None
        old = owned.interaction_id
    assert old is not None
    result = await lifecycle.mutate(
        receipt.anchor_id,
        client,
        'edit',
        EditMessageRequest(
            actions=(ActionButton(kind='decision', label='New', value='new'),),
        ),
        None,
    )
    assert result.interaction_id is not None
    assert result.interaction_id != old
    interactions, _database, account, notifier, _clock = setup
    assert (await interactions.get(old)).status == 'cancelled'
    assert client.messages is not None
    with pytest.raises(InteractionRefusedError):
        await interactions.resolve(
            old,
            account,
            ResponseInput(index=0),
            channel='assistant',
            chat=client.messages.chat,
        )
    current = await interactions.get(result.interaction_id)
    assert current.choices[0].value == 'new'
    assert notifier.edit.call_args.args[4].actions[0].value == f'i:{current.id.hex}:0'
    assert (
        await lifecycle.mutate(old, client, 'cancel', CancelInteractionRequest(), None)
    ).status == 'unchanged'
    assert (
        await lifecycle.mutate(
            current.id,
            client,
            'cancel',
            CancelInteractionRequest(),
            None,
        )
    ).status == 'cancelled'


async def test_refused_replacement_rolls_back_interaction_change(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(
        PushMessageRequest(
            text='Choose',
            actions=(ActionButton(kind='decision', label='Old', value='old'),),
        ),
        client,
        None,
    )
    async with store.owned(client.key, receipt.anchor_id) as owned:
        assert owned is not None
        old = owned.interaction_id
    assert old is not None
    setup[3].edit.side_effect = MessageMutationUnavailableError('too old')
    result = await lifecycle.mutate(
        receipt.anchor_id,
        client,
        'edit',
        EditMessageRequest(actions=()),
        None,
    )
    assert result.status == 'unavailable'
    assert (await setup[0].get(old)).status == 'pending'
    async with store.owned(client.key, receipt.anchor_id) as owned:
        assert owned is not None
        assert owned.interaction_id == old


async def test_concurrent_mutations_fail_without_waiting_for_pool(
    lifecycle_setup: LifecycleSetup,
) -> None:
    sender, _lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(PushMessageRequest(text='hello'), client, None)
    async with store.owned(client.key, receipt.anchor_id):
        with pytest.raises(IdempotencyInProgressError):
            async with store.owned(client.key, receipt.anchor_id):
                pytest.fail('concurrent mutation acquired the lock')


async def test_text_edit_updates_pending_prompt_and_rolls_back_on_refusal(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(
        PushMessageRequest(
            text='Old question',
            actions=(ActionButton(kind='decision', label='Yes', value='yes'),),
        ),
        client,
        None,
    )
    async with store.owned(client.key, receipt.anchor_id) as owned:
        assert owned is not None
        identifier = owned.interaction_id
    assert identifier is not None
    result = await lifecycle.mutate(
        receipt.anchor_id,
        client,
        'edit',
        EditMessageRequest(text='New question'),
        None,
    )
    assert result.interaction_id == identifier
    assert (await setup[0].get(identifier)).prompt == 'New question'
    assert setup[3].edit.call_args.args[4].actions[0].value == f'i:{identifier.hex}:0'
    setup[3].edit.side_effect = MessageMutationUnavailableError('too old')
    refused = await lifecycle.mutate(
        receipt.anchor_id,
        client,
        'edit',
        EditMessageRequest(text='Refused question'),
        None,
    )
    assert refused.status == 'unavailable'
    assert (await setup[0].get(identifier)).prompt == 'New question'
    setup[3].edit.side_effect = None
    await lifecycle.mutate(
        identifier,
        client,
        'cancel',
        CancelInteractionRequest(label='Merged'),
        None,
    )
    setup[4].advance(timedelta(hours=25))
    closed = await lifecycle.mutate(
        receipt.anchor_id,
        client,
        'edit',
        EditMessageRequest(text='Closed summary'),
        None,
    )
    assert closed.status == 'updated'
    assert setup[3].edit.call_args.args[4].actions[0].label == 'Merged'
