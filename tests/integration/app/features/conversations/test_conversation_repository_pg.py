from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy import table as sql_table
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.blobs.repositories import BlobRepository
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories import ConversationRepository
from app.features.conversations.sources.sqlalchemy import (
    EventRecord,
)
from lib.guid import GUIDManager
from lib.temporal import ClockManager

pytestmark = pytest.mark.integration


def repository(session: AsyncSession) -> ConversationRepository:
    return ConversationRepository(session, GUIDManager(), ClockManager())


async def test_event_history_cutoff_summary_and_reset(session: AsyncSession) -> None:
    repo = repository(session)
    chat = await repo.get_or_create('telegram', 'history')
    before = {
        table.name: await session.scalar(select(func.count()).select_from(table))
        for table in (
            sql_table('legacy_conversation_turn'),
            sql_table('legacy_conversation_part'),
        )
    }
    assert (await repo.get_or_create('telegram', 'history')).id == chat.id
    assert chat.event_conversation_id is not None
    rows = await repo.events.append(
        chat.event_conversation_id,
        [
            EventDraft(author='user', actor_external_id='42', body={'text': 'old'}),
            EventDraft(author='agent', agent='scout', body={'text': 'answer'}),
            EventDraft(author='user', actor_external_id='42', body={'text': 'recent'}),
        ],
    )
    snapshot = chat.model_copy(update={'cutoff_seq': 3})
    assert [turn.id for turn in await repo.load_turns_since_summary(snapshot)] == [
        item.id for item in rows[:2]
    ]
    folded = await repo.load_turns_since_summary(snapshot)
    compacted = await repo.append_summary(
        chat,
        {'summary': 'old conversation'},
        folded,
        chat.compact_version,
    )
    assert compacted is not None
    assert [turn.id for turn in await repo.load_turns_since_summary(compacted)] == [
        rows[2].id,
    ]
    assert await repo.load_current_summary(snapshot) is None
    assert await repo.load_current_summary(compacted) == {'summary': 'old conversation'}
    assert (
        await repo.append_summary(
            chat,
            {'summary': 'stale'},
            folded,
            chat.compact_version,
        )
        is None
    )
    reset = await repo.reset(compacted, compacted.compact_version)
    assert reset is not None
    assert reset.event_conversation_id != chat.event_conversation_id
    assert await repo.load_turns_since_summary(reset) == ()
    assert await repo.load_current_summary(reset) is None
    assert await repo.reset(compacted, compacted.compact_version) is None
    for table in (
        sql_table('legacy_conversation_turn'),
        sql_table('legacy_conversation_part'),
    ):
        assert (
            await session.scalar(select(func.count()).select_from(table))
            == before[table.name]
        )


async def test_routing_uses_user_boundaries_and_excludes_current_input(
    session: AsyncSession,
) -> None:
    repo = repository(session)
    chat = await repo.get_or_create('routing-export', '1')
    assert chat.event_conversation_id is not None
    rows = await repo.events.append(
        chat.event_conversation_id,
        [
            EventDraft(author='user', actor_external_id='1', body={'text': 'one'}),
            EventDraft(author='agent', agent='scout', body={'text': 'first answer'}),
            EventDraft(author='user', actor_external_id='1', body={'text': 'two'}),
            EventDraft(author='agent', agent='sage', body={'text': 'second answer'}),
        ],
    )
    turns = await repo.load_routing_turns(chat.model_copy(update={'cutoff_seq': 3}), 2)
    assert len(turns) == 1
    assert turns[0].agent == 'scout'
    assert await repo.latest_agent(chat) == 'sage'
    samples = [
        sample
        async for sample in repo.routing_samples(
            'routing-export',
            datetime(2000, 1, 1, tzinfo=UTC),
            1,
        )
    ]
    assert [turn.id for turn, _ in samples] == [rows[0].id, rows[2].id]
    assert [len(prior) for _, prior in samples] == [0, 1]


async def test_blob_references_include_ended_segments_but_documents_do_not(
    session: AsyncSession,
) -> None:
    repo = repository(session)
    chat = await repo.get_or_create('telegram', 'docs')
    blob = await BlobRepository(session, GUIDManager(), ClockManager()).store(
        'text/markdown',
        b'text',
        kind='document',
    )
    assert chat.event_conversation_id is not None
    await repo.events.append(
        chat.event_conversation_id,
        [
            EventDraft(
                author='user',
                actor_external_id='42',
                body={
                    'media_kind': 'document',
                    'attachments': [{'purpose': 'extracted', 'position': 0}],
                },
                blob_ids=(blob.id,),
            ),
        ],
    )
    assert await repo.load_document_blob_ids(chat) == {str(blob.id)}
    reset = await repo.reset(chat, chat.compact_version)
    assert reset is not None
    assert await repo.load_document_blob_ids(reset) == frozenset()
    assert await repo.referenced([blob.id]) == {blob.id}


async def test_legacy_summary_without_coverage_is_not_a_cursor(
    session: AsyncSession,
) -> None:
    repo = repository(session)
    chat = await repo.get_or_create('telegram', 'legacy-summary')
    assert chat.event_conversation_id is not None
    await repo.events.append(
        chat.event_conversation_id,
        [
            EventDraft(author='user', actor_external_id='42', body={'text': 'old'}),
            EventDraft(
                author='system',
                kind='summary',
                body={'summary': 'unknown coverage'},
            ),
        ],
    )
    assert await repo.load_current_summary(chat) is None
    assert len(await repo.load_turns_since_summary(chat)) == 1
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(EventRecord.conversation_id == chat.event_conversation_id),
        )
        == 2
    )


async def test_worker_card_answers_are_stored_without_entering_chat_replay(
    session: AsyncSession,
) -> None:
    from uuid import uuid4

    from app.features.interactions.sources.sqlalchemy import InteractionRecord

    repo = repository(session)
    chat = await repo.get_or_create('telegram', 'worker-input')
    identifier = uuid4()
    now = ClockManager().now()
    session.add(
        InteractionRecord(
            id=identifier,
            chat_id=chat.id,
            conversation_id=chat.event_conversation_id,
            kind='ask_user',
            prompt='worker question',
            options={'worker_attempt': 1},
            expires_at=now,
            created_at=now,
            updated_at=now,
        ),
    )
    await session.flush()
    assert chat.event_conversation_id is not None
    await repo.events.append(
        chat.event_conversation_id,
        [
            EventDraft(
                kind='answer',
                author='user',
                actor_external_id='42',
                interaction_id=identifier,
                body={'text': 'worker reply'},
            ),
        ],
    )
    assert await repo.load_turns_since_summary(chat) == ()
    assert await repo.load_routing_turns(chat, 10) == ()
    assert (
        await session.scalar(
            select(func.count())
            .select_from(EventRecord)
            .where(EventRecord.conversation_id == chat.event_conversation_id),
        )
        == 1
    )
