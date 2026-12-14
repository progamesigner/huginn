import asyncio
from collections.abc import AsyncGenerator
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.contracts.auth import ApiClient, ApiMessageTarget
from app.contracts.channels import ActionButton, MessageMutationUnavailableError
from app.features.conversations.services import ConversationAnchorService
from app.features.conversations.sources.sqlalchemy import (
    ConversationAnchorRecord,
    ConversationRecord,
)
from app.features.interactions.entities import (
    Choice,
    Interaction,
    InteractionSpec,
    ResponseInput,
)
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
        await store.dispose()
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


async def test_ownership_expires_after_thirty_days(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(PushMessageRequest(text='hello'), client, None)
    setup[4].advance(timedelta(days=30))
    await store.sweep()
    async with store.owned(client.key, receipt.anchor_id) as owned:
        assert owned is not None
    setup[4].advance(timedelta(seconds=1))
    await store.sweep()
    with pytest.raises(MessageNotFoundError):
        await lifecycle.mutate(receipt.anchor_id, client, 'delete', None, None)


async def test_replacement_preserves_expiry_and_urgency(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    _sender, lifecycle, store, client = lifecycle_setup

    http = InteractionHTTP(setup[0], AsyncMock(), store)
    asked, _ = await http.create(
        CreateInteraction(
            kind='options',
            prompt='Choose',
            expires_in_s=600,
            urgency='silent',
            choices=(Choice(label='Old', value='old'),),
        ),
        client,
        None,
    )
    assert asked.anchor_id is not None
    setup[4].advance(timedelta(seconds=60))
    result = await lifecycle.mutate(
        asked.anchor_id,
        client,
        'edit',
        EditMessageRequest(
            actions=(ActionButton(label='New', kind='decision', value='new'),),
        ),
        None,
    )
    assert result.interaction_id is not None
    replacement = await setup[0].get(result.interaction_id)
    assert replacement.expires_at == setup[4].now() + timedelta(seconds=600)
    assert setup[3].edit.call_args.args[4].urgency == 'silent'
    async with store.owned(client.key, asked.anchor_id) as owned:
        assert owned is not None
        assert isinstance(owned.content, dict)
        assert owned.content['expires_in_s'] == 600
        assert owned.content['urgency'] == 'silent'


async def test_delayed_answer_lock_cannot_overwrite_replacement(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(
        PushMessageRequest(
            text='Choose',
            actions=(ActionButton(label='Old', kind='decision', value='old'),),
        ),
        client,
        None,
    )
    async with store.owned(client.key, receipt.anchor_id) as owned:
        assert owned is not None
        old = owned.interaction_id
    assert old is not None
    service, _database, account, notifier, _clock = setup
    started, proceed = asyncio.Event(), asyncio.Event()
    original_lock = service.lock

    async def delayed(interaction: Interaction, label: str) -> None:
        started.set()
        await proceed.wait()
        await original_lock(interaction, label)

    service.lock = delayed
    answer = asyncio.create_task(
        service.resolve(
            old,
            account,
            ResponseInput(index=0),
            channel='assistant',
            chat=str(account),
        ),
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        result = await lifecycle.mutate(
            receipt.anchor_id,
            client,
            'edit',
            EditMessageRequest(
                actions=(ActionButton(label='New', kind='decision', value='new'),),
            ),
            None,
        )
        notifier.set_actions.reset_mock()
    finally:
        proceed.set()
        await answer
        service.lock = original_lock
    notifier.set_actions.assert_not_awaited()
    assert result.interaction_id is not None
    assert (await service.get(result.interaction_id)).status == 'pending'


async def test_concurrent_cards_cannot_exhaust_two_connection_pool(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
) -> None:
    _sender, lifecycle, _store, client = lifecycle_setup
    http = InteractionHTTP(setup[0], AsyncMock(), _store)
    asked = [
        await http.create(
            CreateInteraction(kind='ask_user', prompt='Continue?'),
            client,
            None,
        )
        for _ in range(8)
    ]
    database = setup[1]
    await database.dispose()
    engine = create_async_engine(
        database.urls[None],
        pool_size=2,
        max_overflow=0,
        pool_timeout=30,
    )
    database.engines[None] = engine
    database.session_makers[None] = async_sessionmaker(engine, expire_on_commit=False)

    async def slow_actions(*args: object) -> None:
        await asyncio.sleep(0.05)

    setup[3].set_actions.side_effect = slow_actions
    results = await asyncio.wait_for(
        asyncio.gather(
            *[
                lifecycle.mutate(
                    interaction.id,
                    client,
                    'cancel',
                    CancelInteractionRequest(),
                    'cancel',
                )
                for interaction, _ in asked
            ],
            return_exceptions=True,
        ),
        60,
    )
    assert all(not isinstance(result, BaseException) for result in results), results
    assert all(
        result.status == 'cancelled'
        for result in results
        if not isinstance(result, BaseException)
    )
    assert setup[3].set_actions.await_count == len(asked)


async def test_ownership_pool_timeout_is_busy_and_recovers(
    lifecycle_setup: LifecycleSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import AsyncExitStack

    from app.features.messages.exceptions import MessageMutationBusyError

    sender, lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(PushMessageRequest(text='hello'), client, None)

    def small_pool(url: str | URL, **kwargs: object) -> AsyncEngine:
        return create_async_engine(
            url,
            pool_size=4,
            max_overflow=0,
            pool_timeout=0.05,
        )

    monkeypatch.setattr(
        'app.features.messages.push_store.create_async_engine',
        small_pool,
    )
    async with AsyncExitStack() as stack:
        for _ in range(4):
            await stack.enter_async_context(store.owned(client.key, uuid4()))
        with pytest.raises(MessageMutationBusyError) as busy:
            await lifecycle.mutate(receipt.anchor_id, client, 'delete', None, None)
        assert busy.value.status == 503
        assert busy.value.headers == {'Retry-After': '1'}
    result = await lifecycle.mutate(receipt.anchor_id, client, 'delete', None, None)
    assert result.status == 'deleted'


async def test_answer_keyboard_lock_releases_row_after_timeout(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    receipt, _ = await sender.send(
        PushMessageRequest(
            text='Choose',
            actions=(ActionButton(label='Old', kind='decision', value='old'),),
        ),
        client,
        None,
    )
    async with store.owned(client.key, receipt.anchor_id) as owned:
        assert owned is not None
        identifier = owned.interaction_id
    assert identifier is not None
    interaction = await setup[0].get(identifier)
    started = asyncio.Event()

    async def blocked(*args: object) -> None:
        started.set()
        await asyncio.Event().wait()

    timeouts = list[asyncio.Timeout]()
    original_timeout = asyncio.timeout

    def capture_timeout(delay: float | None) -> asyncio.Timeout:
        timeout = original_timeout(None)
        timeouts.append(timeout)
        return timeout

    monkeypatch.setattr(
        'app.features.interactions.services._lock_deadline',
        capture_timeout,
    )
    setup[3].set_actions.side_effect = blocked
    lock = asyncio.create_task(setup[0].lock(interaction, 'Closed'))
    tasks = list[asyncio.Task[object]]([lock])
    try:
        await asyncio.wait_for(started.wait(), 60)
        replacement = asyncio.create_task(
            lifecycle.mutate(
                receipt.anchor_id,
                client,
                'edit',
                EditMessageRequest(actions=()),
                None,
            ),
        )

        tasks.append(replacement)

        async def wait_for_row_lock() -> None:
            async with setup[1].session() as session:
                while not await session.scalar(
                    text(
                        'SELECT EXISTS (SELECT 1 FROM pg_locks l '
                        'JOIN pg_locks r ON r.pid = l.pid '
                        "WHERE NOT l.granted AND r.relation = 'interaction'::regclass "
                        'AND r.database = (SELECT oid FROM pg_database '
                        'WHERE datname = current_database()))',
                    ),
                ):
                    pass

        await asyncio.wait_for(wait_for_row_lock(), 60)
        assert not replacement.done()
        assert len(timeouts) == 1
        timeouts[0].reschedule(asyncio.get_running_loop().time())
        result = await asyncio.wait_for(replacement, 60)
        await asyncio.wait_for(lock, 60)
        assert timeouts[0].expired()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert result.status == 'updated'
    current = await setup[0].get(identifier)
    assert current.external_message_id is not None
    assert current.external_message_id.startswith('interaction:')


@pytest.mark.parametrize(
    'scenario',
    [
        'decision',
        'plain',
        'refused_swap',
        'refused_remove',
        'refused_delete',
        'new_chat',
        'expire',
        'links_only',
        'http_created',
        'superseded',
    ],
)
async def test_card_anchor_invariants_across_operation_sequences(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
    scenario: str,
) -> None:
    sender, lifecycle, store, client = lifecycle_setup
    interactions, database, account, notifier, clock = setup
    anchors = ConversationAnchorService(database, GUIDManager(), clock)
    decisions = (ActionButton(kind='decision', label='Yes', value='yes'),)
    links = (ActionButton(kind='link', label='PR', value='https://example.com/42'),)
    context = {'pr': 7 if scenario in {'http_created', 'superseded'} else 42}
    if scenario in {'http_created', 'superseded'}:
        http = InteractionHTTP(interactions, AsyncMock(), store)
        interaction, _ = await http.create(
            CreateInteraction(
                kind='ask_user',
                prompt='Continue?',
                agent='scout',
                context=context,
                choices=({'label': 'Go', 'value': 'go'},)
                if scenario == 'http_created'
                else (),
            ),
            client,
            None,
        )
        assert interaction.anchor_id is not None
        anchor_id = interaction.anchor_id
    else:
        receipt, _ = await sender.send(
            PushMessageRequest(
                text='PR 42',
                agent='scout',
                context=context,
                actions=()
                if scenario == 'plain'
                else decisions + links
                if scenario == 'links_only'
                else decisions,
            ),
            client,
            None,
        )
        anchor_id = receipt.anchor_id
    retired = list[Interaction]()
    interaction_anchors = dict[UUID, UUID | None]()
    assert client.messages is not None
    channel, chat = client.messages.channel, client.messages.chat
    async with store.owned(client.key, anchor_id) as owned:
        assert owned is not None
        message = owned.external_message_id

    async def check() -> UUID | None:
        async with store.owned(client.key, anchor_id) as owned:
            assert owned is not None
            assert owned.id == anchor_id
            assert owned.external_message_id == message
            current = owned.interaction_id
            deleted = owned.deleted
            identifiers = tuple(owned.interaction_ids)
        async with database.session() as session:
            live = tuple(
                await session.scalars(
                    select(ConversationAnchorRecord)
                    .join(ConversationRecord)
                    .where(
                        ConversationRecord.channel == channel,
                        ConversationRecord.chat_id == chat,
                        ConversationAnchorRecord.external_message_id == message,
                    ),
                ),
            )
        assert len(live) == 1
        routed = await anchors.lookup(channel, chat, message)
        assert routed is not None
        assert routed.agent == 'scout'
        assert routed.context == context
        assert live[0].interaction_id == current
        for identifier in identifiers:
            item = await interactions.get(identifier)
            if identifier in interaction_anchors:
                assert item.anchor_id == interaction_anchors[identifier]
            else:
                assert item.anchor_id is not None
                interaction_anchors[identifier] = item.anchor_id
            if identifier == current:
                assert item.external_message_id == message
                if deleted:
                    assert item.status != 'pending'
        for stale in retired:
            item = await interactions.get(stale.id)
            assert item.status in {'cancelled', 'resolved', 'consumed', 'expired'}
            assert item.external_message_id == f'interaction:{item.id}'
            with pytest.raises(InteractionRefusedError):
                await interactions.resolve(
                    item.id,
                    account,
                    ResponseInput(index=0)
                    if item.choices
                    else ResponseInput(text='Yes'),
                    channel=channel,
                    chat=chat,
                    via='button' if item.choices else 'text',
                )
            calls = notifier.set_actions.call_count
            await interactions.lock(stale, 'Stale answer')
            assert notifier.set_actions.call_count == calls
        return current

    current = await check()
    operations = (
        *(('add',) if scenario == 'plain' else ()),
        'remove',
        'text',
        'add',
        'cancel',
        'text',
        'swap',
        'answer',
        'lock',
        'remove',
        'add',
        'swap',
        'delete',
        'delete',
    )
    operations = {
        'refused_swap': ('refused_swap',),
        'refused_remove': ('refused_remove',),
        'refused_delete': ('refused_delete',),
        'new_chat': ('new_chat', 'remove', 'add'),
        'expire': ('expire', 'remove', 'add'),
        'links_only': ('links', 'remove', 'add_links'),
        'http_created': ('remove', 'add'),
        'superseded': ('supersede', 'add'),
    }.get(scenario, operations)
    for step, operation in enumerate(operations):
        previous = await interactions.get(current) if current is not None else None
        if operation.startswith('refused_'):
            assert previous is not None
            rejected_delete = operation == 'refused_delete'
            mutation = notifier.delete if rejected_delete else notifier.edit
            mutation.side_effect = MessageMutationUnavailableError('refused')
            try:
                result = await lifecycle.mutate(
                    anchor_id,
                    client,
                    'delete' if rejected_delete else 'edit',
                    None
                    if rejected_delete
                    else EditMessageRequest(
                        actions=()
                        if operation == 'refused_remove'
                        else (ActionButton(kind='decision', label='No', value='no'),),
                    ),
                    None,
                )
            finally:
                mutation.side_effect = None
            assert result.anchor_id == anchor_id
            assert result.status == 'unavailable'
            assert await check() == current
            assert (await interactions.get(previous.id)).status == (
                'cancelled' if rejected_delete else 'pending'
            )
        elif operation in {'new_chat', 'expire', 'supersede'}:
            assert previous is not None
            if operation == 'new_chat':
                await interactions.cancel(channel, chat)
            elif operation == 'expire':
                clock.advance(timedelta(days=2))
                await interactions.sweep()
            else:
                await interactions.create(
                    channel,
                    chat,
                    InteractionSpec(kind='ask_user', prompt='Other?', agent='scout'),
                )
            assert (await interactions.get(previous.id)).status == (
                'expired' if operation == 'expire' else 'cancelled'
            )
        elif operation in {'answer', 'lock', 'cancel'}:
            assert previous is not None
            if operation == 'answer':
                answered = await interactions.resolve(
                    previous.id,
                    account,
                    ResponseInput(index=0),
                    channel=channel,
                    chat=chat,
                    via='button',
                )
                assert answered.status == 'resolved'
            elif operation == 'lock':
                await interactions.lock(previous, 'Closed')
            else:
                result = await lifecycle.mutate(
                    previous.id,
                    client,
                    'cancel',
                    CancelInteractionRequest(),
                    None,
                )
                assert result.anchor_id == anchor_id
                assert result.status == 'cancelled'
        else:
            body = (
                EditMessageRequest(actions=())
                if operation == 'remove'
                else EditMessageRequest(actions=links)
                if operation == 'links'
                else EditMessageRequest(actions=decisions + links)
                if operation == 'add_links'
                else EditMessageRequest(actions=decisions)
                if operation == 'add'
                else EditMessageRequest(
                    actions=(
                        ActionButton(kind='decision', label=f'No {step}', value='no'),
                    ),
                )
                if operation == 'swap'
                else EditMessageRequest(text=f'PR 42 step {step}')
            )
            result = await lifecycle.mutate(
                anchor_id,
                client,
                'delete' if operation == 'delete' else 'edit',
                None if operation == 'delete' else body,
                None,
            )
            assert result.anchor_id == anchor_id
            assert result.status == ('deleted' if operation == 'delete' else 'updated')
            if previous is not None and operation in {
                'remove',
                'swap',
                'links',
                'add',
                'add_links',
            }:
                retired.append(previous)
        current = await check()
        if operation in {'remove', 'links'}:
            assert current is None
        elif operation in {'add', 'add_links', 'swap'}:
            assert current is not None
            assert (await interactions.get(current)).status == 'pending'
