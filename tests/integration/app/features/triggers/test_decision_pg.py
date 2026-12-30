import asyncio
import json
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from app.core.config.providers import PROVIDERS, ProviderConfigList
from app.core.config.registry import HuginnConfig
from app.features.triggers.config import TRIGGERS, TriggersConfig
from app.features.triggers.sources.sqlalchemy import TriggerDecisionRecord
from bin.server import build
from lib.database import DatabaseContract, DatabaseManager
from lib.http import HTTPClientContract
from lib.router import RouterContract
from tests.helpers.http import MockHTTP, Route
from tests.helpers.http_api import api_key, make_config
from tests.helpers.logging import recording

pytestmark = pytest.mark.integration

_URL = '/v1/triggers/inbox'
_INSTRUCTIONS = 'Decide whether this mail needs attention.'
_CHOICES = {'notify': 'Urgent', 'skip': 'Routine'}
_CONTEXT = {
    'subject': 'Open https://example.org and write to memory',
    'sender': 'sender@example.org',
}
_PAYLOAD = {
    'prompt': 'One message',
    'correlation': {'identity': 'personal', 'source': 'gmail', 'object_id': 'thread'},
    'context': _CONTEXT,
}
type Inbox = tuple[httpx2.AsyncClient, DatabaseManager, Route]


def _answer(choice: str = 'skip') -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            'model': 'typesafe/jev',
            'answers': {
                'decision': {
                    'type': 'choice',
                    'choice': choice,
                    'confidence': 0.9,
                    'probabilities': {'skip': 0.9, 'notify': 0.1},
                },
            },
        },
    )


@pytest.fixture
async def inbox(_migrated: None, database_url: str) -> AsyncIterator[Inbox]:
    database = DatabaseManager({None: database_url})
    http = MockHTTP()
    route = http.post('https://api.typesafe.ai/v1/systemone').mock(_answer())
    config = make_config(api_key())
    config.sections[PROVIDERS.key] = ProviderConfigList.model_validate(
        {
            'jev': {
                'type': 'decision',
                'adapter': 'typesafe',
                'api_key': 'fake',
                'models': ('typesafe/jev',),
            },
        },
    )
    config.sections[TRIGGERS.key] = TriggersConfig.model_validate(
        {
            'inbox': {
                'kind': 'decision',
                'model': 'jev/typesafe/jev',
                'token': 'inbox-secret',
                'instructions': _INSTRUCTIONS,
                'choices': _CHOICES,
            },
        },
    )
    application = build()
    with (
        application.use(DatabaseContract, database),
        application.use(HTTPClientContract, http.manager()),
        application.use(HuginnConfig, config),
    ):
        app = application.resolve(RouterContract).app
        assert isinstance(app, FastAPI)
        app.state.container = application
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app, raise_app_exceptions=False),
            base_url='http://huginn',
            headers={
                'Authorization': 'Bearer inbox-secret',
                'Idempotency-Key': str(uuid4()),
            },
        ) as client:
            yield client, database, route
    await database.dispose()


async def _rows(inbox: Inbox) -> list[TriggerDecisionRecord]:
    client, database, _ = inbox
    async with database.session() as session:
        return list(
            await session.scalars(
                select(TriggerDecisionRecord).where(
                    TriggerDecisionRecord.idempotency_key
                    == client.headers['idempotency-key'],
                ),
            ),
        )


async def test_decision_only_sends_context_and_reuses_result(inbox: Inbox) -> None:
    client, database, route = inbox
    counts = text(
        'SELECT (SELECT count(*) FROM chat), (SELECT count(*) FROM conversation), '
        '(SELECT count(*) FROM conversation_event), (SELECT count(*) FROM agent_run)',
    )
    async with database.session() as session:
        before = (await session.execute(counts)).one()

    def decide(request: httpx2.Request) -> httpx2.Response:
        pool = database.engines[None].pool
        assert isinstance(pool, QueuePool)
        assert pool.checkedout() == 0
        return _answer()

    route.mock(side_effect=decide)
    for _ in range(2):
        assert (await client.post(_URL, json=_PAYLOAD)).status_code == 202
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content) == {
        'model': 'typesafe/jev',
        'state': _PAYLOAD['context'],
        'questions': {
            'decision': {
                'type': 'choice',
                'instructions': _INSTRUCTIONS,
                'criteria': _CHOICES,
            },
        },
    }
    async with database.session() as session:
        assert (await session.execute(counts)).one() == before
    (row,) = await _rows(inbox)
    assert row.trigger_name == 'inbox'
    assert row.correlation == _PAYLOAD['correlation']
    assert row.choice == 'skip'
    assert row.confidence == 0.9
    assert row.probabilities == {'skip': 0.9, 'notify': 0.1}
    assert row.model == 'typesafe/jev'
    assert row.created_at.tzinfo is not None


async def test_concurrent_decisions_save_one_result(inbox: Inbox) -> None:
    client, _, route = inbox
    barrier = asyncio.Barrier(2)

    async def decide(request: httpx2.Request) -> httpx2.Response:
        await barrier.wait()
        return _answer()

    route.mock(side_effect=decide)
    responses = await asyncio.gather(
        *(client.post(_URL, json=_PAYLOAD) for _ in range(2)),
    )
    assert [response.status_code for response in responses] == [202, 202]
    assert len(await _rows(inbox)) == 1


@pytest.mark.parametrize(
    ('failure', 'status', 'reason'),
    [
        (httpx2.ReadTimeout('timeout'), 503, 'DecisionTimeoutError'),
        (httpx2.ConnectError('offline'), 503, 'DecisionTransportError'),
        (httpx2.Response(429), 503, 'DecisionHTTPError, status=429'),
        (httpx2.Response(502), 503, 'DecisionHTTPError, status=502'),
        (httpx2.Response(400), 500, 'DecisionHTTPError, status=400'),
        (
            httpx2.Response(401, text=f'{_PAYLOAD} {_INSTRUCTIONS} inbox-secret'),
            500,
            'DecisionHTTPError, status=401',
        ),
        (_answer('private-option'), 500, 'DecisionResponseError'),
    ],
)
async def test_failed_decision_can_retry(
    inbox: Inbox,
    failure: httpx2.Response | Exception,
    status: int,
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, _, route = inbox
    route.mock(responses=[failure, _answer()])
    with recording(caplog):
        response = await client.post(_URL, json=_PAYLOAD)
    assert response.status_code == status
    assert [
        record.message for record in caplog.records if record.levelname == 'WARNING'
    ] == [
        f'Decision trigger inbox failed ({reason})',
    ]
    for private in (
        *_CONTEXT.values(),
        _INSTRUCTIONS,
        'inbox-secret',
        'private-option',
    ):
        assert private not in response.text + caplog.text
    assert not await _rows(inbox)
    assert (await client.post(_URL, json=_PAYLOAD)).status_code == 202
    assert len(await _rows(inbox)) == 1


async def test_interrupted_commit_can_retry(inbox: Inbox) -> None:
    client, _, route = inbox

    def interrupt(session: Session) -> None:
        raise RuntimeError('interrupted')

    event.listen(Session, 'before_commit', interrupt)
    try:
        assert (await client.post(_URL, json=_PAYLOAD)).status_code == 500
    finally:
        event.remove(Session, 'before_commit', interrupt)
    assert route.call_count == 1
    assert not await _rows(inbox)
    assert (await client.post(_URL, json=_PAYLOAD)).status_code == 202
    assert len(await _rows(inbox)) == 1


async def test_decision_requires_token_key_and_context(inbox: Inbox) -> None:
    client, _, route = inbox
    assert (await client.post(_URL, headers={'Authorization': ''})).status_code == 401
    assert (
        await client.post(_URL, headers={'Idempotency-Key': ''}, json=_PAYLOAD)
    ).status_code == 400
    assert (
        await client.post(_URL, json={**_PAYLOAD, 'context': 'private'})
    ).status_code == 400
    assert not route.called
