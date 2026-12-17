from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.contracts.auth import ApiClient
from app.core.config.registry import HuginnConfig
from app.features.interactions.exceptions import (
    InteractionNotFoundError,
    InteractionRefusedError,
)
from app.features.messages.interactions import InteractionHTTP
from tests.unit.app.features.interactions.test_tools import interaction


async def test_interaction_resources_hide_another_http_keys_namespace() -> None:
    service = MagicMock()
    service.get = AsyncMock(
        return_value=interaction().model_copy(
            update={'channel': 'other', 'agent': None},
        ),
    )
    service.resolve_once = AsyncMock()
    identities = MagicMock()
    identities.resolve = AsyncMock()
    http = InteractionHTTP(service, identities, MagicMock(), HuginnConfig(sections={}))
    client = ApiClient(
        key='web',
        agent='scout',
        agents=frozenset({'scout'}),
        asserted_user='alice',
    )
    with pytest.raises(InteractionNotFoundError):
        await http.get(uuid4(), client)
    identities.resolve.assert_not_awaited()
    service.resolve_once.assert_not_awaited()


async def test_legacy_answer_entrypoint_refuses_a_replayed_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.features.interactions.services import InteractionService

    service = object.__new__(InteractionService)
    monkeypatch.setattr(
        service,
        'resolve_once',
        AsyncMock(return_value=(interaction(), True)),
    )
    from app.features.interactions.entities import ResponseInput

    with pytest.raises(InteractionRefusedError):
        await service.resolve(
            uuid4(),
            uuid4(),
            ResponseInput(index=0),
            channel='assistant',
            chat='42',
        )


async def test_missing_agent_and_router_is_a_client_error() -> None:
    from app.features.messages.event_auth import EventPrincipal
    from app.features.messages.event_schemas import CreateEvent
    from app.features.messages.events import EventHTTP
    from app.features.messages.exceptions import UnroutableRequestError

    service = object.__new__(EventHTTP)
    with pytest.raises(UnroutableRequestError):
        await service.create(
            CreateEvent(text='answer', respond=True),
            EventPrincipal(
                ApiClient(key='web', agents=frozenset(), run_executors=frozenset()),
            ),
            None,
        )


async def test_replay_lookup_never_inserts_a_reservation() -> None:
    from app.features.messages.repositories import PushRepository

    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    session.execute = AsyncMock()
    assert (
        await PushRepository(session).lookup('namespace', 'key', 'fingerprint') is None
    )
    session.execute.assert_not_awaited()
    assert session.scalar.await_args is not None
    assert str(session.scalar.await_args.args[0]).startswith('SELECT')


@pytest.mark.parametrize('valid_attempt', [False, True])
async def test_user_header_is_checked_only_after_authentication(
    valid_attempt: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager

    import httpx2
    from fastapi import FastAPI

    from app.features.messages.events import EventHTTP
    from app.features.runs.repositories.repository import RunRepository
    from bin.server import build
    from lib.database import DatabaseContract
    from lib.router import RouterContract
    from tests.helpers.http_api import api_key, make_config

    @asynccontextmanager
    async def reading() -> AsyncGenerator[object]:
        yield MagicMock()

    database = MagicMock()
    database.session = reading
    run = (
        MagicMock(origin_channel='web', origin_chat='private', agent='scout')
        if valid_attempt
        else None
    )
    monkeypatch.setattr(RunRepository, 'event_credential', AsyncMock(return_value=run))
    application = build()
    with (
        application.use(HuginnConfig, make_config(api_key())),
        application.use(DatabaseContract, database),
        application.use(EventHTTP, MagicMock()),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url='http://huginn',
        ) as client:
            response = await client.post(
                '/v1/events',
                json={'text': 'hi'},
                headers={
                    'Authorization': 'Bearer invalid-or-attempt',
                    'X-Huginn-User': 'alice',
                },
            )
    assert response.status_code == (400 if valid_attempt else 401)
    if not valid_attempt:
        assert response.headers['WWW-Authenticate'] == 'Bearer'


async def test_delegated_final_text_does_not_repeat_forwarded_deltas() -> None:
    from app.contracts.runs import RunFrame
    from app.features.messages.event_reply import RunStreamReply

    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    child = uuid4()
    stream.recent = AsyncMock(
        return_value=(
            RunFrame(event='delta', data={'text': 'first', 'child_run': str(child)}),
        ),
    )
    reply = RunStreamReply(stream, uuid4(), 'web')
    await reply.on_run(child)
    await reply.on_text('first second')
    calls = stream.append.await_args_list
    assert calls[-1].args[2][0].data['text'] == ' second'
