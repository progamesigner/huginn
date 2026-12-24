from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from app.contracts.channels import MessageOptions
from app.contracts.runs import RunClaim
from app.features.triggers.repositories.deliveries import ClaimedDelivery
from app.features.triggers.services import TriggerWorker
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
        failures=0,
    )
    database = MagicMock()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[MagicMock]:
        yield MagicMock(connection=AsyncMock())

    database.transaction = transaction
    repository = AsyncMock()
    repository.claim_due.return_value = claimed
    notifier = AsyncMock()
    notifier.notify.return_value = None
    worker = TriggerWorker(
        lambda: True,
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
        assert await worker.process()
    notifier.notify.assert_awaited_once_with(
        'tg',
        '42',
        'Reviewed',
        options=MessageOptions(urgency='normal'),
        event_id=None,
    )
    repository.mark_notified.assert_awaited_once_with(
        claimed.claim,
        worker.clock.now(),
        None,
    )
    repository.record_failure.assert_not_awaited()
