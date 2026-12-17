import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.contracts.channels import ChannelNotifierContract, MessageOptions
from app.features.conversations.events import EventDraft
from app.features.conversations.interaction_anchors import InteractionAnchorService
from app.features.conversations.repositories.events import EventRepository
from app.features.interactions.entities import Interaction, InteractionSpec
from app.features.interactions.repositories import InteractionRepository
from app.features.interactions.services import InteractionService
from app.features.interactions.sources.sqlalchemy import InteractionRecord
from lib.database import DatabaseContract
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.logging import make_logger
from tests.helpers.records import mapped_tables

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


@pytest.mark.parametrize('ended', [False, True])
async def test_replace_message_and_append_follow_one_lock_order(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    ended: bool,
) -> None:
    mapped_tables()
    engine = create_async_engine(database_url)
    clock, guid = FakeClock(), GUIDManager()
    anchors = InteractionAnchorService(guid, clock)
    database = MagicMock(spec=DatabaseContract)

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[AsyncSession]:
        async with AsyncSession(engine) as session, session.begin():
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
            yield session

    database.transaction = transaction
    notifier = AsyncMock(spec=ChannelNotifierContract)
    service = InteractionService(
        lambda: database,
        guid,
        clock,
        lambda: notifier,
        anchors=anchors,
        logger=make_logger(),
    )
    old_locked, resume_replace, append_started = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    jobs = list[asyncio.Task[object]]()
    chat_id = None
    try:
        async with transaction() as session:
            repository = InteractionRepository(session, guid, anchors)
            previous, _ = await repository.create(
                'event-race',
                str(uuid4()),
                InteractionSpec(kind='ask_user', prompt='Old?'),
                clock.now(),
                clock.now(),
            )
            previous = await repository.delivered(previous.id, 'external:42')
            chat_id = previous.chat_id
            assert chat_id is not None
            conversation_id = previous.conversation_id
            assert conversation_id is not None
            if ended:
                events = EventRepository(session, guid, clock)
                await events.end_conversation(conversation_id)
                await events.open_conversation(chat_id)
        original_get = InteractionRepository.get

        async def pause_after_interaction_lock(
            repository: InteractionRepository,
            identifier: UUID,
            *,
            for_update: bool = False,
        ) -> Interaction:
            item = await original_get(repository, identifier, for_update=for_update)
            if for_update and identifier == previous.id:
                old_locked.set()
                await resume_replace.wait()
            return item

        monkeypatch.setattr(InteractionRepository, 'get', pause_after_interaction_lock)
        replace = asyncio.create_task(
            service.replace_message(
                previous.channel,
                previous.chat,
                'external:42',
                previous.id,
                InteractionSpec(kind='ask_user', prompt='New?'),
                'New?',
                MessageOptions(),
            ),
        )
        jobs.append(replace)
        await asyncio.wait_for(old_locked.wait(), 5)
        append_pid = None

        async def append() -> None:
            nonlocal append_pid
            async with transaction() as session:
                append_pid = await session.scalar(text('SELECT pg_backend_pid()'))
                append_started.set()
                await EventRepository(session, guid, clock).append(
                    conversation_id,
                    [EventDraft(author='system', interaction_id=previous.id)],
                )

        writer = asyncio.create_task(append())
        jobs.append(writer)
        await asyncio.wait_for(append_started.wait(), 5)
        async with engine.connect() as observer, asyncio.timeout(5):
            while not await observer.scalar(
                text('SELECT cardinality(pg_blocking_pids(:pid)) > 0'),
                {'pid': append_pid},
            ):
                pass
        resume_replace.set()
        await asyncio.wait_for(asyncio.gather(*jobs), 10)
        replacement = replace.result()
        assert replacement is not None
        assert replacement.id != previous.id
        notifier.edit.assert_awaited_once()
        async with AsyncSession(engine) as session:
            old = await session.get(InteractionRecord, previous.id)
            assert old is not None
            assert old.status == 'cancelled'
            events = await EventRepository(session, guid, clock).read(conversation_id)
            assert len(events) == (4 if ended else 5)
            assert [event.seq for event in events] == list(range(1, len(events) + 1))
            appended = [event for event in events if event.kind == 'message']
            assert len(appended) == 1
            assert appended[0].interaction_id == previous.id
            assert appended[0].seq == len(events)
            assert events[0].kind == 'card'
            assert events[0].interaction_id == previous.id
    finally:
        resume_replace.set()
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        async with engine.begin() as connection:
            await connection.execute(
                text('DELETE FROM chat WHERE id = :id'),
                {'id': chat_id},
            )
            await connection.execute(
                text('UPDATE conversation_event_store_meta SET dirty = false'),
            )
        await engine.dispose()
