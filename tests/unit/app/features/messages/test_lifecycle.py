import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.contracts.channels import (
    DECISION_DONE,
    ActionButton,
    ChannelNotifierContract,
    MessageMutationUnavailableError,
)
from app.core.config.registry import HuginnConfig
from app.features.interactions.contracts import InteractionServiceContract
from app.features.messages.push_store import PushStore
from app.features.messages.schemas import (
    CancelInteractionRequest,
    EditMessageRequest,
    MutationResult,
    PushMessageRequest,
)
from app.features.messages.sources.sqlalchemy import OwnedMessageRecord
from bin.server import build
from lib.router import RouterContract
from tests.helpers.clock import FakeClock
from tests.unit.app.features.interactions.test_tools import interaction

from .test_native_chat import make_config
from .test_push_messages import bound_key

ANCHOR = UUID(int=1)
INTERACTION = UUID(int=2)


def record() -> OwnedMessageRecord:
    return OwnedMessageRecord(
        id=ANCHOR,
        api_key='web',
        channel='assistant',
        chat='123',
        external_message_id='42',
        interaction_id=None,
        interaction_ids=[],
        content=PushMessageRequest(text='hello').model_dump(mode='json'),
        deleted=False,
        closed_label=None,
    )


@asynccontextmanager
async def lifecycle_client(
    owned: OwnedMessageRecord | None,
) -> AsyncGenerator[tuple[httpx2.AsyncClient, AsyncMock, AsyncMock, AsyncMock]]:
    application = build()
    store = AsyncMock(spec=PushStore)
    store.clock = FakeClock()
    store.reserve_mutation.return_value = None

    @asynccontextmanager
    async def ownership(
        client: str,
        identifier: UUID,
        *,
        interaction: bool = False,
    ) -> AsyncGenerator[OwnedMessageRecord | None]:
        yield owned

    store.owned.side_effect = ownership
    notifier = AsyncMock(spec=ChannelNotifierContract)
    service = AsyncMock(spec=InteractionServiceContract)
    asked = interaction().model_copy(
        update={
            'id': INTERACTION,
            'anchor_id': ANCHOR,
            'agent': None,
            'channel': 'assistant',
            'chat': '123',
            'expires_at': store.clock.now() + timedelta(hours=1),
        },
    )
    service.get.return_value = asked

    async def cancel(identifier: UUID) -> None:
        service.get.return_value = asked.model_copy(update={'status': 'cancelled'})

    service.cancel_one.side_effect = cancel
    with (
        application.use(PushStore, store),
        application.use(HuginnConfig, make_config(bound_key())),
        application.use(ChannelNotifierContract, notifier),
        application.use(InteractionServiceContract, service),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url='http://huginn',
            headers={'Authorization': 'Bearer web-key'},
        ) as client:
            yield client, notifier, service, store


def test_edit_requires_a_non_null_change() -> None:
    for body in ({}, {'text': None}, {'actions': None}, {'text': ''}):
        with pytest.raises(ValidationError):
            EditMessageRequest.model_validate(body)
    assert EditMessageRequest.model_validate({'actions': []}).actions == ()


@pytest.mark.parametrize('operation', ['edit', 'delete', 'cancel'])
@pytest.mark.parametrize('foreign', ['missing', 'key', 'chat', 'channel', 'agent'])
async def test_mutations_hide_foreign_resources(operation: str, foreign: str) -> None:
    owned = record()
    if foreign == 'key':
        owned.api_key = 'other'
    elif foreign in {'chat', 'channel'}:
        setattr(owned, foreign, 'other')
    elif foreign == 'agent':
        owned.content = PushMessageRequest(text='hello', agent='other').model_dump(
            mode='json',
        )
    async with lifecycle_client(None if foreign == 'missing' else owned) as (
        client,
        notifier,
        service,
        store,
    ):
        response = await request(client, operation)
    assert response.status_code == 404
    notifier.edit.assert_not_awaited()
    notifier.delete.assert_not_awaited()
    notifier.set_actions.assert_not_awaited()
    service.cancel_one.assert_not_awaited()
    store.reserve_mutation.assert_not_awaited()


async def request(
    client: httpx2.AsyncClient,
    operation: str,
    *,
    key: str | None = None,
) -> httpx2.Response:
    headers = {'Idempotency-Key': key} if key is not None else {}
    if operation == 'cancel':
        return await client.post(
            f'/v1/interactions/{INTERACTION}/cancel',
            headers=headers,
        )
    if operation == 'edit':
        return await client.patch(
            f'/v1/messages/{ANCHOR}',
            json={'text': 'updated'},
            headers=headers,
        )
    return await client.delete(f'/v1/messages/{ANCHOR}', headers=headers)


async def test_edit_and_delete_are_noop_on_repeat() -> None:
    owned = record()
    async with lifecycle_client(owned) as (client, notifier, service, store):
        first = await request(client, 'edit')
        repeated = await request(client, 'edit')
        deleted = await request(client, 'delete')
        again = await request(client, 'delete')
        edit_deleted = await request(client, 'edit')
    assert first.json()['status'] == 'updated'
    assert repeated.json()['status'] == 'unchanged'
    assert deleted.json() == again.json()
    assert edit_deleted.status_code == 400
    notifier.edit.assert_awaited_once()
    notifier.delete.assert_awaited_once()
    service.cancel_one.assert_not_awaited()
    store.reserve_mutation.assert_not_awaited()


async def test_cancel_locks_buttons_and_repeats_without_delivery() -> None:
    owned = record()
    owned.interaction_id = INTERACTION
    owned.interaction_ids = [INTERACTION]
    async with lifecycle_client(owned) as (client, notifier, service, _store):
        first = await client.post(
            f'/v1/interactions/{INTERACTION}/cancel',
            json={'label': 'Merged'},
        )
        again = await request(client, 'cancel')
    assert first.status_code == 200
    assert first.json() == again.json()
    assert first.json()['status'] == 'cancelled'
    notifier.set_actions.assert_awaited_once_with(
        'assistant',
        '123',
        '42',
        (ActionButton(label='Merged', kind='decision', value=DECISION_DONE),),
    )
    service.cancel_one.assert_awaited_once_with(INTERACTION)
    service.continue_turn.assert_not_awaited()


@pytest.mark.parametrize('status', ['resolved', 'consumed', 'expired', 'past_deadline'])
async def test_cancel_refuses_terminal_interactions(status: str) -> None:
    async with lifecycle_client(record()) as (client, notifier, service, store):
        update = (
            {'status': status}
            if status != 'past_deadline'
            else {'expires_at': store.clock.now()}
        )
        service.get.return_value = service.get.return_value.model_copy(update=update)
        response = await request(client, 'cancel', key='once')
    assert response.status_code == 409
    service.cancel_one.assert_not_awaited()
    notifier.set_actions.assert_not_awaited()
    store.forget.assert_awaited_once()


async def test_answer_winning_cancel_race_is_refused() -> None:
    async with lifecycle_client(record()) as (client, notifier, service, _store):
        service.cancel_one.side_effect = None
        service.get.return_value = service.get.return_value.model_copy(
            update={'status': 'resolved'},
        )
        # The preflight sees pending, but the database resolves before cancellation.
        service.get.side_effect = [
            service.get.return_value.model_copy(update={'status': 'pending'}),
            service.get.return_value,
        ]
        response = await request(client, 'cancel')
    assert response.status_code == 409
    notifier.set_actions.assert_not_awaited()


@pytest.mark.parametrize('operation', ['edit', 'delete', 'cancel'])
async def test_idempotency_replays_without_channel_calls(operation: str) -> None:
    async with lifecycle_client(record()) as (client, notifier, service, store):
        receipt = MutationResult(anchor_id=ANCHOR, status='updated')
        store.reserve_mutation.return_value = receipt
        response = await request(client, operation, key='once')
    assert response.json() == receipt.model_dump(mode='json')
    notifier.edit.assert_not_awaited()
    notifier.delete.assert_not_awaited()
    notifier.set_actions.assert_not_awaited()
    service.get.assert_not_awaited()


@pytest.mark.parametrize('operation', ['edit', 'delete', 'cancel'])
@pytest.mark.parametrize('key', ['', 'with space', 'a' * 129])
async def test_invalid_idempotency_header_is_rejected(operation: str, key: str) -> None:
    async with lifecycle_client(record()) as (client, _notifier, _service, store):
        response = await request(client, operation, key=key)
    assert response.status_code == 422
    store.reserve_mutation.assert_not_awaited()


@pytest.mark.parametrize('operation', ['edit', 'delete', 'cancel'])
async def test_known_channel_refusal_is_a_clear_result(operation: str) -> None:
    owned = record()
    owned.interaction_id = INTERACTION
    async with lifecycle_client(owned) as (client, notifier, service, _store):
        method = {
            'edit': service.edit_message,
            'delete': notifier.delete,
            'cancel': notifier.set_actions,
        }[operation]
        method.side_effect = MessageMutationUnavailableError(
            'Telegram message is too old',
        )
        response = await request(client, operation)
    assert response.status_code == 200
    assert response.json()['status'] == 'unavailable'
    assert response.json()['detail'] == 'Telegram message is too old'
    assert not owned.deleted


@pytest.mark.parametrize('chat_turn', [True, False])
async def test_replace_actions_closes_old_interaction_and_records_new_id(
    chat_turn: bool,
) -> None:
    owned = record()
    owned.interaction_id = INTERACTION
    owned.interaction_ids = [INTERACTION]
    async with lifecycle_client(owned) as (client, _notifier, service, _store):
        service.get.return_value = service.get.return_value.model_copy(
            update={'chat_turn': chat_turn},
        )
        replacement = service.get.return_value.model_copy(update={'id': UUID(int=3)})
        service.replace_message.return_value = replacement
        payload = {
            'actions': [{'label': 'Review', 'kind': 'decision', 'value': 'review'}],
        }
        response = await client.patch(f'/v1/messages/{ANCHOR}', json=payload)
        again = await client.patch(f'/v1/messages/{ANCHOR}', json=payload)
    assert response.json()['interaction_id'] == str(replacement.id)
    assert again.json()['status'] == 'unchanged'
    assert owned.interaction_ids == [INTERACTION, replacement.id]
    spec = service.replace_message.call_args.args[4]
    assert spec.choices[0].value == 'review'
    assert spec.chat_turn is chat_turn
    service.replace_message.assert_awaited_once()


async def test_text_only_edit_updates_interaction_with_same_id() -> None:
    owned = record()
    owned.interaction_id = INTERACTION
    async with lifecycle_client(owned) as (client, notifier, service, _store):
        response = await request(client, 'edit')
    assert response.json()['status'] == 'updated'
    assert service.edit_message.call_args.args[:2] == (INTERACTION, 'updated')
    service.replace_message.assert_not_awaited()
    notifier.edit.assert_not_awaited()


async def test_remove_actions_cancels_pending_interaction() -> None:
    owned = record()
    owned.interaction_id = INTERACTION
    owned.content = PushMessageRequest(
        text='hello',
        actions=(ActionButton(label='Yes', kind='decision', value='yes'),),
    ).model_dump(mode='json')
    async with lifecycle_client(owned) as (client, _notifier, service, _store):
        service.replace_message.return_value = None
        response = await client.patch(f'/v1/messages/{ANCHOR}', json={'actions': []})
    assert response.json()['status'] == 'updated'
    assert owned.interaction_id is None
    service.replace_message.assert_awaited_once()
    assert service.replace_message.call_args.args[4] is None


async def test_invalid_replacement_decisions_return_validation_error() -> None:
    async with lifecycle_client(record()) as (client, _notifier, _service, store):
        response = await client.patch(
            f'/v1/messages/{ANCHOR}',
            json={'actions': [{'kind': 'decision', 'label': 'Yes', 'value': ''}]},
            headers={'Idempotency-Key': 'bad-actions'},
        )
    assert response.status_code == 422
    store.forget.assert_awaited_once()


@pytest.mark.parametrize('operation', ['edit', 'delete', 'cancel'])
async def test_mutations_require_authentication(operation: str) -> None:
    async with lifecycle_client(record()) as (client, _notifier, _service, store):
        client.headers.pop('Authorization')
        response = await request(client, operation)
    assert response.status_code == 401
    store.owned.assert_not_called()


@pytest.mark.parametrize('operation', ['edit', 'delete', 'cancel'])
@pytest.mark.parametrize(
    'failure',
    [RuntimeError, TimeoutError, asyncio.CancelledError],
)
async def test_failed_mutations_release_reservation(
    operation: str,
    failure: type[BaseException],
) -> None:
    owned = record()
    owned.interaction_id = INTERACTION
    async with lifecycle_client(owned) as (client, notifier, service, store):
        method = {
            'edit': service.edit_message,
            'delete': notifier.delete,
            'cancel': notifier.set_actions,
        }[operation]
        method.side_effect = failure('temporary failure')
        with pytest.raises(failure):
            await request(client, operation, key='retry')
        store.forget.assert_awaited_once()
        store.finish.assert_not_awaited()
        method.side_effect = None
        response = await request(client, operation, key='retry')
        assert response.status_code == 200


async def test_refused_delete_locks_cancelled_buttons_and_keeps_links() -> None:
    owned = record()
    owned.interaction_id = INTERACTION
    async with lifecycle_client(owned) as (client, notifier, service, _store):
        link = ActionButton(label='Details', kind='link', value='https://example.com')
        service.get.return_value = service.get.return_value.model_copy(
            update={'links': (link,)},
        )
        service.cancel_one.side_effect = None
        service.get.return_value = service.get.return_value.model_copy(
            update={'status': 'cancelled'},
        )
        notifier.delete.side_effect = MessageMutationUnavailableError('too old')
        response = await request(client, 'delete')
    assert response.json()['status'] == 'unavailable'
    assert notifier.set_actions.call_args.args[3] == (
        ActionButton(
            label=CancelInteractionRequest().label,
            kind='decision',
            value=DECISION_DONE,
        ),
        link,
    )
    assert owned.closed_label == CancelInteractionRequest().label


async def test_failed_ownership_commit_releases_reservation() -> None:
    owned = record()
    async with lifecycle_client(owned) as (client, _notifier, _service, store):

        @asynccontextmanager
        async def failed_commit(
            *args: object,
            **kwargs: object,
        ) -> AsyncGenerator[OwnedMessageRecord]:
            yield owned
            raise RuntimeError('commit failed')

        store.owned.side_effect = failed_commit
        with pytest.raises(RuntimeError, match='commit failed'):
            await request(client, 'delete', key='retry')
        store.forget.assert_awaited_once()


@pytest.mark.parametrize('failure', [RuntimeError('network'), TimeoutError('timeout')])
async def test_delete_fallback_failure_keeps_unavailable(failure: Exception) -> None:
    owned = record()
    owned.interaction_id = INTERACTION
    async with lifecycle_client(owned) as (client, notifier, _service, store):
        notifier.delete.side_effect = MessageMutationUnavailableError('too old')
        notifier.set_actions.side_effect = failure
        response = await request(client, 'delete', key='delete')
    assert response.status_code == 200
    assert response.json()['status'] == 'unavailable'
    assert response.json()['detail'] == 'too old'
    assert owned.closed_label is None
    assert not owned.deleted
    store.finish.assert_awaited_once()


async def test_mutation_busy_response_has_retry_after() -> None:
    from app.features.messages.exceptions import MessageMutationBusyError

    async with lifecycle_client(record()) as (client, _notifier, _service, store):
        store.owned.side_effect = MessageMutationBusyError(
            'busy',
            headers={'Retry-After': '1'},
        )
        response = await request(client, 'delete')
    assert response.status_code == 503
    assert response.headers['Retry-After'] == '1'
    assert response.json()['error'] == 'MESSAGE_MUTATION_BUSY'
