from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.interaction_anchors import InteractionAnchorService
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock


async def test_detaching_does_not_rewrite_persisted_event_mappings() -> None:
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    await InteractionAnchorService(GUIDManager(), FakeClock()).detach(
        session,
        uuid4(),
        preserve_reply=True,
    )
    session.execute.assert_not_awaited()
    session.scalar.assert_not_awaited()
    session.add.assert_not_called()
