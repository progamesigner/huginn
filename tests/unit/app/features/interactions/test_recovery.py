from unittest.mock import AsyncMock, MagicMock

import pytest

from app.features.interactions.repositories import InteractionRepository
from tests.unit.app.features.interactions.test_services import service
from tests.unit.app.features.interactions.test_tools import interaction


async def test_sweep_only_closes_expired_buttons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = service()
    database = MagicMock()
    instance.database = lambda: database
    expired = interaction().model_copy(update={'status': 'expired'})
    expire = AsyncMock(return_value=(expired,))
    monkeypatch.setattr(InteractionRepository, 'expire', expire)
    lock = AsyncMock()
    monkeypatch.setattr(instance, 'lock', lock)
    await instance.sweep()
    expire.assert_awaited_once_with(instance.clock.now())
    lock.assert_awaited_once_with(expired, '', label_code='label.expired')
    database.session.assert_not_called()
