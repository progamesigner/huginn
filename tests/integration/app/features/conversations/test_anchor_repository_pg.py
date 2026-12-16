import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.repositories.anchors import AnchorRepository
from lib.guid import GUIDManager
from lib.temporal import ClockManager

pytestmark = pytest.mark.integration


async def test_messages_find_anchors_whose_context_contains_the_filter(
    session: AsyncSession,
) -> None:
    anchors, now = AnchorRepository(session, GUIDManager()), ClockManager().now()
    await anchors.record('bot', '7', 'm1', 'run_progress', now, context={'run': 'a'})
    await anchors.record(
        'bot',
        '7',
        'm2',
        'run_progress',
        now,
        context={'run': 'a', 'attempt': 2},
    )
    await anchors.record('bot', '7', 'm3', 'run_progress', now, context={'run': 'b'})
    await anchors.record('bot', '8', 'm4', 'run_progress', now, context={'run': 'a'})

    found = await anchors.messages('bot', '7', 'run_progress', {'run': 'a'})

    assert sorted(found) == ['m1', 'm2']
