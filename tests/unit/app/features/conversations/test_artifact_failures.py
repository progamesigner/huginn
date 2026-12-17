from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.features.conversations.repositories.delivery import DeliveryRepository
from app.features.conversations.sources.sqlalchemy import EventRecord
from app.features.notices.events import read_notice
from app.features.notices.rendering import render_notice
from tests.helpers.clock import FakeClock
from tests.unit.app.features.conversations.test_delivery_worker import claim


async def test_oversized_file_is_explained_without_enqueueing_upload() -> None:
    session = MagicMock()
    blob = uuid4()
    session.scalar = AsyncMock(return_value=blob)
    session.info = {'outbox_delivery': lambda _: True}
    source = EventRecord(
        id=uuid4(),
        conversation_id=uuid4(),
        kind='message',
        author='agent',
        agent='scout',
        occurred_at=FakeClock().now(),
        body={
            'media_kind': 'document',
            'mime': 'application/pdf',
            'size': 60 * 1024 * 1024,
            'name': 'report.pdf',
        },
    )
    repository = DeliveryRepository(session, MagicMock())
    repository._destination = AsyncMock(return_value=('tg', '42'))
    events = MagicMock()
    events.append = AsyncMock()
    with patch(
        'app.features.conversations.repositories.events.EventRepository',
        return_value=events,
    ):
        assert await repository.enqueue_event(source) == ()
    notice = events.append.call_args.args[1][0]
    rendered = render_notice(read_notice(notice.body), 'en')
    assert 'report.pdf' in rendered
    assert f'/v1/blobs/{blob}' in rendered
    assert 'too large' in rendered
    assert notice.body['non_replay'] is True
    session.add.assert_not_called()


@pytest.mark.parametrize(
    ('code', 'reason'),
    [('HTTP_400', 'refused'), ('ArtifactTooLarge', 'too large')],
)
async def test_permanent_artifact_refusal_appends_notice_in_failure_transaction(
    code: str,
    reason: str,
) -> None:
    session = MagicMock()
    blob = uuid4()
    session.scalar = AsyncMock(return_value=blob)
    session.get = AsyncMock(
        return_value=EventRecord(id=uuid4(), conversation_id=uuid4()),
    )
    session.execute = AsyncMock()
    delivery = claim().model_copy(
        update={
            'delivery': {'operation': 'artifact', 'payload': {'name': 'report.pdf'}},
        },
    )
    repository = DeliveryRepository(session, MagicMock())
    repository.for_event = AsyncMock(return_value=(delivery,))
    repository._now = AsyncMock(return_value=FakeClock().now())
    events = MagicMock()
    events.append = AsyncMock()
    with patch(
        'app.features.conversations.repositories.events.EventRepository',
        return_value=events,
    ):
        await repository._permanent(delivery.event_id, 0, code)
    notice = events.append.call_args.args[1][0]
    rendered = render_notice(read_notice(notice.body), 'en')
    assert 'report.pdf' in rendered
    assert f'/v1/blobs/{blob}' in rendered
    assert reason in rendered
    assert events.append.await_count == 1
    assert session.execute.await_count == 2
