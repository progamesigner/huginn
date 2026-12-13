from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import UUID

import httpx2
import pytest
from fastapi import FastAPI

from app.contracts.channels import ChannelNotifierContract, SentMessage
from app.core.config.registry import HuginnConfig
from app.features.auth.config import ApiKeyConfig
from app.features.conversations.contracts import ConversationAnchorServiceContract
from bin.server import build
from lib.router import RouterContract

from .test_native_chat import api_key, make_config


@asynccontextmanager
async def push_client(
    key: ApiKeyConfig,
) -> AsyncGenerator[tuple[httpx2.AsyncClient, AsyncMock]]:
    application = build()
    notifier = AsyncMock(spec=ChannelNotifierContract)
    notifier.notify.return_value = SentMessage(external_id='42')
    anchors = AsyncMock(spec=ConversationAnchorServiceContract)
    anchors.record.return_value = UUID(int=1)
    with (
        application.use(HuginnConfig, make_config(key)),
        application.use(ChannelNotifierContract, notifier),
        application.use(ConversationAnchorServiceContract, anchors),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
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
