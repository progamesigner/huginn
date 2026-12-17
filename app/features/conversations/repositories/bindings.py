from collections.abc import Iterable
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
)
from lib.guid import GUIDContract


async def lock_chats(session: AsyncSession, chat_ids: Iterable[UUID]) -> None:
    identifiers = sorted(set(chat_ids))
    if not identifiers:
        return
    locked = list(
        await session.scalars(
            select(ConversationRecord.id)
            .where(ConversationRecord.id.in_(identifiers))
            .order_by(ConversationRecord.id)
            .with_for_update(key_share=True),
        ),
    )
    if locked != identifiers:
        raise LookupError('Chat not found')


async def try_lock_conversation(
    session: AsyncSession,
    chat_id: UUID,
    conversation_id: UUID,
) -> bool:
    chat = await session.scalar(
        select(ConversationRecord.id)
        .where(ConversationRecord.id == chat_id)
        .with_for_update(key_share=True, skip_locked=True),
    )
    if chat is None:
        return False
    conversation = await session.scalar(
        select(EventConversationRecord.id)
        .where(
            EventConversationRecord.id == conversation_id,
            EventConversationRecord.chat_id == chat_id,
        )
        .with_for_update(key_share=True, skip_locked=True),
    )
    return conversation is not None


async def bind_conversation(
    session: AsyncSession,
    guid: GUIDContract,
    chat_id: UUID,
    now: datetime,
    *,
    parent_run_id: UUID | None = None,
    thread_key: str = '',
    conversation_id: UUID | None = None,
) -> EventConversationRecord:
    await lock_chats(session, [chat_id])
    parent_query = text(
        'SELECT conversation_id FROM agent_run WHERE id = :id AND chat_id = :chat',
    )
    params = {'id': parent_run_id, 'chat': chat_id}
    if conversation_id is not None:
        predicate = EventConversationRecord.id == conversation_id
    elif parent_run_id is not None:
        identifier = await session.scalar(parent_query, params)
        if identifier is None:
            raise ValueError('Parent run must bind to a conversation in the same chat')
        predicate = EventConversationRecord.id == identifier
    else:
        predicate = (
            EventConversationRecord.thread_key == thread_key
        ) & EventConversationRecord.ended_at.is_(None)
    conversation = await session.scalar(
        select(EventConversationRecord)
        .where(EventConversationRecord.chat_id == chat_id, predicate)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True),
    )
    if parent_run_id is not None:
        bound = await session.scalar(
            text(f'{parent_query.text} FOR KEY SHARE'),
            params,
        )
        if conversation is None or bound != conversation.id:
            raise ValueError('Parent run conversation binding changed')
    elif conversation is None and conversation_id is None:
        conversation = EventConversationRecord(
            id=guid.generate(),
            chat_id=chat_id,
            thread_key=thread_key,
            started_at=now,
            last_seq=0,
        )
        session.add(conversation)
        await session.flush()
    if conversation is None:
        raise LookupError('Conversation not found')
    return conversation
