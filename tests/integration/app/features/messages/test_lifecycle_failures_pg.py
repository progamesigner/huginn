from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import JsonValue, SecretStr
from sqlalchemy import select

from app.contracts.channels import ActionButton, ChannelNotifierContract, MessageOptions
from app.core.config.registry import HuginnConfig
from app.features.auth.config import API_KEYS, ApiKeyMessagesConfig
from app.features.channels.telegram.repositories import TelegramNotifyRepository
from app.features.conversations.sources.sqlalchemy import ConversationAnchorRecord
from app.features.interactions.contracts import InteractionServiceContract
from app.features.messages.push_store import PushStore
from app.features.messages.schemas import PushMessageRequest
from app.features.messages.sources.sqlalchemy import PushRecord
from bin.server import build
from lib.router import RouterContract
from tests.helpers.http import MockHTTP
from tests.unit.app.features.messages.test_native_chat import api_key, make_config

from . import test_lifecycle_pg
from .test_lifecycle_pg import LifecycleSetup, Setup

setup = test_lifecycle_pg.setup
lifecycle_setup = test_lifecycle_pg.lifecycle_setup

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
@pytest.mark.parametrize('failure', FAILURES)
async def test_mutation_failure_receipts_and_same_key_retry(
    lifecycle_setup: LifecycleSetup,
    setup: Setup,
    http: MockHTTP,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    failure: str,
) -> None:
    sender, _lifecycle, store, principal = lifecycle_setup
    interactions, database, _account, notifier, _clock = setup
    monkeypatch.setattr('app.exts.telegram.clients.asyncio.sleep', AsyncMock())
    decisions = (ActionButton(label='Yes', kind='decision', value='yes'),)
    receipt, _ = await sender.send(
        PushMessageRequest(
            text='hello',
            actions=decisions if operation not in {'edit', 'replace_add'} else (),
        ),
        principal,
        None,
    )
    repository = TelegramNotifyRepository(http.manager())
    token = SecretStr('token')

    async def edit(
        channel: str,
        chat: str,
        message: str,
        text: str,
        options: MessageOptions,
    ) -> None:
        await repository.edit(token, chat, message, text, options)

    async def delete(channel: str, chat: str, message: str) -> None:
        await repository.delete(token, chat, message)

    async def actions(
        channel: str,
        chat: str,
        message: str,
        buttons: tuple[ActionButton, ...],
    ) -> None:
        await repository.set_actions(token, chat, message, buttons)

    notifier.edit.side_effect = edit
    notifier.delete.side_effect = delete
    notifier.set_actions.side_effect = actions
    endpoint = (
        'editMessageReplyMarkup'
        if operation in {'cancel', 'fallback', 'lock'}
        else 'deleteMessage'
        if operation == 'delete'
        else 'editMessageText'
    )
    route = http.post(f'{BASE}/{endpoint}')
    if failure in {'network', 'timeout'}:
        route.mock(
            error=httpx2.ConnectError('offline')
            if failure == 'network'
            else httpx2.ReadTimeout('timeout'),
        )
    elif failure.endswith('_html'):
        route.mock(
            return_value=httpx2.Response(
                429 if failure == '429_html' else 502,
                text='<html>Try later</html>',
            ),
        )
    elif failure.endswith('_then_success'):
        route.mock(
            responses=[
                httpx2.Response(
                    429 if failure == '429_then_success' else 500,
                    json={'ok': False, 'parameters': {'retry_after': 0}},
                ),
                httpx2.Response(200, json={'ok': True, 'result': True}),
            ],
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
        route.mock(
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
    if operation == 'fallback':
        http.post(f'{BASE}/deleteMessage').mock(
            return_value=httpx2.Response(
                400,
                json={'ok': False, 'description': "message can't be deleted"},
            ),
        )
    async with store.owned(principal.key, receipt.anchor_id) as owned:
        assert owned is not None
        interaction_id = owned.interaction_id
    if operation == 'lock':
        assert interaction_id is not None
        current = await interactions.get(interaction_id)
        await interactions.lock(current, 'Closed')
        assert route.call_count > 0
        async with database.session() as session:
            assert (
                await session.scalar(
                    select(PushRecord).where(
                        PushRecord.api_key.endswith(f':{principal.key}'),
                    ),
                )
                is None
            )
        calls = route.call_count
        route.mock(return_value=httpx2.Response(200, json={'ok': True, 'result': True}))
        await interactions.lock(current, 'Closed')
        assert route.call_count == calls + 1
        return
    identifier = interaction_id if operation == 'cancel' else receipt.anchor_id
    assert identifier is not None
    method = (
        'post'
        if operation == 'cancel'
        else 'delete'
        if operation in {'delete', 'fallback'}
        else 'patch'
    )
    path = (
        f'/v1/interactions/{identifier}/cancel'
        if operation == 'cancel'
        else f'/v1/messages/{identifier}'
    )
    body = dict[str, JsonValue]({'text': 'updated'} if method == 'patch' else {})
    if operation in {'replace', 'replace_add'}:
        body['actions'] = [{'label': 'No', 'kind': 'decision', 'value': 'no'}]
    elif operation == 'replace_remove':
        body['actions'] = []
    application = build()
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
    with (
        application.use(PushStore, store),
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

            transient = failure in {
                '429_long',
                '429_exhausted',
                '429_html',
                '429_non_numeric',
                '502_html',
                '500',
                'network',
                'timeout',
            }
            response = await invoke()
            assert response.status_code == (503 if transient else 200), response.text
            if transient:
                assert response.json()['error'] == 'MESSAGE_MUTATION_BUSY'
                assert response.headers['Retry-After'] == (
                    '30'
                    if failure == '429_long'
                    else '0'
                    if failure == '429_exhausted'
                    else '1'
                )
            elif failure.endswith('_then_success'):
                assert response.json()['status'] == (
                    'cancelled'
                    if operation == 'cancel'
                    else 'unavailable'
                    if operation == 'fallback'
                    else 'deleted'
                    if operation == 'delete'
                    else 'updated'
                )
                assert route.call_count == 2
            else:
                assert response.json()['status'] == 'unavailable'
            operation_name = (
                'delete'
                if operation == 'fallback'
                else 'edit'
                if method == 'patch'
                else operation
            )
            namespace = f'lifecycle:{operation_name}:{identifier}:{principal.key}'
            async with database.session() as session:
                stored = await session.scalar(
                    select(PushRecord).where(
                        PushRecord.api_key == namespace,
                        PushRecord.idempotency_key == 'retry',
                    ),
                )
                assert (stored is not None) is not transient
                if stored is not None:
                    assert stored.receipt == response.json()
            calls = route.call_count
            route.mock(
                return_value=httpx2.Response(200, json={'ok': True, 'result': True}),
            )
            retried = await invoke()
            assert retried.status_code == 200, retried.text
            assert route.call_count == calls + int(transient)
            if not transient:
                assert retried.json() == response.json()

            if operation in {'replace_remove', 'replace_add'} and (
                transient or failure.endswith('_then_success')
            ):
                async with store.owned(principal.key, receipt.anchor_id) as owned:
                    assert owned is not None
                    if operation == 'replace_remove':
                        assert owned.interaction_id is None
                    else:
                        assert interaction_id is None
                        assert owned.interaction_id is not None
                        current = await interactions.get(owned.interaction_id)
                        assert current.status == 'pending'
                        assert (
                            current.external_message_id == receipt.external_message_id
                        )
                if operation == 'replace_add':
                    async with database.session() as session:
                        original = await session.get(
                            ConversationAnchorRecord,
                            receipt.anchor_id,
                        )
                        assert original is not None
                        assert (
                            original.external_message_id == f'push:{receipt.anchor_id}'
                        )
                        assert original.interaction_id is None
                if operation == 'replace_remove':
                    assert interaction_id is not None
                    previous = await interactions.get(interaction_id)
                    assert previous.status == 'cancelled'
                    assert (
                        previous.external_message_id == f'interaction:{interaction_id}'
                    )
