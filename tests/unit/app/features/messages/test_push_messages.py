from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI

from app.contracts.channels import ChannelNotifierContract, SentMessage
from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import TranscriptServiceContract
from app.features.auth.config import ApiKeyConfig
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.messages.push_store import PushStore
from bin.server import build
from lib.router import RouterContract

from .test_native_chat import api_key, make_config


@asynccontextmanager
async def push_client(
    key: ApiKeyConfig,
    store: AsyncMock | None = None,
    *,
    raise_app_exceptions: bool = True,
) -> AsyncGenerator[tuple[httpx2.AsyncClient, AsyncMock]]:
    application = build()
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.notify.return_value = SentMessage(external_id='42')
    anchors = AsyncMock(spec=ConversationAnchorServiceContract)
    anchors.record.return_value = UUID(int=1)
    with (
        application.use(PushStore, store or AsyncMock(spec=PushStore)),
        application.use(HuginnConfig, make_config(key)),
        application.use(ChannelNotifierContract, notifier),
        application.use(ConversationAnchorServiceContract, anchors),
        application.use(
            TranscriptServiceContract,
            AsyncMock(spec=TranscriptServiceContract),
        ),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(
                app=app,
                raise_app_exceptions=raise_app_exceptions,
            ),
            base_url='http://huginn',
            headers={'Authorization': 'Bearer web-key'},
        ) as client:
            yield client, notifier


def bound_key() -> ApiKeyConfig:
    return ApiKeyConfig.model_validate(
        {
            **api_key().model_dump(),
            'messages': {'channel': 'assistant', 'chat': '123'},
        },
    )


async def test_bound_key_can_omit_target() -> None:
    async with push_client(bound_key()) as (client, notifier):
        response = await client.post('/v1/messages', json={'text': 'hello'})
    assert response.status_code == 201
    assert response.json()['channel'] == 'assistant'
    assert response.json()['chat'] == '123'
    notifier.notify.assert_awaited_once_with('assistant', '123', 'hello', options=None)


@pytest.mark.parametrize('target', [{'channel': 'other'}, {'chat': 'other'}])
async def test_bound_key_cannot_override_target(target: dict[str, str]) -> None:
    async with push_client(bound_key()) as (client, notifier):
        response = await client.post('/v1/messages', json={'text': 'hello', **target})
    assert response.status_code == 403
    assert response.json()['error'] == 'FORBIDDEN_TARGET'
    notifier.notify.assert_not_awaited()


@pytest.mark.parametrize('target', [{}, {'channel': 'assistant'}, {'chat': '123'}])
async def test_unbound_key_requires_target(target: dict[str, str]) -> None:
    async with push_client(api_key()) as (client, notifier):
        response = await client.post('/v1/messages', json={'text': 'hello', **target})
    assert response.status_code == 422
    assert response.json()['error'] == 'INVALID_REQUEST'
    notifier.notify.assert_not_awaited()


async def test_bound_key_still_checks_agent() -> None:
    async with push_client(bound_key()) as (client, notifier):
        response = await client.post(
            '/v1/messages',
            json={'text': 'hello', 'agent': 'other'},
        )
    assert response.status_code == 403
    assert response.json()['error'] == 'FORBIDDEN_AGENT'
    notifier.notify.assert_not_awaited()


async def test_push_replays_first_receipt_without_sending() -> None:
    from app.features.messages.push_store import PushStore
    from app.features.messages.schemas import PushedMessage

    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = PushedMessage(
        anchor_id=UUID(int=9),
        channel='assistant',
        chat='123',
        external_message_id='7',
    )
    async with push_client(bound_key(), store=store) as (client, notifier):
        response = await client.post(
            '/v1/messages',
            json={'text': 'hello'},
            headers={'Idempotency-Key': 'job-1'},
        )
    assert response.status_code == 200
    assert response.json()['external_message_id'] == '7'
    assert response.json()['anchor_id'] == str(UUID(int=9))
    notifier.notify.assert_not_awaited()


@pytest.mark.parametrize('header', ['', 'has space', 'a' * 129, 'tab\there'])
async def test_push_rejects_invalid_idempotency_header(header: str) -> None:
    async with push_client(bound_key()) as (client, notifier):
        response = await client.post(
            '/v1/messages',
            json={'text': 'hello'},
            headers={'Idempotency-Key': header},
        )
    assert response.status_code == 422
    notifier.notify.assert_not_awaited()


async def test_first_push_saves_receipt_after_sending() -> None:
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    async with push_client(bound_key(), store=store) as (client, notifier):
        response = await client.post(
            '/v1/messages',
            json={'text': 'hello'},
            headers={'Idempotency-Key': 'job-1'},
        )
    assert response.status_code == 201
    notifier.notify.assert_awaited_once()
    store.reserve.assert_awaited_once()
    assert store.reserve.call_args.args[:2] == ('web', 'job-1')
    store.finish.assert_awaited_once()
    assert store.finish.call_args.args[2].model_dump(mode='json') == response.json()


@pytest.mark.parametrize(
    ('error', 'status', 'name'),
    [
        ('IdempotencyMismatchError', 422, 'IDEMPOTENCY_MISMATCH'),
        ('IdempotencyInProgressError', 409, 'IDEMPOTENCY_IN_PROGRESS'),
    ],
)
async def test_push_conflicts_do_not_send(error: str, status: int, name: str) -> None:
    from app.features.messages import exceptions

    store = AsyncMock(spec=PushStore)
    store.reserve.side_effect = getattr(exceptions, error)('already reserved')
    async with push_client(bound_key(), store=store) as (client, notifier):
        response = await client.post(
            '/v1/messages',
            json={'text': 'hello'},
            headers={'Idempotency-Key': 'job-1'},
        )
    assert response.status_code == status
    assert response.json()['error'] == name
    notifier.notify.assert_not_awaited()


@pytest.mark.parametrize('failure', ['unsent', 'uncertain', 'local', 'unknown'])
async def test_only_definitely_unsent_failures_release_reservation(
    failure: str,
) -> None:
    from app.contracts.channels import (
        MessageDeliveryUncertainError,
        MessageNotSentError,
    )
    from app.features.channels.exceptions import ChannelError

    errors = {
        'unsent': MessageNotSentError('refused'),
        'uncertain': MessageDeliveryUncertainError('timeout or partial send'),
        'local': ChannelError('unknown channel'),
        'unknown': RuntimeError('unknown outcome'),
    }
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    async with push_client(bound_key(), store=store) as (client, notifier):
        notifier.notify.side_effect = errors[failure]
        with pytest.raises(type(errors[failure])):
            await client.post(
                '/v1/messages',
                json={'text': 'hello'},
                headers={'Idempotency-Key': 'job-1'},
            )
    if failure in {'unsent', 'local'}:
        store.forget.assert_awaited_once_with('web', 'job-1')
    else:
        store.forget.assert_not_awaited()
    store.finish.assert_not_awaited()


async def test_without_header_never_reserves() -> None:
    store = AsyncMock(spec=PushStore)
    async with push_client(api_key(), store=store) as (client, notifier):
        response = await client.post(
            '/v1/messages',
            json={'channel': 'assistant', 'chat': '123', 'text': 'hello'},
        )
    assert response.status_code == 201
    notifier.notify.assert_awaited_once()
    store.reserve.assert_not_awaited()
    store.finish.assert_not_awaited()


async def test_validation_happens_before_reserving() -> None:
    store = AsyncMock(spec=PushStore)
    async with push_client(bound_key(), store=store) as (client, notifier):
        response = await client.post(
            '/v1/messages',
            json={'channel': 'other', 'text': 'hello'},
            headers={'Idempotency-Key': 'job-1'},
        )
    assert response.status_code == 403
    store.reserve.assert_not_awaited()
    notifier.notify.assert_not_awaited()


@pytest.mark.parametrize('uncertain', [False, True])
async def test_delivery_failures_keep_the_existing_500_contract(
    uncertain: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.contracts.channels import (
        MessageDeliveryUncertainError,
        MessageNotSentError,
    )

    monkeypatch.setenv('HUGINN_ENVIRONMENT', 'prod')
    store = AsyncMock(spec=PushStore)
    store.reserve.return_value = None
    async with push_client(bound_key(), store=store, raise_app_exceptions=False) as (
        client,
        notifier,
    ):
        notifier.notify.side_effect = (
            MessageDeliveryUncertainError('uncertain')
            if uncertain
            else MessageNotSentError('refused')
        )
        response = await client.post(
            '/v1/messages',
            json={'text': 'hello'},
            headers={'Idempotency-Key': 'job-1'},
        )
    assert response.status_code == 500
    assert response.json()['error'] == 'UNKNOWN_ERROR'
    assert response.json()['code'] == 0
    if uncertain:
        store.forget.assert_not_awaited()
    else:
        store.forget.assert_awaited_once_with('web', 'job-1')
