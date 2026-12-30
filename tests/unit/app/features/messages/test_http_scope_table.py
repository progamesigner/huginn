from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config.registry import HuginnConfig
from app.features.auth.config import ApiKeyRunsConfig
from app.features.channels.registry import CommandRegistry
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventRecord,
)
from app.features.messages.events import EventHTTP
from app.features.messages.interactions import InteractionHTTP
from app.features.runs.schedule_http import ScheduleHTTP
from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord
from bin.server import build
from lib.database import DatabaseContract
from lib.redis import RedisContract
from lib.router import RouterContract
from tests.helpers.clock import FakeClock
from tests.helpers.http_api import api_key, make_config
from tests.helpers.logging import make_logger
from tests.helpers.records import mapped_tables
from tests.helpers.redis import FakeClient, make_redis
from tests.unit.app.features.interactions.test_tools import interaction

CASES = [
    (
        'POST',
        '/v1/events',
        {
            'text': 'foreign',
            'target': {
                'channel': 'http',
                'chat': 'private',
                'conversation_id': '{conversation}',
            },
        },
    ),
    ('GET', '/v1/events/{event}', None),
    ('POST', '/v1/events/{event}/revisions', {'text': 'foreign'}),
    ('PUT', '/v1/events/{event}/retraction', None),
    ('PUT', '/v1/events/{event}/reaction', {'emoji': '👍'}),
    ('DELETE', '/v1/events/{event}/reaction', None),
    ('GET', '/v1/interactions/{interaction}', None),
    ('PUT', '/v1/interactions/{interaction}/answer', {'index': 0}),
    ('PUT', '/v1/interactions/{interaction}/cancellation', None),
    ('GET', '/v1/conversations/{conversation}', None),
    ('GET', '/v1/conversations/{conversation}/events', None),
    ('GET', '/v1/conversations/{conversation}/agents', None),
    ('PUT', '/v1/conversations/{conversation}/agents', {'agents': ['scout']}),
    ('PUT', '/v1/conversations/{conversation}/closure', None),
    (
        'PUT',
        '/v1/conversations/{conversation}/membership',
        {'user': 'new', 'present': True},
    ),
    ('GET', '/v1/runs/{run}/events', None),
    ('PATCH', '/v1/schedules/{schedule}', {'prompt': 'foreign'}),
    ('DELETE', '/v1/schedules/{schedule}', None),
]


@pytest.mark.parametrize(('method', 'path', 'body'), CASES)
@pytest.mark.parametrize('sse', [False, True])
async def test_every_http_resource_route_hides_a_foreign_key_with_404(
    method: str,
    path: str,
    body: dict[str, object] | None,
    sse: bool,
) -> None:
    import json

    mapped_tables()
    clock = FakeClock()
    identifiers = {
        name: uuid4()
        for name in ('event', 'interaction', 'conversation', 'run', 'schedule')
    }
    row = EventRecord(
        id=identifiers['event'],
        conversation_id=identifiers['conversation'],
        seq=1,
        kind='card',
        author='service',
        api_key='other',
        body={},
        occurred_at=clock.now(),
        created_at=clock.now(),
        legacy=False,
        interaction_id=identifiers['interaction'],
    )
    chat = ConversationRecord(id=uuid4(), channel='other', chat_id='private')
    segment = EventConversationRecord(
        id=identifiers['conversation'],
        chat_id=chat.id,
        agent=None,
    )
    session = MagicMock(spec=AsyncSession)

    async def get(model: object, identifier: object) -> object:
        return chat if model is ConversationRecord else row

    session.get = AsyncMock(side_effect=get)
    session.scalar = AsyncMock(return_value=None if '/runs/' in path else row.id)
    if '/schedules/' in path:
        session.scalar.side_effect = [
            chat.id,
            TriggerScheduleRecord(
                id=identifiers['schedule'],
                chat_id=chat.id,
                agent='scout',
                executor=None,
            ),
        ]
        session.scalars = AsyncMock(return_value=[chat.id])
    result = MagicMock()
    result.one_or_none.return_value = (segment, chat)
    session.execute = AsyncMock(return_value=result)

    @asynccontextmanager
    async def reading() -> AsyncGenerator[AsyncSession]:
        assert isinstance(session, AsyncSession)
        yield session

    database = MagicMock()
    database.session = reading
    database.transaction = reading
    config = make_config(
        api_key(agent='scout').model_copy(update={'runs': ApiKeyRunsConfig()}),
    )
    intake = MagicMock()
    intake.take = AsyncMock(return_value=())
    events = EventHTTP(
        database,
        MagicMock(),
        clock,
        config,
        MagicMock(),
        MagicMock(),
        intake,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        CommandRegistry(),
        logger=make_logger(),
    )
    interactions = MagicMock()
    interactions.get = AsyncMock(
        return_value=interaction().model_copy(
            update={'channel': 'other', 'chat': 'private'},
        ),
    )
    http = InteractionHTTP(interactions, MagicMock(), MagicMock(), config)
    application = build()
    with (
        application.use(RedisContract, make_redis(FakeClient())),
        application.use(DatabaseContract, database),
        application.use(EventHTTP, events),
        application.use(
            ScheduleHTTP,
            ScheduleHTTP(
                database,
                MagicMock(),
                clock,
                config,
                MagicMock(),
                MagicMock(),
            ),
        ),
        application.use(InteractionHTTP, http),
        application.use(HuginnConfig, config),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url='http://huginn',
        ) as client:
            response = await client.request(
                method,
                path.format(**identifiers),
                json=json.loads(
                    json.dumps(body).replace(
                        '{conversation}',
                        str(identifiers['conversation']),
                    ),
                )
                if body is not None
                else None,
                headers={
                    'Authorization': 'Bearer web-key',
                    'Accept': 'text/event-stream' if sse else 'application/json',
                },
            )
    assert response.status_code == 404, response.text
    assert response.headers['Content-Type'].startswith('application/problem+json')


def test_scope_table_covers_all_target_resource_routes() -> None:
    from fastapi.routing import APIRoute

    from app.features.messages import (
        conversation_endpoints,
        event_endpoints,
        interaction_endpoints,
    )
    from app.features.runs import endpoints, schedule_endpoints

    covered = {
        (
            method,
            path.replace('{event}', '{identifier}')
            .replace('{interaction}', '{identifier}')
            .replace('{conversation}', '{identifier}')
            .replace('{schedule}', '{identifier}'),
        )
        for method, path, _ in CASES
    }
    routes = [
        *event_endpoints.router.routes,
        *conversation_endpoints.router.routes,
        *interaction_endpoints.router.routes,
        *schedule_endpoints.router.routes,
        *(
            route
            for route in endpoints.router.routes
            if isinstance(route, APIRoute) and route.path == '/v1/runs/{run}/events'
        ),
    ]
    required = {
        (method, route.path)
        for route in routes
        if isinstance(route, APIRoute)
        and ('{' in route.path or route.path == '/v1/events')
        for method in route.methods or ()
    }
    assert required <= covered
