from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from app.contracts.channels import MessageOptions
from app.contracts.runs import QueuedTurn, RunClaim
from app.features.triggers.repositories.deliveries import ClaimedDelivery
from app.features.triggers.services import TriggerTurns
from tests.helpers.clock import FakeClock


async def test_trigger_fallback_answer_notifies_at_normal_urgency() -> None:
    claimed = ClaimedDelivery(
        claim=RunClaim(run=uuid4(), number=2),
        trigger_name='github',
        delivery=uuid4(),
        agent='scout',
        channel='tg',
        chat='42',
        session_mode='new',
        prompt='Review',
        answer='Reviewed',
        event_id=uuid4(),
    )
    database = MagicMock()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[MagicMock]:
        yield MagicMock(connection=AsyncMock())

    database.session = transaction
    repository = AsyncMock()
    repository.delivery.return_value = claimed
    notifier = AsyncMock()
    notifier.notify.return_value = None
    worker = TriggerTurns(
        lambda: database,
        MagicMock(),
        lambda: notifier,
        MagicMock(),
        FakeClock(),
        MagicMock(),
    )
    with patch(
        'app.features.triggers.services.DeliveryRepository',
        return_value=repository,
    ):
        await worker.answer(
            QueuedTurn(claimed.claim, 'trigger:', '', None, True, 1, saved='Reviewed'),
        )
    notifier.notify.assert_awaited_once_with(
        'tg',
        '42',
        'Reviewed',
        options=MessageOptions(urgency='normal'),
        event_id=claimed.event_id,
    )
    repository.record_answer.assert_not_awaited()


def test_database_webhooks_can_run_without_named_yaml_triggers() -> None:
    from app.core.config.registry import HuginnConfig
    from app.features.triggers.providers import trigger_source

    container = MagicMock()
    container.resolve.side_effect = lambda key: (
        HuginnConfig(sections={}) if key is HuginnConfig else MagicMock()
    )
    assert trigger_source(container).enabled()


async def test_shared_delivery_waits_for_redis_before_calling_the_model() -> None:
    from redis.exceptions import ConnectionError as RedisUnavailable

    from lib.redis import RedisLock
    from tests.helpers.redis import FakeClient, make_redis

    claimed = ClaimedDelivery(
        claim=RunClaim(run=uuid4(), number=2),
        trigger_name='build',
        delivery=uuid4(),
        agent='scout',
        channel='tg',
        chat='42',
        session_mode='shared',
        prompt='Review',
        answer=None,
    )
    turns = AsyncMock()
    handler = TriggerTurns(
        MagicMock(),
        lambda: turns,
        MagicMock(),
        MagicMock(),
        FakeClock(),
        MagicMock(),
        redis=lambda: make_redis(FakeClient()),
    )
    with (
        patch.object(
            RedisLock,
            'acquire',
            side_effect=[RedisUnavailable(), False, True],
        ) as acquire,
        patch('app.features.triggers.services._LOCK_WAIT_INTERVAL', 0),
    ):
        await handler._answer(claimed)
    assert acquire.await_count == 3
    turns.handle.assert_awaited_once()
