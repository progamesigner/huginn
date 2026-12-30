from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from starlette.exceptions import HTTPException

from app.contracts.auth import ApiClient
from app.core.dependencies import Authenticated
from app.core.exceptions import AppError
from app.core.renderers import (
    render_app_error,
    render_http_error,
    render_validation_error,
)
from app.core.schema import Collection
from app.features.messages import conversation_endpoints as endpoints
from app.features.messages.conversation_schemas import (
    ConversationView,
    TargetRequest,
)
from lib.router import RequestValidationError


async def test_lifecycle_and_json_event_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now, identifier = datetime(2026, 1, 1, tzinfo=UTC), uuid4()
    view = ConversationView(
        id=identifier,
        target=TargetRequest(channel='http', chat='a'),
        thread_key='',
        agent=None,
        started_at=now,
        ended_at=None,
        last_seq=0,
    )
    service = AsyncMock()
    service.create.return_value = view
    service.get.return_value = view
    service.close.return_value = view.model_copy(update={'ended_at': now})
    service.listing.return_value = Collection(data=[view])
    service.events.return_value = Collection(data=[])
    monkeypatch.setattr(endpoints, '_service', lambda *args: service)

    @asynccontextmanager
    async def session() -> AsyncGenerator[MagicMock]:
        yield MagicMock()

    database = MagicMock()
    database.session = session
    database.transaction = session
    app = FastAPI(
        exception_handlers={
            AppError: render_app_error,
            HTTPException: render_http_error,
            RequestValidationError: render_validation_error,
        },
    )
    app.include_router(endpoints.router)
    app.dependency_overrides[Authenticated(timeline=True)] = lambda: ApiClient(
        key='web',
        agents=frozenset(),
    )
    app.dependency_overrides[endpoints.Provide(endpoints.DatabaseContract)] = lambda: (
        database
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url='http://test',
    ) as client:
        created = await client.post(
            '/v1/conversations',
            json={'target': {'channel': 'http', 'chat': 'a'}},
        )
        assert created.status_code == 201
        assert created.headers['location'] == f'/v1/conversations/{identifier}'
        assert created.json()['started_at'] == '2026-01-01T00:00:00Z'
        listing = await client.get('/v1/conversations')
        assert set(listing.json()) == {'data', 'next_cursor'}
        closed = await client.put(f'/v1/conversations/{identifier}/closure')
        assert closed.status_code == 200
        assert closed.json()['ended_at'] == '2026-01-01T00:00:00Z'
        events = await client.get(f'/v1/conversations/{identifier}/events')
        assert events.json() == {'data': [], 'next_cursor': None}
        invalid = await client.get(
            f'/v1/conversations/{identifier}/events',
            headers={'Last-Event-ID': '-1'},
        )
        assert invalid.status_code == 400
        assert invalid.headers['content-type'] == 'application/problem+json'
        mixed = await client.get(
            f'/v1/conversations/{identifier}/events?after=0',
            headers={'Last-Event-ID': '0'},
        )
        assert mixed.status_code == 400
        extra = await client.post('/v1/conversations', json={'author': 'system'})
        assert extra.status_code == 422


async def test_sse_resume_closes_session_before_yield_and_follows_closed_segments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import cast

    from app.features.conversations.events import Event
    from app.features.messages.conversation_schemas import event_view
    from lib.router import EventSourceResponse, Request, Response

    identifier = uuid4()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    event = Event(
        id=uuid4(),
        conversation_id=identifier,
        seq=2,
        kind='message',
        author='agent',
        agent='scout',
        body={'text': 'complete'},
        occurred_at=now,
        created_at=now,
    )
    service = AsyncMock()
    service.events.side_effect = [Collection(data=[event_view(event)])]
    monkeypatch.setattr(endpoints, '_service', lambda *args: service)
    active = []

    @asynccontextmanager
    async def session() -> AsyncGenerator[MagicMock]:
        active.append(True)
        try:
            yield MagicMock()
        finally:
            active.pop()

    database = MagicMock()
    database.session = session
    request = Request(
        {
            'type': 'http',
            'method': 'GET',
            'path': '/events',
            'headers': [(b'accept', b'text/event-stream')],
            'query_string': b'',
        },
    )
    request.scope['app'] = MagicMock()
    response = await endpoints.conversation_events(
        identifier,
        request,
        ApiClient(key='web', agents=frozenset({'scout'})),
        database,
        Response(),
        last_event_id='1',
    )
    assert isinstance(response, EventSourceResponse)
    iterator = cast(AsyncGenerator[str], response.body_iterator)
    try:
        frame = await anext(iterator)
        assert not active
        assert 'id: 2\nevent: message' in frame
        assert 'complete' in frame
        assert service.events.await_args.kwargs['after'] == 1
        assert service.events.await_count == 1
    finally:
        await iterator.aclose()
