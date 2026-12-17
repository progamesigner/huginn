from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.sources.sqlalchemy import EventRecord
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock


async def test_author_agent_does_not_become_an_explicitly_absent_resolver() -> None:
    interaction = uuid4()
    event = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='card',
        author='agent',
        occurred_at=FakeClock().now(),
        created_at=FakeClock().now(),
        interaction_id=interaction,
        legacy=False,
        agent='crew',
        body={'delivery': {'agent': None}},
    )
    session = AsyncMock()
    session.execute.return_value = [
        (
            event,
            SimpleNamespace(),
            SimpleNamespace(id=uuid4(), channel='tg', chat_id='42'),
        ),
    ]
    mappings = MagicMock()
    mappings.message_parts = AsyncMock(return_value=())
    mappings.root = AsyncMock(return_value=event)
    mappings.for_event = AsyncMock(return_value=())
    mappings.controller = AsyncMock(return_value=event)
    with patch(
        'app.features.conversations.interaction_anchors.DeliveryRepository',
        return_value=mappings,
    ):
        anchors = await InteractionAnchorService(GUIDManager(), FakeClock()).find(
            session,
            identifier=interaction,
        )
    assert len(anchors) == 1
    assert anchors[0].agent is None


@pytest.mark.parametrize('current', [True, False])
async def test_retraction_keeps_only_the_current_interactions_message_mapping(
    current: bool,
) -> None:
    interaction = uuid4()
    root = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        seq=1,
        kind='message',
        author='service',
        api_key='key',
        occurred_at=FakeClock().now(),
        created_at=FakeClock().now(),
        legacy=False,
        body={},
    )
    card = EventRecord(
        id=uuid4(),
        conversation_id=root.conversation_id,
        target_id=root.id,
        seq=2,
        kind='card',
        author='service',
        api_key='key',
        interaction_id=interaction,
        occurred_at=FakeClock().now(),
        created_at=FakeClock().now(),
        legacy=False,
        body={},
    )
    session = AsyncMock()
    session.execute.return_value = [
        (
            card,
            SimpleNamespace(),
            SimpleNamespace(id=uuid4(), channel='tg', chat_id='42'),
        ),
    ]
    mappings = MagicMock()
    mappings.message_parts = AsyncMock(return_value=())
    mappings.root = AsyncMock(return_value=root)
    mappings.for_event = AsyncMock(
        return_value=(
            SimpleNamespace(status='sent', external_message_id='42', delivery={}),
        ),
    )
    mappings.controller = AsyncMock(
        return_value=SimpleNamespace(
            interaction_id=interaction if current else uuid4(),
        ),
    )
    with patch(
        'app.features.conversations.interaction_anchors.DeliveryRepository',
        return_value=mappings,
    ):
        anchors = await InteractionAnchorService(GUIDManager(), FakeClock()).find(
            session,
            identifier=interaction,
        )
    assert len(anchors) == 1
    assert anchors[0].id == card.id
    assert anchors[0].external_message_id == (
        '42' if current else f'interaction:{interaction}'
    )
    if current:
        mappings.for_event.assert_awaited_once_with(root.id)
    else:
        mappings.for_event.assert_not_awaited()
