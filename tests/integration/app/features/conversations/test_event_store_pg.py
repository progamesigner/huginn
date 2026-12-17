import asyncio
import random
from datetime import UTC, datetime
from typing import override
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, false, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.records import AppRecord
from app.features.conversations.events import EventDraft
from app.features.conversations.repositories.events import EventRepository
from app.features.conversations.repositories.repository import ConversationRepository
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventRecord,
)
from lib.guid import GUIDContract, GUIDManager
from lib.temporal import ClockManager
from tests.helpers.records import mapped_tables

pytestmark = pytest.mark.integration


class DescendingGUID(GUIDContract):
    def __init__(self) -> None:
        self.value = 1 << 120

    @override
    def generate(self) -> UUID:
        self.value -= 1
        return UUID(int=self.value)


def _events(session: AsyncSession) -> EventRepository:
    return EventRepository(session, GUIDManager(), ClockManager())


async def _chat(session: AsyncSession) -> UUID:
    mapped_tables()
    chat = await ConversationRepository(
        session,
        GUIDManager(),
        ClockManager(),
    ).get_or_create('event-test', str(uuid4()))
    return chat.id


async def test_event_lifecycle_and_idempotent_batches(session: AsyncSession) -> None:
    repository = _events(session)
    chat_id = await _chat(session)
    conversation = await repository.open_conversation(chat_id)
    assert (await repository.open_conversation(chat_id)).id == conversation.id
    drafts = [
        EventDraft(author='service', api_key='weather', idempotency_key='batch'),
        EventDraft(author='system', body={'text': 'done'}),
    ]
    first = await repository.append(conversation.id, drafts)
    again = await repository.append(conversation.id, drafts)
    assert [e.id for e in first] == [e.id for e in again]
    assert [e.seq for e in first] == [1, 2]
    with pytest.raises(ValueError, match='Idempotency conflict'):
        await repository.append(conversation.id, drafts[:1])
    assert [e.seq for e in await repository.read(conversation.id, 1)] == [2]
    await repository.end_conversation(conversation.id)
    with pytest.raises(ValueError, match='existing work'):
        await repository.append(
            conversation.id,
            [EventDraft(author='user', actor_external_id='42')],
        )
    replacement = await repository.open_conversation(chat_id)
    assert replacement.id != conversation.id
    await repository.end_conversation(conversation.id)
    assert (await repository.open_conversation(chat_id)).id == replacement.id


async def test_failed_append_rolls_back_counter_and_same_conversation_fk(
    session: AsyncSession,
) -> None:
    repository = _events(session)
    chat_id = await _chat(session)
    first = await repository.open_conversation(chat_id)
    other = await repository.open_conversation(chat_id, 'topic')
    target = (await repository.append(other.id, [EventDraft(author='system')]))[0]
    with pytest.raises(IntegrityError):
        await repository.append(
            first.id,
            [EventDraft(author='system', kind='reaction', target_id=target.id)],
        )
    event = (await repository.append(first.id, [EventDraft(author='system')]))[0]
    assert event.seq == 1


async def test_ended_late_interaction_requires_exact_conversation(
    session: AsyncSession,
) -> None:
    repository = _events(session)
    chat_id = await _chat(session)
    other_chat = await _chat(session)
    conversation = await repository.open_conversation(chat_id)
    await repository.end_conversation(conversation.id)
    interaction = uuid4()
    await session.execute(
        text(
            "INSERT INTO interaction (id, chat_id, conversation_id, kind, prompt, expires_at, created_at, updated_at) VALUES (:id, :chat, :conversation, 'ask_user', 'hello', now() + interval '1 day', now(), now())",
        ),
        {'id': interaction, 'chat': chat_id, 'conversation': conversation.id},
    )
    events = await repository.append(
        conversation.id,
        [
            EventDraft(
                author='user',
                actor_external_id='42',
                kind='answer',
                interaction_id=interaction,
            ),
        ],
    )
    assert events[0].seq == 1
    other = await repository.open_conversation(other_chat)
    await repository.end_conversation(other.id)
    with pytest.raises(ValueError, match='same conversation'):
        await repository.append(
            other.id,
            [EventDraft(author='system', interaction_id=interaction)],
        )
    with pytest.raises(ValueError, match='existing work'):
        await repository.append(
            conversation.id,
            [
                EventDraft(author='system', interaction_id=interaction),
                EventDraft(author='system'),
            ],
        )
    assert len(await repository.read(conversation.id)) == 1


@pytest.mark.parametrize(
    'values',
    [
        {'kind': 'message', 'author': 'user'},
        {'kind': 'message', 'author': 'agent'},
        {'kind': 'message', 'author': 'service'},
        {'kind': 'reaction', 'author': 'system'},
        {'kind': 'unknown', 'author': 'system'},
        {'kind': 'message', 'author': 'system', 'agent': 'scout'},
    ],
)
async def test_database_checks_author_and_kind(
    session: AsyncSession,
    values: dict[str, str],
) -> None:
    conversation = await _events(session).open_conversation(await _chat(session))
    statement = insert(EventRecord).values(
        id=uuid4(),
        conversation_id=conversation.id,
        seq=1,
        body={},
        **values,
    )
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(statement)


async def test_chat_deletion_cascades_without_blocking_trigger(
    session: AsyncSession,
) -> None:
    chat_id = await _chat(session)
    repository = _events(session)
    conversation = await repository.open_conversation(chat_id)
    target = (await repository.append(conversation.id, [EventDraft(author='system')]))[
        0
    ]
    await repository.append(
        conversation.id,
        [EventDraft(author='system', kind='reaction', target_id=target.id)],
    )
    await session.execute(
        delete(ConversationRecord).where(ConversationRecord.id == chat_id),
    )
    assert (
        await session.scalar(
            select(EventRecord.id).where(
                EventRecord.conversation_id == conversation.id,
            ),
        )
        is None
    )


@pytest.mark.usefixtures('_migrated')
@pytest.mark.parametrize('seed', [13, 42, 97])
async def test_concurrent_appends_have_contiguous_commit_order(
    database_url: str,
    seed: int,
) -> None:
    engine = create_async_engine(database_url)
    chat_id = None
    try:
        async with AsyncSession(engine) as session, session.begin():
            chat_id = await _chat(session)
            conversation = await _events(session).open_conversation(chat_id)
        rng = random.SystemRandom()
        sizes = [rng.randint(1, 5) for _ in range(seed % 12 + 8)]
        committed = []
        guid = DescendingGUID()
        occurred_at = datetime(2026, 12, 16, tzinfo=UTC)

        async def writer(size: int, rollback: bool) -> None:
            async with AsyncSession(engine) as session, session.begin():
                events = await EventRepository(session, guid, ClockManager()).append(
                    conversation.id,
                    [
                        EventDraft(author='system', occurred_at=occurred_at)
                        for _ in range(size)
                    ],
                )
                if rollback:
                    await session.rollback()
                else:
                    committed.append([e.seq for e in events])

        await asyncio.wait_for(
            asyncio.gather(
                *(writer(size, index % 4 == 0) for index, size in enumerate(sizes)),
            ),
            20,
        )
        async with AsyncSession(engine) as session:
            rows = await _events(session).read(conversation.id)
            assert [row.id for row in rows] == sorted(
                (row.id for row in rows),
                reverse=True,
            )
            assert all(row.occurred_at == occurred_at for row in rows)
            assert [row.seq for row in rows] == list(
                range(1, sum(len(batch) for batch in committed) + 1),
            )
            assert [seq for batch in committed for seq in batch] == [
                row.seq for row in rows
            ]
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                delete(ConversationRecord).where(ConversationRecord.id == chat_id),
            )
            await connection.execute(
                text('UPDATE conversation_event_store_meta SET dirty = false'),
            )
        await engine.dispose()


@pytest.mark.usefixtures('_migrated')
async def test_append_then_end_racing_end_open_has_one_lock_order(
    database_url: str,
) -> None:
    engine = create_async_engine(database_url)
    chat_id = None
    try:
        async with AsyncSession(engine) as session, session.begin():
            chat_id = await _chat(session)
            conversation = await _events(session).open_conversation(chat_id)
        appended = asyncio.Event()
        racing = asyncio.Event()
        backend = []

        async def first() -> None:
            async with AsyncSession(engine) as session, session.begin():
                repository = _events(session)
                await repository.append(conversation.id, [EventDraft(author='system')])
                appended.set()
                await racing.wait()
                async with engine.connect() as observer:
                    for _ in range(100):
                        if await observer.scalar(
                            text(
                                "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid",
                            ),
                            {'pid': backend[0]},
                        ):
                            break
                        await asyncio.sleep(0.01)
                    else:
                        raise AssertionError(
                            'Racing transaction did not wait for the chat lock',
                        )
                await repository.end_conversation(conversation.id)

        async def second() -> None:
            await appended.wait()
            async with AsyncSession(engine) as session, session.begin():
                repository = _events(session)
                backend.append(await session.scalar(text('SELECT pg_backend_pid()')))
                racing.set()
                await repository.end_conversation(conversation.id)
                await repository.open_conversation(chat_id)

        await asyncio.wait_for(asyncio.gather(first(), second()), 10)
        async with AsyncSession(engine) as session:
            assert len(await _events(session).read(conversation.id)) == 1
            assert (
                await session.scalar(
                    select(EventConversationRecord.ended_at).where(
                        EventConversationRecord.id == conversation.id,
                    ),
                )
                is not None
            )
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                delete(ConversationRecord).where(ConversationRecord.id == chat_id),
            )
            await connection.execute(
                text('UPDATE conversation_event_store_meta SET dirty = false'),
            )
        await engine.dispose()


@pytest.mark.parametrize(
    'table_name',
    [
        'conversation',
        'conversation_event',
        'conversation_event_blob',
        'conversation_event_message',
        'conversation_session',
    ],
)
@pytest.mark.parametrize('action', ['insert', 'update', 'delete'])
async def test_every_tracked_statement_marks_dirty(
    session: AsyncSession,
    table_name: str,
    action: str,
) -> None:
    mapped_tables()
    table = AppRecord.metadata.tables[table_name]
    await session.execute(
        text('UPDATE conversation_event_store_meta SET dirty = false'),
    )
    if action == 'insert':
        statement = insert(table).from_select(
            [column.name for column in table.columns],
            select(table).where(false()),
        )
    elif action == 'update':
        column = next(iter(table.columns))
        statement = update(table).where(false()).values({column.name: column})
    else:
        statement = delete(table).where(false())
    await session.execute(statement)
    assert (
        await session.scalar(text('SELECT dirty FROM conversation_event_store_meta'))
        is True
    )


async def test_ended_late_run_requires_exact_conversation(
    session: AsyncSession,
) -> None:
    repository = _events(session)
    chat_id = await _chat(session)
    conversation = await repository.open_conversation(chat_id)
    run = uuid4()
    await session.execute(
        text(
            "INSERT INTO agent_run (id, chat_id, conversation_id, agent, runtime_kind, kind, workspace_key, prompt, timeout_s, created_by, created_at, updated_at) VALUES (:id, :chat, :conversation, 'scout', 'runner', 'dev', :workspace, 'hello', 60, 'test', now(), now())",
        ),
        {
            'id': run,
            'chat': chat_id,
            'conversation': conversation.id,
            'workspace': str(chat_id),
        },
    )
    await repository.end_conversation(conversation.id)
    await repository.open_conversation(chat_id)
    assert (
        await repository.append(
            conversation.id,
            [
                EventDraft(
                    author='agent',
                    agent='scout',
                    kind='run_result',
                    agent_run_id=run,
                ),
            ],
        )
    )[0].seq == 1
    other = await repository.open_conversation(await _chat(session))
    await repository.end_conversation(other.id)
    with pytest.raises(ValueError, match='same conversation'):
        await repository.append(
            other.id,
            [
                EventDraft(
                    author='agent',
                    agent='scout',
                    kind='run_result',
                    agent_run_id=run,
                ),
            ],
        )
