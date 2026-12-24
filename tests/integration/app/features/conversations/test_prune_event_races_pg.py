import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.contracts.runs import RunOrigin
from app.features.blobs.contracts import BlobReferenceSource
from app.features.blobs.repositories import BlobRepository
from app.features.blobs.sources.sqlalchemy import BlobRecord
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories.events import EventRepository
from app.features.conversations.repositories.repository import ConversationRepository
from app.features.runs.repositories.repository import RunRepository
from app.features.runs.sources.sqlalchemy import AgentRunRecord
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock
from tests.helpers.records import mapped_tables

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


async def test_prune_skips_run_held_by_event_fk_without_waiting(
    database_url: str,
) -> None:
    mapped_tables()
    engine = create_async_engine(database_url)
    clock, guid = FakeClock(), GUIDManager()
    chat_id = None
    try:
        async with AsyncSession(engine) as session, session.begin():
            origin = RunOrigin(
                agent='scout',
                actor='test',
                channel='prune-race',
                chat=str(uuid4()),
            )
            runs = RunRepository(session, guid)
            old = clock.now() - timedelta(days=8)
            run = await runs.start_local(
                origin,
                'old',
                creator='chat:prune-race',
                timeout_s=60,
                lease=timedelta(seconds=30),
                clock=FakeClock(old),
            )
            await runs.finish_local(run, 'succeeded', None, old)
            stored = await session.get(AgentRunRecord, run.run)
            assert stored is not None
            chat_id = stored.chat_id
            conversation_id = stored.conversation_id
            assert conversation_id is not None
        async with AsyncSession(engine) as holder, holder.begin():
            await EventRepository(holder, guid, clock).append(
                conversation_id,
                [EventDraft(author='system', agent_run_id=run.run)],
            )
            async with AsyncSession(engine) as pruner, pruner.begin():
                await pruner.execute(text("SET LOCAL lock_timeout = '250ms'"))
                await asyncio.wait_for(
                    RunRepository(pruner, guid)._prune(clock.now()),
                    5,
                )
                assert (
                    await pruner.scalar(
                        select(AgentRunRecord.id).where(AgentRunRecord.id == run.run),
                    )
                    == run.run
                )
        async with AsyncSession(engine) as pruner, pruner.begin():
            await RunRepository(pruner, guid)._prune(clock.now())
            assert (
                await pruner.scalar(
                    select(AgentRunRecord.id).where(AgentRunRecord.id == run.run),
                )
                is None
            )
            events = await EventRepository(pruner, guid, clock).read(conversation_id)
            assert len(events) == 1
            assert events[0].agent_run_id is None
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text('DELETE FROM chat WHERE id = :id'),
                {'id': chat_id},
            )
            await connection.execute(
                text('UPDATE conversation_event_store_meta SET dirty = false'),
            )
        await engine.dispose()


async def test_live_blob_prune_skips_event_fk_but_dry_run_stays_read_only(
    database_url: str,
) -> None:
    mapped_tables()
    engine = create_async_engine(database_url)
    clock, guid = FakeClock(), GUIDManager()
    chat_id, blob_id = None, None
    try:
        async with AsyncSession(engine) as session, session.begin():
            chat = await ConversationRepository(session, guid, clock).get_or_create(
                'blob-prune-race',
                str(uuid4()),
            )
            chat_id = chat.id
            conversation = await EventRepository(
                session,
                guid,
                clock,
            ).open_conversation(chat.id)
            blob = await BlobRepository(session, guid, clock).store(
                'text/plain',
                str(uuid4()).encode(),
                kind='document',
                ttl=-timedelta(seconds=1),
            )
            blob_id = blob.id
        reference = AsyncMock(spec=BlobReferenceSource)
        reference.referenced.return_value = frozenset()
        async with AsyncSession(engine) as holder, holder.begin():
            await EventRepository(holder, guid, clock).append(
                conversation.id,
                [EventDraft(author='system', blob_ids=(blob.id,))],
            )
            async with AsyncSession(engine) as pruner, pruner.begin():
                await pruner.execute(text("SET LOCAL lock_timeout = '250ms'"))
                blobs = BlobRepository(pruner, guid, clock)
                assert await blobs.prune(clock.now(), [reference], dry_run=True) == 1
                assert (
                    await asyncio.wait_for(blobs.prune(clock.now(), [reference]), 5)
                    == 0
                )
                assert (
                    await pruner.scalar(
                        select(BlobRecord.id).where(BlobRecord.id == blob.id),
                    )
                    == blob.id
                )
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                text('DELETE FROM chat WHERE id = :id'),
                {'id': chat_id},
            )
            await connection.execute(
                text('DELETE FROM blob WHERE id = :id'),
                {'id': blob_id},
            )
            await connection.execute(
                text('UPDATE conversation_event_store_meta SET dirty = false'),
            )
        await engine.dispose()
