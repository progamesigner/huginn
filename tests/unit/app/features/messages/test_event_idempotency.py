from unittest.mock import AsyncMock, MagicMock

import pytest

from app.contracts.auth import ApiClient
from app.features.messages.event_auth import EventPrincipal
from app.features.messages.event_schemas import CreateEvent, EventTarget
from app.features.messages.events import EventHTTP
from app.features.messages.exceptions import (
    ConversationBusyError,
    InvalidAttachmentError,
)
from lib.redis.scripts import RELEASE
from tests.helpers.http_api import BusyClient, api_key, make_config
from tests.helpers.logging import make_logger
from tests.helpers.redis import FakeClient, make_redis
from tests.unit.app.features.messages.test_event_writes import saved_receipt


def service_for(redis: FakeClient) -> tuple[EventHTTP, EventPrincipal, CreateEvent]:
    service = object.__new__(EventHTTP)
    service.config = make_config(api_key(agent='scout'))
    service.database = MagicMock()
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    for context in (service.database.session, service.database.transaction):
        context.return_value.__aenter__ = AsyncMock(return_value=session)
    service.guid = MagicMock()
    service.clock = MagicMock()
    service.anchors = MagicMock()
    service.identities = MagicMock()
    service.privacy = MagicMock()
    service.replay = AsyncMock(return_value=None)
    service.reserve = AsyncMock(return_value=None)
    service.intake = MagicMock()
    service.intake.take = AsyncMock(return_value=())
    service.turns = MagicMock()
    service.turns.plan = AsyncMock()
    service.redis = make_redis(redis)
    service.logger = make_logger()
    service.locks = set()
    caller = EventPrincipal(
        ApiClient(
            key='web',
            agents=frozenset({'scout'}),
            agent='scout',
            run_executors=frozenset(),
        ),
    )
    body = CreateEvent(
        text='hello',
        respond=True,
        target=EventTarget(channel='http', chat='same-thread'),
    )
    return service, caller, body


@pytest.mark.parametrize('key', [None, 'once'])
@pytest.mark.parametrize('repeated', [False, True])
async def test_busy_conversation_rechecks_only_a_keyed_replay_before_intake(
    key: str | None,
    repeated: bool,
) -> None:
    redis = BusyClient()
    service, caller, body = service_for(redis)
    receipt = saved_receipt()
    assert isinstance(service.replay, AsyncMock)
    service.replay.side_effect = [None, receipt if repeated else None]
    if repeated and key is not None:
        assert await service.create(body, caller, key) == (receipt, True)
    else:
        with pytest.raises(ConversationBusyError):
            await service.create(body, caller, key)
    assert service.replay.await_count == (2 if key is not None else 1)
    assert isinstance(service.intake, MagicMock)
    service.intake.take.assert_not_awaited()
    assert isinstance(service.turns, MagicMock)
    service.turns.plan.assert_not_awaited()
    assert isinstance(service.reserve, AsyncMock)
    service.reserve.assert_not_awaited()
    assert redis.evaluated == []


@pytest.mark.parametrize('key', [None, 'once'])
async def test_refused_intake_releases_only_the_lock_it_acquired(
    key: str | None,
) -> None:
    redis = FakeClient()
    service, caller, body = service_for(redis)
    assert isinstance(service.intake, MagicMock)

    async def refuse(*args: object) -> InvalidAttachmentError:
        assert len(redis.writes) == 1
        assert isinstance(service.database, MagicMock)
        service.database.transaction.assert_not_called()
        return InvalidAttachmentError('refused')

    service.intake.take.side_effect = refuse
    with pytest.raises(InvalidAttachmentError):
        await service.create(body, caller, key)
    assert len(redis.writes) == 1
    lock_key, token, nx, ttl = redis.writes[0]
    assert nx
    assert ttl == 30_000
    assert redis.evaluated == [(RELEASE, (lock_key,), (token,))]
    assert isinstance(service.reserve, AsyncMock)
    service.reserve.assert_not_awaited()
    assert isinstance(service.turns, MagicMock)
    service.turns.plan.assert_not_awaited()


async def test_acceptance_replay_releases_the_conversation_lock_it_acquired() -> None:
    redis = FakeClient()
    service, caller, body = service_for(redis)
    receipt = saved_receipt()
    assert isinstance(service.reserve, AsyncMock)

    async def reserve(*args: object) -> object:
        assert len(redis.writes) == 1
        return receipt

    service.reserve.side_effect = reserve
    assert await service.create(body, caller, 'once') == (receipt, True)
    assert len(redis.writes) == 1
    lock_key, token, _, _ = redis.writes[0]
    assert redis.evaluated == [(RELEASE, (lock_key,), (token,))]
