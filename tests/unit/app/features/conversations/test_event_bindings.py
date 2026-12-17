from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.events import EventDraft
from app.features.conversations.repositories.events import EventRepository
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock


@pytest.mark.parametrize('ended', [False, True])
@pytest.mark.parametrize('parent', ['agent_run_id', 'interaction_id'])
@pytest.mark.parametrize('binding', [None, 'different'])
async def test_append_rejects_unbound_or_wrong_segment_parents_before_writing(
    ended: bool,
    parent: str,
    binding: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = AsyncMock(spec=AsyncSession)
    clock = FakeClock()
    conversation = SimpleNamespace(
        id=uuid4(),
        chat_id=uuid4(),
        ended_at=clock.now() if ended else None,
    )
    session.scalar.return_value = None if binding is None else uuid4()
    repository = EventRepository(session, GUIDManager(), clock)
    monkeypatch.setattr(
        repository,
        '_lock_conversation',
        AsyncMock(return_value=conversation),
    )
    monkeypatch.setattr(repository, '_replay', AsyncMock(return_value=None))
    draft = EventDraft.model_validate({'author': 'system', parent: uuid4()})
    with pytest.raises(ValueError, match='same conversation'):
        await repository.append(conversation.id, [draft])
    session.begin_nested.assert_not_called()


async def test_generic_system_revision_never_adds_an_api_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = EventRepository(
        AsyncMock(spec=AsyncSession),
        GUIDManager(),
        FakeClock(),
    )
    monkeypatch.setattr(repository, '_lock_conversation', AsyncMock())
    replay = AsyncMock(return_value=[])
    monkeypatch.setattr(repository, '_replay', replay)
    await repository.append(
        uuid4(),
        [
            EventDraft(
                kind='revision',
                author='system',
                target_id=uuid4(),
                body={'actions_only': True},
            ),
        ],
    )
    assert 'owner' not in replay.call_args.args[1][0].body
