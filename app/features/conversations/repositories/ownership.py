from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventConversationRecord,
    EventRecord,
)
from lib.guid import GUIDContract

from .delivery import DeliveryRepository


@dataclass
class OwnedMessage:
    id: UUID
    created_at: datetime
    api_key: str
    channel: str
    chat: str
    external_message_id: str | None
    interaction_id: UUID | None
    interaction_ids: list[UUID]
    content: JsonValue
    deleted: bool
    closed_label: str | None
    closed_label_code: str | None = None
    session: AsyncSession | None = field(default=None, repr=False, compare=False)

    @property
    def reference(self) -> str:
        return self.external_message_id or f'event:{self.id}'

    def snapshot(self) -> dict[str, JsonValue]:
        return {
            'content': self.content,
            'interaction_id': str(self.interaction_id) if self.interaction_id else None,
            'interaction_ids': [str(item) for item in self.interaction_ids],
            'deleted': self.deleted,
            'closed_label': self.closed_label,
            'closed_label_code': self.closed_label_code,
        }


async def load_owned(
    session: AsyncSession,
    root: EventRecord,
    guid: GUIDContract,
) -> tuple[OwnedMessage, EventRecord]:
    repository = DeliveryRepository(session, guid)
    rows = await repository.for_event(root.id)
    metadata = rows[0].delivery if rows else {}
    body = root.body if isinstance(root.body, dict) else {}
    key = root.api_key or metadata.get('api_key')
    if not isinstance(key, str) or metadata.get('owner_ambiguous') is True:
        raise LookupError('Message has no owner')
    segment = await session.get(EventConversationRecord, root.conversation_id)
    if segment is None:
        raise LookupError('Message has no conversation')
    chat = await session.get(ConversationRecord, segment.chat_id)
    if chat is None:
        raise LookupError('Message has no chat')
    events = tuple(
        await session.scalars(
            select(EventRecord)
            .where(
                EventRecord.conversation_id == root.conversation_id,
                (EventRecord.id == root.id) | (EventRecord.target_id == root.id),
            )
            .order_by(EventRecord.seq),
        ),
    )
    saved = body.get('request', metadata.get('payload'))
    initial = root.interaction_id or metadata.get('interaction_id')
    owner = {
        'content': saved
        if isinstance(saved, dict)
        else {'text': body.get('text', ''), 'actions': []},
        'closed_label': metadata.get('closed_label'),
        'closed_label_code': None,
        'interaction_id': str(initial) if initial else None,
        'interaction_ids': metadata.get(
            'interaction_ids',
            [str(initial)] if initial else [],
        ),
        'deleted': metadata.get('deleted', False),
    }
    snapshot = body.get('owner')
    if isinstance(snapshot, dict):
        owner.update(snapshot)
    latest = root
    deletion = None
    for event in events:
        payload = event.body if isinstance(event.body, dict) else {}
        snapshot = payload.get('owner')
        if event.kind not in ('revision', 'retraction') or not isinstance(
            snapshot,
            dict,
        ):
            continue
        owner.update(snapshot)
        latest = event
        if event.kind == 'retraction' and snapshot.get('deleted') is True:
            deletion = event.id
        elif snapshot.get('deleted') is False:
            deletion = None
    content = owner['content']
    label = owner['closed_label']
    identifier = owner['interaction_id']
    current = UUID(identifier) if isinstance(identifier, str) else None
    identifiers = owner['interaction_ids']
    history = (
        [UUID(value) for value in identifiers if isinstance(value, str)]
        if isinstance(identifiers, list)
        else []
    )
    if current is not None and current not in history:
        history.append(current)
    deleted = owner['deleted'] is True
    if deleted and deletion is not None:
        deleted = (await repository.receipt_status(deletion)).status != 'failed'
    return OwnedMessage(
        id=root.id,
        created_at=root.occurred_at,
        api_key=key,
        channel=chat.channel,
        chat=chat.chat_id,
        external_message_id=next(
            (
                row.external_message_id
                for row in reversed(rows)
                if row.external_message_id
            ),
            None,
        ),
        interaction_id=current,
        interaction_ids=history,
        content=content,
        deleted=deleted,
        closed_label=label if isinstance(label, str) else None,
        closed_label_code=owner['closed_label_code']
        if isinstance(owner.get('closed_label_code'), str)
        else None,
        session=session,
    ), latest


class EventOwnershipRepository:
    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        now: datetime,
    ) -> None:
        self.session = session
        self.guid = guid
        self.now = now

    async def find(
        self,
        client: str,
        identifier: UUID,
        *,
        interaction: bool = False,
    ) -> OwnedMessage | None:
        event = identifier
        if interaction:
            event = await self.session.scalar(
                select(EventRecord.id)
                .where(
                    EventRecord.interaction_id == identifier,
                    EventRecord.kind == 'card',
                )
                .order_by(EventRecord.occurred_at, EventRecord.id)
                .limit(1),
            )
        if event is None:
            return None
        try:
            root = await DeliveryRepository(self.session, self.guid).root(event)
        except LookupError:
            return None
        locked = await self.session.scalar(
            text('SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))'),
            {'key': f'message-mutation:{root.id}'},
        )
        if not locked:
            raise BlockingIOError('A mutation of this message is still pending')
        if root.occurred_at < self.now - timedelta(days=30):
            return None
        try:
            record, _latest = await load_owned(self.session, root, self.guid)
        except LookupError:
            return None
        return record if record.api_key == client else None
