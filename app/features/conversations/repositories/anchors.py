from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import DateTime, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.entities import ConversationAnchor
from app.features.conversations.events import Event, EventDraft
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventMessageRecord,
    EventRecord,
)
from lib.guid import GUIDContract
from lib.temporal import ClockContract, ClockManager

from .bindings import bind_conversation
from .delivery import DeliveryRepository
from .events import EventRepository


class AnchorRepository:
    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        clock: ClockContract | None = None,
    ) -> None:
        self.session = session
        self.guid = guid
        self.clock = clock or ClockManager()

    async def record(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
        kind: str,
        now: datetime,
        *,
        event_id: UUID | None = None,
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
        if event_id is None:
            existing = await DeliveryRepository(self.session, self.guid).lookup(
                channel,
                chat,
                external_message_id,
            )
            event_id = existing.event_id if existing else None
        if event_id is None:
            segment = await bind_conversation(
                self.session,
                self.guid,
                conversation_id,
                now,
            )
            event = (
                await EventRepository(self.session, self.guid, now).append(
                    segment.id,
                    [
                        EventDraft(
                            kind='notice',
                            author='system',
                            body={
                                'code': 'legacy_delivery',
                                'params': {},
                                'non_replay': True,
                                'delivery': {
                                    'enabled': False,
                                    'kind': kind,
                                    'agent': agent,
                                    'context': payload,
                                },
                            },
                        ),
                    ],
                )
            )[0]
            event_id = event.id
        await DeliveryRepository(self.session, self.guid).record_receipt(
            event_id,
            external_message_id,
            {'kind': kind, 'agent': agent, 'context': payload},
        )
        return event_id

    async def lookup(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
        now: datetime,
    ) -> ConversationAnchor | None:
        mapping = await DeliveryRepository(self.session, self.guid).lookup(
            channel,
            chat,
            external_message_id,
        )
        if mapping is None:
            return None
        record = await DeliveryRepository(self.session, self.guid).controller(
            mapping.event_id,
        )
        if record is None:
            record = Event.model_validate(
                await DeliveryRepository(self.session, self.guid).root(
                    mapping.event_id,
                ),
            )
        body = record.body if isinstance(record.body, dict) else {}
        metadata = body.get('delivery')
        metadata = mapping.delivery | (metadata if isinstance(metadata, dict) else {})
        expires = metadata.get('expires_at')
        if isinstance(expires, str) and datetime.fromisoformat(expires) <= now:
            return None
        context = metadata.get('context', body.get('context', {}))
        if not isinstance(context, dict):
            context = {}
        if record.agent_run_id is not None and 'run' not in context:
            context = context | {'run': str(record.agent_run_id)}
        kind = metadata.get('kind')
        agent = metadata.get('agent')
        return ConversationAnchor(
            id=record.id,
            event_id=record.id,
            kind=kind
            if isinstance(kind, str)
            else 'interaction'
            if record.kind == 'card'
            else 'message',
            agent=agent
            if isinstance(agent, str)
            else None
            if 'agent' in metadata
            else record.agent,
            context=context,
        )

    async def messages(
        self,
        channel: str,
        chat: str,
        kind: str,
        context: Mapping[str, JsonValue],
    ) -> tuple[str, ...]:
        message = EventMessageRecord
        event = EventRecord
        ancestors = (
            select(
                message.id.label('mapping'),
                event.id.label('event'),
                event.target_id.label('target'),
                event.body.label('body'),
            )
            .join(event, event.id == message.event_id)
            .where(
                message.channel == channel,
                message.external_chat_id == chat,
                message.external_message_id.is_not(None),
            )
            .cte('message_ancestors', recursive=True)
        )
        ancestors = ancestors.union_all(
            select(ancestors.c.mapping, event.id, event.target_id, event.body).join(
                event,
                event.id == ancestors.c.target,
            ),
        )
        body = ancestors.c.body
        metadata_kind = func.coalesce(
            body['delivery']['kind'].as_string(),
            message.delivery['kind'].as_string(),
        )
        metadata_context = func.coalesce(
            cast(body['delivery']['context'], JSONB),
            cast(message.delivery['context'], JSONB),
            cast(body['context'], JSONB),
        )
        expiry = func.coalesce(
            body['delivery']['expires_at'].as_string(),
            message.delivery['expires_at'].as_string(),
        ).cast(DateTime(timezone=True))
        rows = await self.session.scalars(
            select(message.external_message_id)
            .join(ancestors, ancestors.c.mapping == message.id)
            .where(
                ancestors.c.target.is_(None),
                metadata_kind == kind,
                metadata_context.contains(dict(context)),
                or_(expiry.is_(None), expiry > self.clock.now()),
            )
            .order_by(message.id),
        )
        return tuple(external for external in rows if external is not None)
