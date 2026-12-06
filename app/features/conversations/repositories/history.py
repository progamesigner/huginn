from uuid import UUID

from sqlalchemy import and_, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.features.conversations.exceptions import ConversationNotFoundError
from app.features.conversations.schemas import (
    ConversationHistory,
    ConversationItem,
    ConversationList,
    ConversationTurn,
    MessagePart,
)
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    PartRecord,
    TurnRecord,
)

_VISIBLE_PART = and_(
    PartRecord.role.in_(('user', 'assistant')),
    PartRecord.kind.in_(('text', 'audio', 'document', 'image', 'video')),
)
_VISIBLE_TURN = and_(
    TurnRecord.conversation_id == ConversationRecord.id,
    or_(
        ConversationRecord.reset_through_turn_id.is_(None),
        TurnRecord.id > ConversationRecord.reset_through_turn_id,
    ),
    TurnRecord.parts.any(_VISIBLE_PART),
)


def _part(record: PartRecord) -> MessagePart:
    payload = record.payload if isinstance(record.payload, dict) else {}

    def string(key: str) -> str | None:
        value = payload.get(key)
        return value if isinstance(value, str) else None

    return MessagePart(
        role=record.role,
        kind=record.kind,
        text=string('display_text') or string('text'),
        blob=string('blob'),
        name=string('name'),
        mime=string('mime'),
    )


class ConversationHistoryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def listing(
        self,
        channel: str,
        limit: int,
        cursor: UUID | None,
    ) -> ConversationList:
        latest = (
            select(TurnRecord.id, TurnRecord.agent, TurnRecord.created_at)
            .where(_VISIBLE_TURN)
            .correlate(ConversationRecord)
            .order_by(TurnRecord.id.desc())
            .limit(1)
            .lateral()
        )
        preview = (
            select(
                func.left(
                    func.coalesce(
                        PartRecord.payload['display_text'].as_string(),
                        PartRecord.payload['text'].as_string(),
                        PartRecord.payload['name'].as_string(),
                    ),
                    120,
                ),
            )
            .where(PartRecord.turn_id == latest.c.id, _VISIBLE_PART)
            .order_by(PartRecord.seq)
            .limit(1)
            .correlate(latest)
            .scalar_subquery()
        )
        query = (
            select(
                preview.label('preview'),
                ConversationRecord.chat_id,
                latest.c.agent,
                latest.c.created_at,
                latest.c.id.label('last_turn'),
            )
            .join_from(ConversationRecord, latest, true())
            .where(ConversationRecord.channel == channel)
            .order_by(latest.c.id.desc())
            .limit(limit + 1)
        )
        if cursor is not None:
            query = query.where(latest.c.id < cursor)
        rows = (await self.session.execute(query)).all()
        return ConversationList(
            conversations=[
                ConversationItem(
                    preview=row.preview,
                    conversation=row.chat_id,
                    agent=row.agent,
                    last_message_at=row.created_at,
                )
                for row in rows[:limit]
            ],
            next_cursor=rows[limit - 1].last_turn if len(rows) > limit else None,
        )

    async def history(
        self,
        channel: str,
        conversation: str,
        limit: int,
        cursor: UUID | None,
    ) -> ConversationHistory:
        owner = and_(
            ConversationRecord.chat_id == conversation,
            ConversationRecord.channel == channel,
        )
        chat = await self.session.scalar(
            select(ConversationRecord.chat_id).where(owner),
        )
        if chat is None:
            raise ConversationNotFoundError('Conversation not found')
        query = (
            select(TurnRecord)
            .join(
                ConversationRecord,
                TurnRecord.conversation_id == ConversationRecord.id,
            )
            .where(owner, _VISIBLE_TURN)
            .order_by(TurnRecord.id.desc())
            .limit(limit + 1)
            .options(selectinload(TurnRecord.parts.and_(_VISIBLE_PART)))
        )
        if cursor is not None:
            query = query.where(TurnRecord.id < cursor)
        rows = (await self.session.scalars(query)).all()
        return ConversationHistory(
            conversation=chat,
            turns=[
                ConversationTurn(
                    id=row.id,
                    agent=row.agent,
                    created_at=row.created_at,
                    parts=[_part(part) for part in row.parts],
                )
                for row in reversed(rows[:limit])
            ],
            next_cursor=rows[limit - 1].id if len(rows) > limit else None,
        )
