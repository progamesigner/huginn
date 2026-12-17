import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.features.conversations.events import EventDraft
from app.features.conversations.repositories.events import EventRepository
from app.features.conversations.repositories.repository import ConversationRepository
from app.features.conversations.sources.sqlalchemy import EventConversationRecord
from app.features.runs.entities import RunScope, ScheduleSpec
from app.features.runs.repositories.schedules import ScheduleRepository
from app.features.runs.schedules import ScheduleService
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TriggerScheduleRecord
from lib.database import DatabaseContract
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.records import mapped_tables

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


async def test_dispatch_skips_busy_chat_without_reserving_its_schedule(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mapped_tables()
    engine = create_async_engine(database_url)
    clock, guid = FakeClock(), GUIDManager()
    append_locked, schedule_locked, resume_append = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    jobs = list[asyncio.Task[object]]()
    chat_id = None
    try:
        async with AsyncSession(engine) as session, session.begin():
            chat = await ConversationRepository(session, guid, clock).get_or_create(
                'schedule-race',
                str(uuid4()),
            )
            chat_id = chat.id
            conversation = await EventRepository(
                session,
                guid,
                clock,
            ).open_conversation(chat.id)
            schedule = await ScheduleRepository(session, guid).save(
                RunScope(
                    creator='agent:scout',
                    executors=None,
                    channel=chat.channel,
                    chat=chat.chat_id,
                ),
                ScheduleSpec(
                    rrule='FREQ=DAILY;COUNT=1',
                    timezone='UTC',
                    start=clock.now(),
                    prompt='hello',
                    executor='test/codex/main',
                ),
                clock.now(),
                None,
                clock.now(),
            )

        database = MagicMock(spec=DatabaseContract)

        @asynccontextmanager
        async def transaction() -> AsyncGenerator[AsyncSession]:
            async with AsyncSession(engine) as session, session.begin():
                await session.execute(text("SET LOCAL lock_timeout = '5s'"))
                yield session

        database.transaction = transaction
        config = MagicMock()
        config.section.return_value.root = {'test': object()}
        dispatch = ScheduleService(database, guid, clock, config)
        original_due = ScheduleRepository.due

        async def due(
            repository: ScheduleRepository,
            now: datetime,
            runners: Sequence[str],
        ) -> list[tuple[TriggerScheduleRecord, str, str]]:
            rows = await original_due(repository, now, runners)
            assert [row.id for row, _, _ in rows] == (
                [schedule.id] if resume_append.is_set() else []
            )
            schedule_locked.set()
            return rows

        original_validate = EventRepository._validate_parents

        async def pause_before_insert(
            repository: EventRepository,
            target: EventConversationRecord,
            events: Sequence[EventDraft],
        ) -> None:
            await original_validate(repository, target, events)
            if target.id == conversation.id:
                append_locked.set()
                await resume_append.wait()

        monkeypatch.setattr(ScheduleRepository, 'due', due)
        monkeypatch.setattr(EventRepository, '_validate_parents', pause_before_insert)

        async def append() -> None:
            async with AsyncSession(engine) as session, session.begin():
                await session.execute(text("SET LOCAL lock_timeout = '5s'"))
                await EventRepository(session, guid, clock).append(
                    conversation.id,
                    [EventDraft(author='system', trigger_schedule_id=schedule.id)],
                )

        jobs.append(asyncio.create_task(append()))
        await asyncio.wait_for(append_locked.wait(), 5)
        jobs.append(asyncio.create_task(dispatch.dispatch()))
        await asyncio.wait_for(schedule_locked.wait(), 5)
        await asyncio.wait_for(jobs[-1], 5)
        async with AsyncSession(engine) as observer, observer.begin():
            unlocked = await observer.scalar(
                select(TriggerScheduleRecord)
                .where(TriggerScheduleRecord.id == schedule.id)
                .with_for_update(key_share=True, nowait=True),
            )
            assert unlocked is not None
            assert unlocked.run_count == 0
        resume_append.set()
        await asyncio.wait_for(asyncio.gather(*jobs), 10)
        await dispatch.dispatch()
        async with AsyncSession(engine) as session:
            events = await EventRepository(session, guid, clock).read(conversation.id)
            assert len(events) == 1
            assert events[0].seq == 1
            assert events[0].trigger_schedule_id == schedule.id
            stored = await session.get(TriggerScheduleRecord, schedule.id)
            assert stored is not None
            assert stored.status == 'completed'
            assert stored.run_count == 1
            runs = list(
                await session.scalars(
                    select(AgentRunRecord).where(AgentRunRecord.chat_id == chat_id),
                ),
            )
            assert len(runs) == 1
            assert runs[0].conversation_id == conversation.id
    finally:
        resume_append.set()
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
