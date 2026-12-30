from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.core.config.registry import HuginnConfig
from app.features.messages.event_schemas import Revision
from app.features.messages.events import EventHTTP
from bin.server import build
from lib.router import RouterContract
from tests.helpers.http_api import make_config
from tests.helpers.message_http import bound_key
from tests.unit.app.features.messages.test_event_writes import saved_receipt


@asynccontextmanager
async def mutations() -> AsyncGenerator[tuple[httpx2.AsyncClient, AsyncMock]]:
    application = build()
    service = AsyncMock(spec=EventHTTP)
    service.mutate.return_value = saved_receipt(), False
    with (
        application.use(HuginnConfig, make_config(bound_key())),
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
            yield client, service


@pytest.mark.parametrize('body', [{}, {'text': None}, {'actions': None}, {'text': ''}])
def test_revision_requires_a_non_null_change(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Revision.model_validate(body)
    assert Revision(actions=()).actions == ()


@pytest.mark.parametrize(
    ('method', 'path', 'body'),
    [
        ('POST', '/v1/events/{id}/revisions', {'text': 'updated'}),
        ('PUT', '/v1/events/{id}/retraction', None),
        ('PUT', '/v1/events/{id}/reaction', {'emoji': '👍'}),
        ('DELETE', '/v1/events/{id}/reaction', None),
        ('PUT', '/v1/interactions/{id}/cancellation', {'label': 'Done'}),
    ],
)
@pytest.mark.parametrize('key', ['', 'with space', 'a' * 129])
async def test_invalid_mutation_key_is_rejected_before_acceptance(
    method: str,
    path: str,
    body: dict[str, str] | None,
    key: str,
) -> None:
    async with mutations() as (client, service):
        response = await client.request(
            method,
            path.format(id=uuid4()),
            json=body,
            headers={'Idempotency-Key': key},
        )
    assert response.status_code == 422
    service.mutate.assert_not_awaited()


@pytest.mark.parametrize(
    'actions',
    [
        [{'kind': 'decision', 'label': 'Yes', 'value': 'yes'}] * 11,
        [{'kind': 'decision', 'label': 'Yes', 'value': ''}],
        [{'kind': 'decision', 'label': 'Yes', 'value': 'x' * 2001}],
        [{'kind': 'decision', 'label': 'x' * 201, 'value': 'yes'}],
    ],
)
async def test_invalid_replacement_decisions_are_refused_before_acceptance(
    actions: list[dict[str, str]],
) -> None:
    async with mutations() as (client, service):
        response = await client.post(
            f'/v1/events/{uuid4()}/revisions',
            json={'actions': actions},
        )
    assert response.status_code == 422
    service.mutate.assert_not_awaited()


async def test_mutation_contention_preserves_retry_after_and_capacity_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    from app.contracts.auth import ApiClient
    from app.features.messages.event_auth import EventPrincipal
    from app.features.messages.exceptions import MessageMutationBusyError

    service = object.__new__(EventHTTP)
    session = MagicMock()
    service.database = MagicMock()
    service.database.transaction.return_value.__aenter__ = AsyncMock(
        return_value=session,
    )
    service.replay = AsyncMock(return_value=None)
    service.reserve = AsyncMock(return_value=None)
    service.guid = MagicMock()
    service.clock = MagicMock()
    service.history = MagicMock(
        return_value=MagicMock(
            _record=AsyncMock(return_value=(MagicMock(), MagicMock(channel='web'))),
        ),
    )
    from app.features.conversations.sources.sqlalchemy import EventRecord
    from tests.helpers.clock import FakeClock
    from tests.helpers.records import mapped_tables

    mapped_tables()
    root = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='message',
        author='service',
        api_key='web',
        body={},
        legacy=False,
        occurred_at=FakeClock().now(),
        created_at=FakeClock().now(),
    )
    monkeypatch.setattr(
        'app.features.messages.events.DeliveryRepository',
        MagicMock(return_value=MagicMock(root=AsyncMock(return_value=root))),
    )
    monkeypatch.setattr(
        'app.features.messages.events.EventOwnershipRepository',
        MagicMock(
            return_value=MagicMock(find=AsyncMock(side_effect=BlockingIOError('busy'))),
        ),
    )
    with pytest.raises(MessageMutationBusyError) as busy:
        await service.mutate(
            root.id,
            EventPrincipal(ApiClient(key='web', agents=frozenset())),
            'retraction',
        )
    assert busy.value.status == 503
    assert busy.value.headers == {'Retry-After': '1'}
