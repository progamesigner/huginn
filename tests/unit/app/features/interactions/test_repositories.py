from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.contracts import InteractionAnchorServiceContract
from app.features.interactions.entities import InteractionResponse
from app.features.interactions.exceptions import InteractionRefusedError
from app.features.interactions.repositories import InteractionRepository
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.unit.app.features.interactions.test_tools import interaction


@pytest.mark.parametrize(
    ('status', 'reason'),
    [
        ('resolved', 'already answered'),
        ('consumed', 'already answered'),
        ('cancelled', 'cancelled'),
        ('expired', 'expired'),
        ('pending', 'expired'),
    ],
)
async def test_refusal_preserves_terminal_reason_after_deadline(
    status: str,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    session.get.return_value = None
    repository = InteractionRepository(
        session,
        GUIDManager(),
        AsyncMock(spec=InteractionAnchorServiceContract),
    )
    asked = interaction().model_copy(update={'status': status})
    monkeypatch.setattr(repository, 'get', AsyncMock(return_value=asked))
    with pytest.raises(InteractionRefusedError, match=reason):
        await repository.resolve(
            asked.id,
            uuid4(),
            InteractionResponse(index=0, value='yes', via='api'),
            FakeClock().now(),
        )
