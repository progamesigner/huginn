import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import JsonValue, SecretStr
from sqlalchemy import String, delete, func, select, update

from app.contracts.auth import ApiClient, ApiMessageTarget
from app.contracts.channels import (
    ActionButton,
    ChannelNotifierContract,
    MessageMutationUnavailableError,
)
from app.core.config.registry import HuginnConfig
from app.features.auth.config import API_KEYS, ApiKeyMessagesConfig
from app.features.channels.registry import CommandRegistry
from app.features.channels.telegram.notifier import OutboxNotifier
from app.features.channels.telegram.outbox import TelegramOutbox
from app.features.channels.telegram.repositories import TelegramDeliveryRepository
from app.features.conversations.delivery import MAX_ATTEMPTS, Delivery
from app.features.conversations.delivery_worker import DeliveryWorker
from app.features.conversations.outbox import OutboxService
from app.features.conversations.repositories.delivery import DeliveryRepository
from app.features.conversations.repositories.ownership import (
    EventOwnershipRepository,
    OwnedMessage,
)
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventMessageRecord,
)
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.services import InteractionService
from app.features.messages.event_auth import EventPrincipal
from app.features.messages.event_schemas import CreateEvent, EventReceipt
from app.features.messages.events import EventHTTP
from app.features.messages.push_store import PushStore
from app.features.messages.receipts import MessageReceipts
from app.features.messages.sources.sqlalchemy import PushRecord
from bin.server import build
from lib.container import ContainerContract
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from lib.router import RouterContract
from lib.temporal import ClockManager
from tests.helpers.clock import FakeClock
from tests.helpers.http import MockHTTP, Route
from tests.helpers.http_api import api_key, make_config
from tests.helpers.logging import make_logger
from tests.integration.app.features.interactions import test_interactions_pg

setup = test_interactions_pg.setup
type Setup = tuple[InteractionService, DatabaseManager, UUID, AsyncMock, FakeClock]
type FailureSetup = tuple[PushStore, ApiClient]

# Only a hang may reach this limit: a busy host needs seconds for what takes milliseconds.
_HANG_S = 30


@pytest.fixture
async def failure_setup(setup: Setup) -> FailureSetup:
    _, database, account, _, clock = setup
    store = PushStore(lambda: database, GUIDManager(), clock)
    principal = ApiClient(
        key=uuid4().hex,
        agents=frozenset({'scout'}),
        messages=ApiMessageTarget(channel='assistant', chat=str(account)),
    )
    return store, principal


@asynccontextmanager
async def ownership(
    store: PushStore,
    client: str,
    identifier: UUID,
) -> AsyncGenerator[OwnedMessage | None]:
    async with store.database().transaction() as session:
        yield await EventOwnershipRepository(
            session,
            store.guid,
            store.clock.now(),
        ).find(client, identifier)


pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]

BASE = 'https://api.telegram.org/bottoken'
FAILURES = [
    '400',
    '403',
    '48h',
    'too_long',
    '429_long',
    '429_exhausted',
    '429_html',
    '429_non_numeric',
    '502_html',
    '429_then_success',
    '500_then_success',
    '500',
    'network',
    'timeout',
]


async def _case(
    failure_setup: FailureSetup,
    setup: Setup,
    http: MockHTTP,
    operation: str,
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
    application: ContainerContract,
    channel: str,
) -> None:
    store, principal = failure_setup
    interactions, database, _account, notifier, _clock = setup
    assert principal.messages is not None
    principal = replace(
        principal,
        messages=replace(principal.messages, channel=channel),
    )
    _clock.advance(ClockManager().now() - _clock.now())

    # Expire receipts from delivery state so PG latency cannot consume their API budget.
    @asynccontextmanager
    async def deadline(seconds: float) -> AsyncGenerator[None]:
        assert seconds == 5
        yield

    monkeypatch.setattr(
        'app.features.channels.telegram.notifier._mutation_deadline',
        deadline,
    )
    monkeypatch.setattr('app.features.interactions.services._lock_deadline', deadline)
    assert principal.messages is not None
    target_chat = principal.messages.chat
    guid = GUIDManager()
    database.session_info['outbox_delivery'] = lambda name: name == channel
    database.session_info['delivery_receipts'] = MessageReceipts(guid).settled
    for factory in database.session_makers.values():
        factory.configure(info=database.session_info)
    token = SecretStr('token')
    transport = TelegramDeliveryRepository(http.manager())
    outbox = TelegramOutbox(
        MagicMock(),
        lambda: database,
        guid,
        MagicMock(),
        lambda: OutboxService(database, guid, _clock),
        transport,
        clock=_clock,
    )

    async def send(delivery: Delivery) -> str | None:
        if delivery.plan.operation == 'message':
            return '1'
        async with database.session() as session:
            payload = await DeliveryRepository(session, guid).prepare(delivery)
        return await transport.send(
            token,
            delivery.plan.operation,
            payload,
            delivery.plan.timeout_s,
        )

    worker = DeliveryWorker(database, guid, channel, send)
    receipt_wait = outbox.receipt

    async def due(row: Delivery) -> None:
        assert row.status == 'pending'
        assert row.next_attempt_at is not None
        if row.next_attempt_at > _clock.now():
            _clock.advance(row.next_attempt_at - _clock.now())
        # Exercise the retry boundary without six identical intermediate attempts.
        if failure == '429_exhausted':
            assert row.attempts == 1
        async with database.transaction() as session:
            await session.execute(
                update(EventMessageRecord)
                .where(EventMessageRecord.id == row.id)
                .values(
                    next_attempt_at=None,
                    attempts=MAX_ATTEMPTS - 1
                    if failure == '429_exhausted'
                    else row.attempts,
                ),
            )

    async def deliver_receipt(channel: str, event: UUID) -> None:
        for _ in range(32):
            async with database.session() as session:
                repository = DeliveryRepository(session, guid)
                rows = await repository.for_event(event)
                assert rows
                if all(row.status in ('sent', 'failed') for row in rows):
                    queue = ()
                else:
                    queue = await repository.receipt_queue(event)
            if not queue:
                await receipt_wait(channel, event)
                return
            head = queue[0]
            if head.next_attempt_at is not None:
                if failure.endswith('_then_success') or failure == '429_exhausted':
                    await due(head)
                else:
                    raise TimeoutError('Injected receipt deadline at backoff')
            assert await worker.deliver_once()
        pytest.fail('mutation did not reach a terminal state or backoff')

    outbox.receipt = deliver_receipt
    assert principal.messages is not None
    key = api_key().model_copy(
        update={
            'messages': ApiKeyMessagesConfig(
                channel=principal.messages.channel,
                chat=principal.messages.chat,
            ),
        },
    )
    config = make_config(key)
    keys = config.section(API_KEYS).root
    keys[principal.key] = keys.pop('web')
    events = EventHTTP(
        database,
        guid,
        _clock,
        config,
        MagicMock(),
        interactions.anchors,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        CommandRegistry(),
        logger=make_logger(),
    )
    events.intake.take = AsyncMock(return_value=())
    decisions = (ActionButton(label='Yes', kind='decision', value='yes'),)
    actions = decisions if operation not in {'edit', 'replace_add'} else ()
    seeded, _ = await events.create(
        CreateEvent(
            text='hello',
            kind='card' if actions else 'message',
            actions=actions,
        ),
        EventPrincipal(principal),
        None,
    )
    assert await worker.deliver_once()
    seeded = await events.get(seeded.event.id, EventPrincipal(principal))
    assert seeded.receipt is not None
    assert seeded.receipt.delivery_status == 'sent'
    root_id, root_external = seeded.event.id, seeded.receipt.external_message_id
    production = OutboxNotifier(MagicMock(), outbox)
    notifier.edit.side_effect = production.edit
    notifier.delete.side_effect = production.delete
    notifier.set_actions.side_effect = production.set_actions
    for method in ('editMessageText', 'editMessageReplyMarkup', 'deleteMessage'):
        http.post(f'{BASE}/{method}').mock(
            return_value=httpx2.Response(200, json={'ok': True, 'result': True}),
        )
    endpoint = (
        'editMessageReplyMarkup'
        if operation in {'cancel', 'fallback', 'lock'}
        else 'deleteMessage'
        if operation == 'delete'
        else 'editMessageText'
    )
    route = http.post(f'{BASE}/{endpoint}')
    fault = Route('POST', f'{BASE}/{endpoint}', False)
    if failure in {'network', 'timeout'}:
        fault.mock(
            error=httpx2.ConnectError('offline')
            if failure == 'network'
            else httpx2.ReadTimeout('timeout'),
        )
    elif failure.endswith('_html'):
        fault.mock(
            return_value=httpx2.Response(
                429 if failure == '429_html' else 502,
                text='<html>Try later</html>',
            ),
        )
    elif failure.endswith('_then_success'):
        fault.mock(
            side_effect=lambda request: (
                httpx2.Response(
                    429 if failure == '429_then_success' else 500,
                    json={'ok': False, 'parameters': {'retry_after': 0}},
                )
                if fault.call_count == 0
                else httpx2.Response(
                    200,
                    json={'ok': True, 'result': True},
                )
            ),
        )
    else:
        status = (
            429
            if failure.startswith('429')
            else 500
            if failure == '500'
            else 403
            if failure == '403'
            else 400
        )
        fault.mock(
            return_value=httpx2.Response(
                status,
                json={
                    'ok': False,
                    'description': {
                        '48h': "message can't be deleted after 48 hours",
                        'too_long': 'message is too long',
                    }.get(failure, 'refused'),
                    'parameters': {
                        'retry_after': 'abc'
                        if failure == '429_non_numeric'
                        else 30
                        if failure == '429_long'
                        else 0,
                    },
                },
            ),
        )
    delete_route = http.post(f'{BASE}/deleteMessage')
    if operation == 'fallback':
        delete_route.mock(
            return_value=httpx2.Response(
                400,
                json={'ok': False, 'description': "message can't be deleted"},
            ),
        )

    async def respond(request: httpx2.Request) -> httpx2.Response:
        if operation == 'fallback' and not delete_route.called:
            return httpx2.Response(200, json={'ok': True, 'result': True})
        return await fault.answer(request)

    route.mock(side_effect=respond)
    async with ownership(store, principal.key, root_id) as owned:
        assert owned is not None
        interaction_id = owned.interaction_id
    pending = failure in {
        '429_long',
        '429_html',
        '429_non_numeric',
        '502_html',
        '500',
        'network',
        'timeout',
    }
    recovered = failure.endswith('_then_success')
    if operation == 'lock':
        assert interaction_id is not None
        current = await interactions.get(interaction_id)
        await interactions.lock(current, 'Closed')
        async with database.session() as session:
            rows = list(
                await session.scalars(
                    select(EventMessageRecord).where(
                        EventMessageRecord.channel == channel,
                        EventMessageRecord.event_id != root_id,
                    ),
                ),
            )
            assert len(rows) == 1
            initial = Delivery.model_validate(rows[0])
            assert initial.status == (
                'pending' if pending else 'sent' if recovered else 'failed'
            )
            assert initial.attempts == (
                MAX_ATTEMPTS if failure == '429_exhausted' else 2 if recovered else 1
            )
            assert (
                await session.scalar(
                    select(PushRecord).where(
                        PushRecord.api_key.endswith(f':{principal.key}'),
                    ),
                )
                is None
            )
        assert fault.call_count == (
            2 if failure == '429_exhausted' else initial.attempts
        )
        assert (await interactions.get(interaction_id)).status == current.status
        calls = route.call_count
        route.mock(return_value=httpx2.Response(200, json={'ok': True, 'result': True}))
        if pending:
            await due(initial)
            assert await worker.deliver_once()
            async with database.session() as session:
                repaired = (
                    await DeliveryRepository(session, guid).for_event(initial.event_id)
                )[0]
                assert repaired.status == 'sent'
                assert repaired.attempts == 2
            assert route.call_count == calls + 1
        calls = route.call_count
        await interactions.lock(current, 'Closed')
        assert route.call_count == calls + 1
        async with database.session() as session:
            after = tuple(
                await session.scalars(
                    select(EventMessageRecord).where(
                        EventMessageRecord.channel == channel,
                        EventMessageRecord.event_id != root_id,
                    ),
                ),
            )
            assert len(after) == 2
            newest = next(row for row in after if row.id != initial.id)
            assert newest.status == 'sent'
            assert newest.attempts == 1
        return
    identifier = interaction_id if operation == 'cancel' else root_id
    assert identifier is not None
    method = 'put' if operation in {'cancel', 'delete', 'fallback'} else 'post'
    operation_name = (
        'cancellation'
        if operation == 'cancel'
        else 'retraction'
        if operation in {'delete', 'fallback'}
        else 'revision'
    )
    path = (
        f'/v1/interactions/{identifier}/cancellation'
        if operation == 'cancel'
        else f'/v1/events/{identifier}/retraction'
        if operation in {'delete', 'fallback'}
        else f'/v1/events/{identifier}/revisions'
    )
    body = dict[str, JsonValue]({'text': 'updated'} if method == 'post' else {})
    if operation in {'replace', 'replace_add'}:
        body['actions'] = [{'label': 'No', 'kind': 'decision', 'value': 'no'}]
    elif operation == 'replace_remove':
        body['actions'] = []
    with (
        application.use(PushStore, store),
        application.use(EventHTTP, events),
        application.use(ChannelNotifierContract, notifier),
        application.use(InteractionServiceContract, interactions),
        application.use(HuginnConfig, config),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app, raise_app_exceptions=False),
            base_url='http://huginn',
        ) as client:

            async def invoke() -> httpx2.Response:
                return await client.request(
                    method,
                    path,
                    json=body,
                    headers={
                        'Authorization': 'Bearer web-key',
                        'Idempotency-Key': 'retry',
                    },
                )

            response = await invoke()
            assert response.status_code == (201 if method == 'post' else 200), (
                response.text
            )
            accepted = EventReceipt.model_validate(response.json())
            assert accepted.receipt is not None
            assert accepted.receipt.anchor_id == root_id
            assert accepted.receipt.delivery_event_id == accepted.event.id
            assert accepted.receipt.delivery_status == 'pending'
            assert accepted.receipt.status == 'committed_delivery_pending'
            assert fault.call_count == 0
            if operation == 'fallback':
                assert interaction_id is not None
                with pytest.raises(MessageMutationUnavailableError):
                    await deliver_receipt(channel, accepted.event.id)
                assert delete_route.call_count == 1
                assert delete_route.calls[0].response is not None
                assert delete_route.calls[0].response.status_code == 400
                async with ownership(store, principal.key, root_id) as owned:
                    assert owned is not None
                    assert not owned.deleted
                method, operation_name = 'put', 'cancellation'
                identifier = interaction_id
                path = f'/v1/interactions/{identifier}/cancellation'
                response = await invoke()
                assert response.status_code == 200, response.text
                accepted = EventReceipt.model_validate(response.json())
                assert accepted.receipt is not None
                assert accepted.receipt.delivery_status == 'pending'
            if operation in {'cancel', 'delete', 'fallback'}:
                assert interaction_id is not None
                assert (await interactions.get(interaction_id)).status == 'cancelled'
            if pending:
                with pytest.raises(
                    TimeoutError,
                    match='Injected receipt deadline at backoff',
                ):
                    await deliver_receipt(channel, accepted.event.id)
            elif recovered:
                await deliver_receipt(channel, accepted.event.id)
            else:
                with pytest.raises(MessageMutationUnavailableError):
                    await deliver_receipt(channel, accepted.event.id)
            async with database.session() as session:
                rows = tuple(
                    await session.scalars(
                        select(EventMessageRecord).where(
                            EventMessageRecord.event_id == accepted.event.id,
                        ),
                    ),
                )
            assert len(rows) == 1
            initial = Delivery.model_validate(rows[0])
            assert initial.plan.operation == (
                'actions'
                if operation in {'cancel', 'fallback'}
                else 'delete'
                if operation == 'delete'
                else 'edit'
            )
            assert initial.status == (
                'pending' if pending else 'sent' if recovered else 'failed'
            )
            assert initial.attempts == (
                MAX_ATTEMPTS if failure == '429_exhausted' else 2 if recovered else 1
            )
            assert fault.call_count == (
                2 if failure == '429_exhausted' else initial.attempts
            )
            if recovered:
                assert fault.calls[0].response is not None
                assert fault.calls[0].response.status_code in (429, 500)
                assert all(
                    call.response is not None and call.response.status_code == 200
                    for call in fault.calls[1:]
                )
            calls = route.call_count
            replayed_response = await invoke()
            assert replayed_response.status_code == 200, replayed_response.text
            replayed = EventReceipt.model_validate(replayed_response.json())
            assert replayed.receipt is not None
            assert replayed.event.id == accepted.event.id
            assert replayed.receipt.delivery_status == initial.status
            success = {
                'revision': 'updated',
                'retraction': 'deleted',
                'cancellation': 'cancelled',
            }[operation_name]
            assert replayed.receipt.status == (
                'committed_delivery_pending'
                if pending
                else success
                if recovered
                else 'committed_delivery_failed'
            )
            assert route.call_count == calls
            namespace = events.namespace(
                EventPrincipal(principal),
                operation_name,
                str(identifier),
            )
            async with database.session() as session:
                stored = await session.scalar(
                    select(PushRecord).where(
                        PushRecord.api_key == namespace,
                        PushRecord.idempotency_key == 'retry',
                    ),
                )
                assert stored is not None
                assert stored.receipt == replayed_response.json()
                rows_before = await session.scalar(
                    select(func.count())
                    .select_from(EventMessageRecord)
                    .where(EventMessageRecord.external_chat_id == target_chat),
                )
            route.mock(
                return_value=httpx2.Response(200, json={'ok': True, 'result': True}),
            )
            if pending:
                await due(initial)
                assert await worker.deliver_once()
                assert route.call_count == calls + 1
            calls = route.call_count
            final_response = await invoke()
            assert final_response.status_code == 200, final_response.text
            final = EventReceipt.model_validate(final_response.json())
            assert final.event.id == accepted.event.id
            assert final.receipt is not None
            assert final.receipt.delivery_status == (
                'sent' if pending or recovered else 'failed'
            )
            assert final.receipt.status == (
                success if pending or recovered else 'committed_delivery_failed'
            )
            assert route.call_count == calls
            async with database.session() as session:
                final_rows = tuple(
                    await session.scalars(
                        select(EventMessageRecord).where(
                            EventMessageRecord.event_id == accepted.event.id,
                        ),
                    ),
                )
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(EventMessageRecord)
                        .where(EventMessageRecord.external_chat_id == target_chat),
                    )
                    == rows_before
                )
            assert [row.id for row in final_rows] == [initial.id]
            assert final_rows[0].attempts == (2 if pending else initial.attempts)
            if operation_name == 'revision':
                async with ownership(store, principal.key, root_id) as owned:
                    assert owned is not None
                    assert isinstance(owned.content, dict)
                    assert owned.content['text'] == 'updated'
            if operation in {'replace_remove', 'replace_add', 'replace'}:
                async with ownership(store, principal.key, root_id) as owned:
                    assert owned is not None
                    if operation == 'replace_remove':
                        assert owned.interaction_id is None
                    else:
                        if operation == 'replace_add':
                            assert interaction_id is None
                        assert owned.interaction_id is not None
                        assert owned.interaction_id != interaction_id
                        assert final.receipt.interaction_id == owned.interaction_id
                        current = await interactions.get(owned.interaction_id)
                        assert current.status == 'pending'
                        assert current.external_message_id == root_external
                if operation == 'replace_add':
                    async with database.session() as session:
                        root = await DeliveryRepository(session, guid).root(
                            root_id,
                        )
                        assert root.api_key == principal.key
                if operation == 'replace_remove':
                    assert interaction_id is not None
                    previous = await interactions.get(interaction_id)
                    assert previous.status == 'cancelled'
                    assert (
                        previous.external_message_id == f'interaction:{interaction_id}'
                    )


@pytest.mark.parametrize(
    'operation',
    [
        'cancel',
        'edit',
        'edit_interaction',
        'delete',
        'replace',
        'replace_remove',
        'replace_add',
        'fallback',
        'lock',
    ],
)
async def test_mutation_failure_receipts_and_same_key_retry(
    failure_setup: FailureSetup,
    setup: Setup,
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    subtests: pytest.Subtests,
) -> None:
    async with asyncio.timeout(4 * _HANG_S):
        application = build()
        channel = f'failure-{uuid4().hex}'
        database = setup[1]
        principal = failure_setup[1]
        for failure in FAILURES:
            with subtests.test(operation=operation, failure=failure):
                try:
                    with monkeypatch.context() as patch:
                        async with asyncio.timeout(_HANG_S):
                            await _case(
                                failure_setup,
                                setup,
                                MockHTTP(),
                                operation,
                                failure,
                                patch,
                                application,
                                channel,
                            )
                finally:
                    async with (
                        asyncio.timeout(_HANG_S),
                        database.transaction() as session,
                    ):
                        await session.execute(
                            delete(PushRecord).where(
                                PushRecord.api_key.endswith(f':{principal.key}')
                                | PushRecord.receipt['event']['conversation_id']
                                .as_string()
                                .in_(
                                    select(EventConversationRecord.id.cast(String))
                                    .join(
                                        ConversationRecord,
                                        EventConversationRecord.chat_id
                                        == ConversationRecord.id,
                                    )
                                    .where(ConversationRecord.channel == channel),
                                ),
                            ),
                        )
                        await session.execute(
                            delete(ConversationRecord).where(
                                ConversationRecord.channel == channel,
                            ),
                        )
