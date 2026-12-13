from collections.abc import Mapping
from typing import override
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .contracts import InteractionAnchorServiceContract
from .entities import InteractionAnchor
from .sources.sqlalchemy import ConversationAnchorRecord, ConversationRecord


class InteractionAnchorService(InteractionAnchorServiceContract):
    def __init__(self, guid: GUIDContract, clock: ClockContract) -> None:
        self.guid = guid
        self.clock = clock

    @override
    async def prepare(self, session: AsyncSession, channel: str, chat: str) -> UUID:
        now = self.clock.now()
        identifier = await session.scalar(
            insert(ConversationRecord)
            .values(
                id=self.guid.generate(),
                channel=channel,
                chat_id=chat,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=['channel', 'chat_id'],
                set_={'updated_at': now},
            )
            .returning(ConversationRecord.id),
        )
        if identifier is None:
            raise RuntimeError('conversation upsert returned no id')
        return identifier

    @override
    async def attach(
        self,
        session: AsyncSession,
        conversation: UUID,
        identifier: UUID,
        agent: str | None,
        context: Mapping[str, JsonValue],
    ) -> None:
        session.add(
            ConversationAnchorRecord(
                id=self.guid.generate(),
                conversation_id=conversation,
                external_message_id=f'interaction:{identifier}',
                kind='interaction',
                interaction_id=identifier,
                agent=agent,
                context=dict(context),
                created_at=self.clock.now(),
            ),
        )
        await session.flush()

    @override
    async def find(
        self,
        session: AsyncSession,
        *,
        channel: str | None = None,
        chat: str | None = None,
        agent: str | None = None,
        identifier: UUID | None = None,
        anchor: UUID | None = None,
    ) -> tuple[InteractionAnchor, ...]:
        query = (
            select(ConversationAnchorRecord, ConversationRecord)
            .join(
                ConversationRecord,
                ConversationRecord.id == ConversationAnchorRecord.conversation_id,
            )
            .where(ConversationAnchorRecord.interaction_id.is_not(None))
        )
        if channel is not None:
            query = query.where(ConversationRecord.channel == channel)
        if chat is not None:
            query = query.where(ConversationRecord.chat_id == chat)
        if agent is not None:
            query = query.where(ConversationAnchorRecord.agent == agent)
        if identifier is not None:
            query = query.where(ConversationAnchorRecord.interaction_id == identifier)
        if anchor is not None:
            query = query.where(ConversationAnchorRecord.id == anchor)
        rows = await session.execute(query)
        return tuple(
            InteractionAnchor(
                id=record.id,
                interaction_id=record.interaction_id,
                conversation_id=record.conversation_id,
                channel=conversation.channel,
                chat=conversation.chat_id,
                agent=record.agent,
                external_message_id=record.external_message_id,
            )
            for record, conversation in rows
            if record.interaction_id is not None
        )

    @override
    async def delivered(
        self,
        session: AsyncSession,
        identifier: UUID,
        external: str,
    ) -> None:
        await session.execute(
            update(ConversationAnchorRecord)
            .where(
                ConversationAnchorRecord.interaction_id == identifier,
            )
            .values(external_message_id=external),
        )
