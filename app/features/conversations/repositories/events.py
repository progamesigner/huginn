from collections.abc import Sequence
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import exists, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.streaming import schedule_signal
from app.features.agents.entities import CUT_OFF
from app.features.conversations.events import Event, EventConversation, EventDraft
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventBlobRecord,
    EventConversationRecord,
    EventMessageRecord,
    EventRecord,
)
from app.features.notices.providers import read_notice
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .bindings import bind_conversation
from .delivery import DeliveryRepository


class EventRepository:
    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        clock: ClockContract | datetime,
    ) -> None:
        self.session = session
        self.guid = guid
        self.clock = clock

    def now(self) -> datetime:
        return self.clock if isinstance(self.clock, datetime) else self.clock.now()

    async def at_seq(self, conversation: UUID | None, seq: int) -> Event | None:
        record = await self.session.scalar(
            select(EventRecord).where(
                EventRecord.conversation_id == conversation,
                EventRecord.seq == seq,
            ),
        )
        return Event.model_validate(record) if record is not None else None

    async def run_notices(self, run: UUID) -> tuple[Event, ...]:
        rows = await self.session.scalars(
            select(EventRecord)
            .where(
                or_(
                    (EventRecord.agent_run_id == run) & (EventRecord.kind == 'notice'),
                    exists(
                        select(EventMessageRecord.id).where(
                            EventMessageRecord.event_id == EventRecord.id,
                            EventMessageRecord.delivery['context']['run'].as_string()
                            == str(run),
                            EventMessageRecord.delivery['kind']
                            .as_string()
                            .in_(('run_progress', 'run_notify', 'run_result')),
                        ),
                    ),
                ),
            )
            .order_by(EventRecord.seq),
        )
        return tuple(Event.model_validate(row) for row in rows)

    async def for_interaction(
        self,
        conversation: UUID,
        interaction: UUID,
        kind: str,
    ) -> Event | None:
        record = await self.session.scalar(
            select(EventRecord)
            .where(
                EventRecord.conversation_id == conversation,
                EventRecord.interaction_id == interaction,
                EventRecord.kind == kind,
            )
            .order_by(EventRecord.seq)
            .limit(1),
        )
        return Event.model_validate(record) if record is not None else None

    async def between(
        self,
        conversation: UUID,
        first: int,
        last: int,
    ) -> tuple[Event, ...]:
        records = await self.session.scalars(
            select(EventRecord)
            .where(
                EventRecord.conversation_id == conversation,
                EventRecord.seq >= first,
                EventRecord.seq <= last,
            )
            .order_by(EventRecord.seq),
        )
        return tuple(Event.model_validate(record) for record in records)

    async def trigger_for_run(self, conversation: UUID, run: UUID) -> Event | None:
        record = await self.session.scalar(
            select(EventRecord)
            .where(
                EventRecord.conversation_id == conversation,
                EventRecord.agent_run_id == run,
                EventRecord.kind == 'trigger',
            )
            .order_by(EventRecord.seq)
            .limit(1),
        )
        return Event.model_validate(record) if record is not None else None

    async def told(self, event: UUID) -> bool:
        """Whether a notice or a whole message already replies to the event."""
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        EventRecord.reply_to_id == event,
                        EventRecord.author != 'user',
                        EventRecord.kind.in_(('message', 'notice')),
                        EventRecord.body['complete'].as_boolean().is_not(False),
                    ),
                ),
            ),
        )

    async def acted(self, run: UUID) -> bool:
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        EventRecord.agent_run_id == run,
                        EventRecord.kind == 'tool_call',
                    ),
                ),
            ),
        )

    async def unfinished(self, run: UUID) -> tuple[str, ...]:
        """The tools the run called without learning what came of it."""
        rows = await self.session.execute(
            select(
                EventRecord.kind,
                EventRecord.body['call_id'].as_string(),
                EventRecord.body['name'].as_string(),
                EventRecord.body['result'].as_string(),
            )
            .where(
                EventRecord.agent_run_id == run,
                EventRecord.kind.in_(('tool_call', 'tool_result')),
            )
            .order_by(EventRecord.seq),
        )
        begun = dict[str, str]()
        cut_off = list[str]()
        for kind, call, name, result in rows:
            if kind == 'tool_call':
                begun[call] = name
            elif (tool := begun.pop(call, None)) is not None and result == CUT_OFF:
                cut_off.append(tool)
        return tuple(dict.fromkeys((*cut_off, *begun.values())))

    async def completed_output(self, runs: Sequence[UUID]) -> Event | None:
        row = await self.session.scalar(
            select(EventRecord)
            .where(
                EventRecord.agent_run_id.in_(runs),
                EventRecord.author == 'agent',
                EventRecord.kind == 'message',
                EventRecord.body['complete'].as_boolean().is_(True),
            )
            .order_by(EventRecord.created_at.desc(), EventRecord.id.desc())
            .limit(1),
        )
        return Event.model_validate(row) if row is not None else None

    async def _lock_chat(self, chat_id: UUID) -> None:
        chat = await self.session.scalar(
            select(ConversationRecord.id)
            .where(ConversationRecord.id == chat_id)
            .with_for_update(key_share=True),
        )
        if chat is None:
            raise LookupError('Chat not found')

    async def _lock_conversation(self, identifier: UUID) -> EventConversationRecord:
        chat_id = await self.session.scalar(
            select(EventConversationRecord.chat_id).where(
                EventConversationRecord.id == identifier,
            ),
        )
        if chat_id is None:
            raise LookupError('Conversation not found')
        await self._lock_chat(chat_id)
        record = await self.session.scalar(
            select(EventConversationRecord)
            .where(EventConversationRecord.id == identifier)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True),
        )
        if record is None or record.chat_id != chat_id:
            raise LookupError('Conversation not found')
        return record

    async def open_conversation(
        self,
        chat_id: UUID,
        thread_key: str = '',
    ) -> EventConversation:
        record = await bind_conversation(
            self.session,
            self.guid,
            chat_id,
            self.now(),
            thread_key=thread_key,
        )
        return EventConversation.model_validate(record)

    async def end_conversation(self, identifier: UUID) -> EventConversation:
        record = await self._lock_conversation(identifier)
        if record.ended_at is None:
            record.ended_at = self.now()
            await self.session.flush()
        return EventConversation.model_validate(record)

    async def read(
        self,
        conversation_id: UUID,
        after_seq: int = 0,
        limit: int = 100,
    ) -> list[Event]:
        if not 1 <= limit <= 1000 or after_seq < 0:
            raise ValueError('Invalid event page')
        if await self.session.get(EventConversationRecord, conversation_id) is None:
            raise LookupError('Conversation not found')
        rows = await self.session.scalars(
            select(EventRecord)
            .where(
                EventRecord.conversation_id == conversation_id,
                EventRecord.seq > after_seq,
            )
            .order_by(EventRecord.seq)
            .limit(limit),
        )
        return [Event.model_validate(row) for row in rows]

    async def _validate_parents(
        self,
        conversation: EventConversationRecord,
        events: Sequence[EventDraft],
    ) -> None:
        run_ids = {
            event.agent_run_id for event in events if event.agent_run_id is not None
        }
        interaction_ids = {
            event.interaction_id for event in events if event.interaction_id is not None
        }
        target_ids = (
            {
                event.target_id
                for event in events
                if event.target_id is not None
                and (
                    event.kind in ('revision', 'retraction', 'reaction')
                    or event.kind == 'notice'
                )
            }
            if conversation.ended_at is not None
            else set()
        )
        if conversation.ended_at is not None:
            for event in events:
                has_target = event.target_id is not None and (
                    event.kind in ('revision', 'retraction', 'reaction')
                    or event.kind == 'notice'
                )
                if (
                    event.agent_run_id is None
                    and event.interaction_id is None
                    and not has_target
                ):
                    raise ValueError('Ended conversations accept only existing work')
        if len(run_ids) == 1:
            owner = await self.session.scalar(
                text(
                    'SELECT conversation_id FROM agent_run WHERE id = :id FOR KEY SHARE',
                ),
                {'id': next(iter(run_ids))},
            )
            if owner != conversation.id:
                raise ValueError('Event parent must belong to the same conversation')
        elif run_ids:
            rows = (
                await self.session.execute(
                    text(
                        'SELECT id, conversation_id FROM agent_run WHERE id = ANY(:ids) FOR KEY SHARE',
                    ),
                    {'ids': list(run_ids)},
                )
            ).all()
            if len(rows) != len(run_ids) or any(
                row.conversation_id != conversation.id for row in rows
            ):
                raise ValueError('Event parent must belong to the same conversation')
        if len(interaction_ids) == 1:
            owner = await self.session.scalar(
                text(
                    'SELECT conversation_id FROM interaction WHERE id = :id FOR KEY SHARE',
                ),
                {'id': next(iter(interaction_ids))},
            )
            if owner != conversation.id:
                raise ValueError('Event parent must belong to the same conversation')
        elif interaction_ids:
            rows = (
                await self.session.execute(
                    text(
                        'SELECT id, conversation_id FROM interaction WHERE id = ANY(:ids) FOR KEY SHARE',
                    ),
                    {'ids': list(interaction_ids)},
                )
            ).all()
            if len(rows) != len(interaction_ids) or any(
                row.conversation_id != conversation.id for row in rows
            ):
                raise ValueError('Event parent must belong to the same conversation')
        if len(target_ids) == 1:
            owner = await self.session.scalar(
                select(EventRecord.conversation_id).where(
                    EventRecord.id == next(iter(target_ids)),
                ),
            )
            if owner != conversation.id:
                raise ValueError('Event parent must belong to the same conversation')
        elif target_ids:
            rows = (
                await self.session.execute(
                    select(EventRecord.id, EventRecord.conversation_id).where(
                        EventRecord.id.in_(target_ids),
                    ),
                )
            ).all()
            if len(rows) != len(target_ids) or any(
                row.conversation_id != conversation.id for row in rows
            ):
                raise ValueError('Event parent must belong to the same conversation')

    async def target(self, conversation_id: UUID) -> tuple[str, str]:
        row = (
            await self.session.execute(
                select(ConversationRecord.channel, ConversationRecord.chat_id)
                .join(
                    EventConversationRecord,
                    EventConversationRecord.chat_id == ConversationRecord.id,
                )
                .where(EventConversationRecord.id == conversation_id),
            )
        ).one()
        return cast(str, row.channel), cast(str, row.chat_id)

    async def keyed(self, api_key: str, key: str) -> Event | None:
        row = await self.session.scalar(
            select(EventRecord).where(
                EventRecord.api_key == api_key,
                EventRecord.idempotency_key == key,
            ),
        )
        return Event.model_validate(row) if row is not None else None

    async def _replay(
        self,
        conversation_id: UUID,
        events: Sequence[EventDraft],
    ) -> list[Event] | None:
        keyed = [
            (index, event)
            for index, event in enumerate(events)
            if event.idempotency_key is not None
        ]
        if not keyed:
            return None
        if len(keyed) != 1:
            raise ValueError('A batch may have only one idempotency key')
        index, root = keyed[0]
        existing = await self.session.scalar(
            select(EventRecord).where(
                EventRecord.api_key == root.api_key,
                EventRecord.idempotency_key == root.idempotency_key,
            ),
        )
        if existing is None:
            return None
        if (
            existing.conversation_id != conversation_id
            or existing.idempotency_batch_size != len(events)
        ):
            raise ValueError('Idempotency conflict')
        first = existing.seq - index
        records = list(
            await self.session.scalars(
                select(EventRecord)
                .where(
                    EventRecord.conversation_id == conversation_id,
                    EventRecord.seq >= first,
                    EventRecord.seq < first + len(events),
                )
                .order_by(EventRecord.seq),
            ),
        )
        if len(records) != len(events):
            raise ValueError('Idempotency conflict')
        for draft, record in zip(events, records, strict=True):
            values = draft.model_dump(exclude={'blob_ids', 'occurred_at'})
            if any(getattr(record, name) != value for name, value in values.items()):
                raise ValueError('Idempotency conflict')
            if (
                draft.occurred_at is not None
                and draft.occurred_at != record.occurred_at
            ):
                raise ValueError('Idempotency conflict')
            blobs = tuple(
                await self.session.scalars(
                    select(EventBlobRecord.blob_id)
                    .where(EventBlobRecord.event_id == record.id)
                    .order_by(EventBlobRecord.position),
                ),
            )
            if blobs != draft.blob_ids:
                raise ValueError('Idempotency conflict')
        return [Event.model_validate(record) for record in records]

    async def append(
        self,
        conversation_id: UUID,
        events: Sequence[EventDraft],
    ) -> list[Event]:
        if not events:
            return []
        for event in events:
            if event.kind == 'notice':
                if event.author != 'system':
                    raise ValueError('Notices must have a system author')
                read_notice(event.body)
        conversation = await self._lock_conversation(conversation_id)
        replay = await self._replay(conversation_id, events)
        if replay is not None:
            return replay
        await self._validate_parents(conversation, events)
        try:
            async with self.session.begin_nested():
                last = await self.session.scalar(
                    update(EventConversationRecord)
                    .where(EventConversationRecord.id == conversation_id)
                    .values(last_seq=EventConversationRecord.last_seq + len(events))
                    .returning(EventConversationRecord.last_seq),
                )
                if last is None:
                    raise LookupError('Conversation not found')
                records = []
                for index, draft in enumerate(events):
                    record = EventRecord(
                        id=self.guid.generate(),
                        conversation_id=conversation_id,
                        seq=last - len(events) + index + 1,
                        occurred_at=draft.occurred_at or self.now(),
                        created_at=self.now(),
                        legacy=False,
                        idempotency_batch_size=len(events)
                        if draft.idempotency_key is not None
                        else None,
                        **draft.model_dump(exclude={'blob_ids', 'occurred_at'}),
                    )
                    self.session.add(record)
                    records.append(record)
                await self.session.flush()
                for draft, record in zip(events, records, strict=True):
                    for position, blob_id in enumerate(draft.blob_ids):
                        self.session.add(
                            EventBlobRecord(
                                event_id=record.id,
                                position=position,
                                blob_id=blob_id,
                            ),
                        )
                await self.session.flush()
                for record in records:
                    await DeliveryRepository(self.session, self.guid).enqueue_event(
                        record,
                    )
                schedule_signal(self.session, f'conversation:{conversation_id}')
                return [Event.model_validate(record) for record in records]
        except IntegrityError:
            replay = await self._replay(conversation_id, events)
            if replay is not None:
                return replay
            raise
