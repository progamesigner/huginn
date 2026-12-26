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
from tests.helpers.http_api import api_key, make_config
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        'app.features.messages.events.topic_busy',
        AsyncMock(return_value=True),
    )
    redis = FakeClient()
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
async def test_refused_intake_never_locks_or_starts_a_transaction(
    key: str | None,
) -> None:
    redis = FakeClient()
    service, caller, body = service_for(redis)
    assert isinstance(service.intake, MagicMock)

    async def refuse(*args: object) -> InvalidAttachmentError:
        assert not redis.writes
        assert isinstance(service.database, MagicMock)
        service.database.transaction.assert_not_called()
        return InvalidAttachmentError('refused')

    service.intake.take.side_effect = refuse
    with pytest.raises(InvalidAttachmentError):
        await service.create(body, caller, key)
    assert not redis.writes
    assert isinstance(service.reserve, AsyncMock)
    service.reserve.assert_not_awaited()
    assert isinstance(service.turns, MagicMock)
    service.turns.plan.assert_not_awaited()


async def test_acceptance_replay_needs_no_redis_lock() -> None:
    redis = FakeClient()
    service, caller, body = service_for(redis)
    receipt = saved_receipt()
    assert isinstance(service.reserve, AsyncMock)

    async def reserve(*args: object) -> object:
        assert not redis.writes
        return receipt

    service.reserve.side_effect = reserve
    assert await service.create(body, caller, 'once') == (receipt, True)
    assert not redis.writes
