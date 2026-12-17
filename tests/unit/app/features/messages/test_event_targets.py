from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from fastapi import FastAPI

from app.core.config.registry import HuginnConfig
from app.features.auth.config import ApiKeyConfig
from app.features.channels.config import CHANNELS, ChannelConfig, ChannelConfigList
from app.features.messages import exceptions
from app.features.messages.events import EventHTTP
from bin.server import build
from lib.router import RouterContract
from tests.helpers.http_api import api_key, make_config
from tests.helpers.message_http import bound_key
from tests.unit.app.features.messages.test_event_writes import saved_receipt


@asynccontextmanager
async def event_client(
    key: ApiKeyConfig,
) -> AsyncGenerator[tuple[httpx2.AsyncClient, MagicMock]]:
    config = make_config(key)
    config.sections[CHANNELS.key] = ChannelConfigList(
        {'assistant': ChannelConfig(kind='telegram')},
    )
    service = object.__new__(EventHTTP)
    service.config = config
    service.guid = MagicMock()
    service.clock = MagicMock()
    service.anchors = MagicMock()
    service.identities = MagicMock()
    service.privacy = MagicMock()
    service.database = MagicMock()
    service.database.session.return_value.__aenter__ = AsyncMock(
        return_value=MagicMock(),
    )
    service.replay = AsyncMock(return_value=None)
    service.author = AsyncMock(
        return_value=({'author': 'service', 'api_key': 'web'}, None),
    )
    service._create = AsyncMock(return_value=(saved_receipt(), False))
    application = build()
    with (
        application.use(HuginnConfig, config),
        application.use(EventHTTP, service),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app),
            base_url='http://huginn',
            headers={'Authorization': 'Bearer web-key'},
        ) as client:
            yield (
                client,
                MagicMock(
                    replay=service.replay,
                    author=service.author,
                    _create=service._create,
                ),
            )


async def test_bound_event_key_can_omit_target() -> None:
    async with event_client(bound_key()) as (client, service):
        response = await client.post('/v1/events', json={'text': 'hello'})
    assert response.status_code == 201
    assert service._create.await_args.args[5:7] == ('assistant', '123')
    assert service._create.await_args.args[3] is None
    assert (
        response.headers['location'] == f'/v1/events/{response.json()["event"]["id"]}'
    )


@pytest.mark.parametrize(
    'target',
    [{'channel': 'other', 'chat': '123'}, {'channel': 'assistant', 'chat': 'other'}],
)
async def test_bound_event_key_cannot_override_target(target: dict[str, str]) -> None:
    async with event_client(bound_key()) as (client, service):
        response = await client.post(
            '/v1/events',
            json={'text': 'hello', 'target': target},
            headers={'Idempotency-Key': 'once'},
        )
    assert response.status_code == 403
    assert response.json()['error'] == 'FORBIDDEN_TARGET'
    service.replay.assert_not_awaited()
    service.author.assert_not_awaited()
    service._create.assert_not_awaited()


@pytest.mark.parametrize(
    ('target', 'status'),
    [(None, 400), ({}, 422), ({'channel': 'assistant'}, 422), ({'chat': '123'}, 422)],
)
async def test_unbound_event_key_requires_a_complete_target(
    target: dict[str, str] | None,
    status: int,
) -> None:
    async with event_client(api_key()) as (client, service):
        response = await client.post(
            '/v1/events',
            json={'text': 'hello', 'target': target},
        )
    assert response.status_code == status
    service.replay.assert_not_awaited()
    service._create.assert_not_awaited()


async def test_bound_event_key_still_checks_agent() -> None:
    async with event_client(bound_key()) as (client, service):
        response = await client.post(
            '/v1/events',
            json={'text': 'hello', 'agent': 'other'},
        )
    assert response.status_code == 403
    assert response.json()['error'] == 'FORBIDDEN_AGENT'
    service.replay.assert_not_awaited()
    service._create.assert_not_awaited()


@pytest.mark.parametrize('header', ['', 'has space', 'a' * 129, 'tab\there'])
async def test_event_creation_rejects_invalid_idempotency_header(header: str) -> None:
    async with event_client(bound_key()) as (client, service):
        response = await client.post(
            '/v1/events',
            json={'text': 'hello'},
            headers={'Idempotency-Key': header},
        )
    assert response.status_code == 422
    service.replay.assert_not_awaited()
    service._create.assert_not_awaited()


async def test_event_replay_returns_saved_receipt_without_accepting_or_delivering_again() -> (
    None
):
    receipt = saved_receipt()
    async with event_client(bound_key()) as (client, service):
        service.replay.return_value = receipt
        response = await client.post(
            '/v1/events',
            json={'text': 'hello'},
            headers={'Idempotency-Key': 'once'},
        )
    assert response.status_code == 200
    assert response.json() == receipt.model_dump(mode='json')
    assert service.replay.await_args.args[1] == 'once'
    service.author.assert_not_awaited()
    service._create.assert_not_awaited()


@pytest.mark.parametrize(
    ('error', 'status', 'code'),
    [
        ('IdempotencyMismatchError', 422, 'IDEMPOTENCY_MISMATCH'),
        ('IdempotencyInProgressError', 409, 'IDEMPOTENCY_IN_PROGRESS'),
        ('IdempotencyFailedError', 409, 'IDEMPOTENCY_FAILED'),
    ],
)
async def test_event_idempotency_conflict_does_not_accept_or_deliver(
    error: str,
    status: int,
    code: str,
) -> None:
    async with event_client(bound_key()) as (client, service):
        service.replay.side_effect = getattr(exceptions, error)('Different request')
        response = await client.post(
            '/v1/events',
            json={'text': 'hello'},
            headers={'Idempotency-Key': 'once'},
        )
    assert response.status_code == status
    assert response.json()['error'] == code
    service.author.assert_not_awaited()
    service._create.assert_not_awaited()
