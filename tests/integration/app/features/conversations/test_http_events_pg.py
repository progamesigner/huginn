from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.auth import ApiClient
from app.core.config.registry import HuginnConfig
from app.features.conversations.events import EventDraft
from app.features.conversations.exceptions import ConversationNotFoundError
from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.repositories.events import EventRepository
from app.features.interactions.entities import InteractionSpec
from app.features.interactions.repositories import InteractionRepository
from app.features.interactions.sources.sqlalchemy import InteractionRecord
from app.features.messages.conversation_http import ConversationHTTP
from lib.guid import GUIDManager
from lib.temporal import ClockManager
from tests.helpers.records import mapped_tables

pytestmark = pytest.mark.integration


def service(session: AsyncSession, user: str | None = None) -> ConversationHTTP:
    mapped_tables()
    guid, clock = GUIDManager(), ClockManager()
    client = ApiClient(
        key='http-test-' + str(session.info.setdefault('http-key', uuid4())),
        agents=frozenset({'scout'}),
        asserted_user=user,
    )
    return ConversationHTTP(
        session,
        guid,
        clock,
        HuginnConfig(sections={}),
        client,
        InteractionAnchorService(guid, clock),
    )


async def test_segments_page_empty_and_closed_with_scope_bound_cursors(
    session: AsyncSession,
) -> None:
    http = service(session)
    first = await http.create('http', 'thread', '')
    second = await http.create('http', 'thread', '')
    assert first.id != second.id
    assert (await http.get(first.id)).ended_at is not None
    page = await http.listing(None, None, 1, None)
    assert [item.id for item in page.data] == [second.id]
    assert page.next_cursor is not None
    older = await http.listing(None, None, 1, page.next_cursor)
    assert [item.id for item in older.data] == [first.id]
    assert older.next_cursor is None
    assert (await http.close(second.id)).ended_at == (
        await http.close(second.id)
    ).ended_at
    outsider = service(session, 'another-user')
    with pytest.raises(ConversationNotFoundError):
        await outsider.get(first.id)
    assert (await outsider.listing(None, None, 20, None)).data == []


async def test_event_seq_paging_and_closed_target_mutation(
    session: AsyncSession,
) -> None:
    http = service(session)
    segment = await http.create('http', 'events', '')
    repository = EventRepository(session, http.guid, http.clock)
    events = await repository.append(
        segment.id,
        [
            EventDraft(
                author='user',
                actor_external_id='alice',
                body={'text': 'hello'},
            ),
            EventDraft(
                author='service',
                api_key=http.client.key,
                body={'text': 'secret', 'sensitive': True},
            ),
        ],
    )
    page = await http.events(segment.id, 1)
    assert [item.seq for item in page.data] == [1]
    assert page.next_cursor is not None
    next_page = await http.events(segment.id, 1, page.next_cursor)
    assert next_page.data[0].content == {'sensitive': True}
    assert next_page.next_cursor is None
    await http.close(segment.id)
    revision = (
        await repository.append(
            segment.id,
            [
                EventDraft(
                    kind='revision',
                    author='service',
                    api_key=http.client.key,
                    target_id=events[1].id,
                    body={'text': 'changed'},
                ),
            ],
        )
    )[0]
    assert [item.seq for item in (await http.events(segment.id, 20, after=2)).data] == [
        revision.seq,
    ]
    assert (await http.events(segment.id, 20, after=2)).data[0].content == {
        'sensitive': True,
    }
    assert (await http.events(segment.id, 20, after=revision.seq)).data == []


async def test_rotation_cancels_pending_cards_in_closed_segment(
    session: AsyncSession,
) -> None:
    http = service(session)
    segment = await http.create('http', 'cards', '')
    repository = InteractionRepository(session, http.guid, http.anchors)
    target = http.target('http', 'cards')
    card, _ = await repository.create(
        target.channel,
        'cards',
        InteractionSpec(
            kind='ask_user',
            prompt='Question?',
            agent='scout',
            api_key=http.client.key,
        ),
        http.clock.now(),
        http.clock.now() + timedelta(hours=1),
    )
    assert card.conversation_id == segment.id
    next_segment = await http.create('http', 'cards', '')
    status = await session.scalar(
        select(InteractionRecord.status).where(InteractionRecord.id == card.id),
    )
    assert status == 'cancelled'
    assert next_segment.id != segment.id
    assert (await http.get(segment.id)).ended_at is not None


async def test_retraction_hides_segment_preview(session: AsyncSession) -> None:
    http = service(session)
    segment = await http.create('http', 'preview', '')
    repository = EventRepository(session, http.guid, http.clock)
    message = (
        await repository.append(
            segment.id,
            [
                EventDraft(
                    author='service',
                    api_key=http.client.key,
                    body={'text': 'visible'},
                ),
            ],
        )
    )[0]
    assert (await http.get(segment.id)).preview == 'visible'
    await repository.append(
        segment.id,
        [
            EventDraft(
                kind='retraction',
                author='service',
                api_key=http.client.key,
                target_id=message.id,
            ),
        ],
    )
    assert (await http.get(segment.id)).preview is None
