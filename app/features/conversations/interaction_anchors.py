from collections.abc import Mapping
from typing import override
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .contracts import InteractionAnchorServiceContract
from .entities import InteractionAnchor
from .events import Event
from .repositories.delivery import DeliveryRepository
from .sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventMessageRecord,
    EventRecord,
)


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
                index_elements=[ConversationRecord.channel, ConversationRecord.chat_id],
                set_={'updated_at': now},
            )
            .returning(ConversationRecord.id),
        )
        if identifier is None:
            raise RuntimeError('conversation upsert returned no id')
        return identifier

    @override
    async def conversation_id(
        self,
        session: AsyncSession,
        channel: str,
        chat: str,
    ) -> UUID | None:
        return await session.scalar(
            select(ConversationRecord.id).where(
                ConversationRecord.channel == channel,
                ConversationRecord.chat_id == chat,
            ),
        )

    @override
    async def attach(
        self,
        session: AsyncSession,
        conversation: UUID,
        identifier: UUID,
        agent: str | None,
        context: Mapping[str, JsonValue],
        *,
        event_id: UUID | None = None,
    ) -> None:
        if event_id is None:
            raise ValueError('Interaction mapping requires a card event')

    @override
    async def find(
        self,
        session: AsyncSession,
        *,
        identifier: UUID | None = None,
        anchor: UUID | None = None,
    ) -> tuple[InteractionAnchor, ...]:
        query = (
            select(EventRecord, EventConversationRecord, ConversationRecord)
            .join(
                EventConversationRecord,
                EventConversationRecord.id == EventRecord.conversation_id,
            )
            .join(
                ConversationRecord,
                ConversationRecord.id == EventConversationRecord.chat_id,
            )
            .where(EventRecord.kind == 'card', EventRecord.interaction_id.is_not(None))
        )
        if identifier is not None:
            query = query.where(EventRecord.interaction_id == identifier)
        if anchor is not None:
            query = query.where(EventRecord.id == anchor)
        result = []
        cards = [
            (Event.model_validate(event), segment, chat)
            for event, segment, chat in await session.execute(query)
        ]
        if not cards:
            legacy = (
                select(
                    EventRecord,
                    EventConversationRecord,
                    ConversationRecord,
                    EventMessageRecord,
                )
                .join(
                    EventConversationRecord,
                    EventConversationRecord.id == EventRecord.conversation_id,
                )
                .join(
                    ConversationRecord,
                    ConversationRecord.id == EventConversationRecord.chat_id,
                )
                .join(EventMessageRecord, EventMessageRecord.event_id == EventRecord.id)
                .where(
                    EventMessageRecord.delivery['legacy'].as_boolean().is_(True),
                    EventMessageRecord.delivery['interaction_id']
                    .as_string()
                    .is_not(None),
                )
            )
            if identifier is not None:
                legacy = legacy.where(
                    EventMessageRecord.delivery['interaction_id'].as_string()
                    == str(identifier),
                )
            if anchor is not None:
                legacy = legacy.where(EventRecord.id == anchor)
            seen = set[UUID]()
            for event, segment, chat, part in await session.execute(legacy):
                if not isinstance(part.delivery, dict):
                    continue
                interaction = part.delivery.get('interaction_id')
                if not isinstance(interaction, str) or event.id in seen:
                    continue
                seen.add(event.id)
                body = event.body if isinstance(event.body, dict) else {}
                cards.append(
                    (
                        Event.model_validate(event).model_copy(
                            update={
                                'interaction_id': UUID(interaction),
                                'body': body | {'delivery': part.delivery},
                            },
                        ),
                        segment,
                        chat,
                    ),
                )
        for event, _segment, chat in cards:
            if event.interaction_id is None:
                continue
            mappings = DeliveryRepository(session, self.guid)
            parts = await mappings.message_parts(event.id)
            controller = await mappings.controller(event.id)
            if (
                not parts
                and controller is not None
                and controller.interaction_id == event.interaction_id
            ):
                # Retraction preserves the current card's historical message mapping.
                root = await mappings.root(event.id)
                parts = await mappings.for_event(root.id)
            delivery_status = (
                'failed'
                if any(part.status == 'failed' for part in parts)
                else 'pending'
                if any(part.status in ('pending', 'sending') for part in parts)
                else 'sent'
            )
            if controller is None or controller.interaction_id != event.interaction_id:
                parts = ()
            external = next(
                (
                    part.external_message_id
                    for part in reversed(parts)
                    if part.external_message_id and 'duplicate_of' not in part.delivery
                ),
                None,
            )
            metadata = (
                event.body.get('delivery', {}) if isinstance(event.body, dict) else {}
            )
            metadata = metadata if isinstance(metadata, dict) else {}
            agent = metadata.get('agent')
            result.append(
                InteractionAnchor(
                    id=event.id,
                    event_id=event.id,
                    delivery_status=delivery_status,
                    interaction_id=event.interaction_id,
                    conversation_id=chat.id,
                    channel=chat.channel,
                    chat=chat.chat_id,
                    agent=agent
                    if isinstance(agent, str)
                    else None
                    if 'agent' in metadata
                    else event.agent,
                    external_message_id=external
                    or f'interaction:{event.interaction_id}',
                ),
            )
        return tuple(result)

    @override
    async def delivered(
        self,
        session: AsyncSession,
        identifier: UUID,
        external: str,
    ) -> None:
        cards = await self.find(session, identifier=identifier)
        if cards and cards[0].event_id is not None:
            repository = DeliveryRepository(session, self.guid)
            await repository.record_receipt(
                (await repository.root(cards[0].event_id)).id,
                external,
            )

    @override
    async def detach(
        self,
        session: AsyncSession,
        identifier: UUID,
        *,
        preserve_reply: bool,
    ) -> None:
        pass
