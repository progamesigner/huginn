import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from app.contracts.messages import PushRetentionContract
from app.features.runs.supervisor import RunSupervisor
from lib.observability import Logger


async def test_existing_sweep_also_prunes_push_reservations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = Mock()
    runs.sweep = AsyncMock()
    pushes = AsyncMock(spec=PushRetentionContract)
    supervisor = RunSupervisor(
        Mock(return_value=runs),
        Mock(),
        Mock(),
        Mock(),
        Mock(),
        Mock(),
        Mock(spec=Logger),
        pushes=lambda: pushes,
    )
    monkeypatch.setattr(
        asyncio,
        'sleep',
        AsyncMock(side_effect=asyncio.CancelledError()),
    )
    with pytest.raises(asyncio.CancelledError):
        await supervisor._sweep()
    runs.sweep.assert_awaited_once()
    pushes.sweep.assert_awaited_once()
