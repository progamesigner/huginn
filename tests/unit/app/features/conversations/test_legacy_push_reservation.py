from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.features.messages.exceptions import IdempotencyFailedError
from app.features.messages.repositories import PushRepository
from tests.helpers.clock import FakeClock


async def test_failed_migrated_reservation_reports_failure_instead_of_pending_forever() -> (
    None
):
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    result = MagicMock()
    result.one_or_none.return_value = SimpleNamespace(
        request_hash='hash',
        status='failed',
        receipt=None,
    )
    session.scalars = AsyncMock(return_value=result)
    with pytest.raises(IdempotencyFailedError, match='previous delivery failed'):
        await PushRepository(session).reserve(
            uuid4(),
            'key',
            'old-key',
            'hash',
            FakeClock().now(),
        )
