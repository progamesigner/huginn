from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import or_, select, type_coerce
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.entities import ConversationAnchor
from app.features.conversations.sources.sqlalchemy import (
    ConversationAnchorRecord,
    ConversationRecord,
)
from lib.guid import GUIDContract


class AnchorRepository:
    def __init__(self, session: AsyncSession, guid: GUIDContract) -> None:
        self.session = session
        self.guid = guid

    async def record(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
        kind: str,
        now: datetime,
        *,
        agent: str | None = None,
        context: Mapping[str, JsonValue] | None = None,
    ) -> UUID:
        conversation_id = await self.session.scalar(
            insert(ConversationRecord)
            .values(
                id=self.guid.generate(),
                channel=channel,
                chat_id=chat,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[
                    ConversationRecord.channel,
                    ConversationRecord.chat_id,
                ],
                set_={'updated_at': now},
            )
            .returning(ConversationRecord.id),
        )
        if conversation_id is None:
            raise LookupError(f'conversation {channel}:{chat} vanished during upsert')

        payload = dict(context) if context is not None else {}
        anchor_id = await self.session.scalar(
            insert(ConversationAnchorRecord)
            .values(
                id=self.guid.generate(),
                conversation_id=conversation_id,
                external_message_id=external_message_id,
                kind=kind,
                agent=agent,
                context=payload,
                created_at=now,
            )
            .on_conflict_do_update(
                index_elements=[
                    ConversationAnchorRecord.conversation_id,
                    ConversationAnchorRecord.external_message_id,
                ],
                set_={'agent': agent, 'context': payload},
            )
            .returning(ConversationAnchorRecord.id),
        )
        if anchor_id is None:
            raise LookupError(
                f'anchor {channel}:{chat}:{external_message_id} vanished during upsert',
            )
        return anchor_id

    async def lookup(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
        now: datetime,
    ) -> ConversationAnchor | None:
        record = await self.session.scalar(
            select(ConversationAnchorRecord)
            .join(
                ConversationRecord,
                ConversationRecord.id == ConversationAnchorRecord.conversation_id,
            )
            .where(
                ConversationRecord.channel == channel,
                ConversationRecord.chat_id == chat,
                ConversationAnchorRecord.external_message_id == external_message_id,
                or_(
                    ConversationAnchorRecord.expires_at.is_(None),
                    ConversationAnchorRecord.expires_at > now,
                ),
            )
            .limit(1),
        )
        if record is None:
            return None
        context = record.context if isinstance(record.context, dict) else {}
        return ConversationAnchor(
            id=record.id,
            kind=record.kind,
            agent=record.agent,
            context=context,
        )

    async def messages(
        self,
        channel: str,
        chat: str,
        kind: str,
        context: Mapping[str, JsonValue],
    ) -> tuple[str, ...]:
        rows = await self.session.scalars(
            select(ConversationAnchorRecord.external_message_id)
            .join(
                ConversationRecord,
                ConversationRecord.id == ConversationAnchorRecord.conversation_id,
            )
            .where(
                ConversationRecord.channel == channel,
                ConversationRecord.chat_id == chat,
                ConversationAnchorRecord.kind == kind,
                # NOTE: Json has no containment operator; the column is jsonb, so use @>
                type_coerce(ConversationAnchorRecord.context, JSONB).contains(
                    dict(context),
                ),
            ),
        )
        return tuple(rows)
