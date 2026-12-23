from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    Text,
    and_,
    column,
    exists,
    func,
    or_,
    select,
    table,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.features.conversations.entities import Conversation, Turn
from app.features.conversations.events import Event, EventDraft
from app.features.conversations.exceptions import NoTurnsToCompactError
from app.features.conversations.projection import event_turn, routing_turns
from app.features.conversations.rendering import RenderContext, render_events
from app.features.conversations.sources.sqlalchemy import (
    ConversationRecord,
    EventBlobRecord,
    EventConversationRecord,
    EventRecord,
)
from lib.database import GUID, Timestamp
from lib.guid import GUIDContract
from lib.temporal import ClockContract

from .events import EventRepository

_RUN = table(
    'agent_run',
    column('id', GUID()),
    column('agent', Text()),
    column('kind', Text()),
    column('created_by', Text()),
    column('finished_at', Timestamp()),
    schema='public',
)


_ACCOUNT = table(
    'identity_account',
    column('id', GUID()),
    column('display_name', Text()),
    column('time_zone', Text()),
    schema='public',
)


_INTERACTION = table(
    'interaction',
    column('id', GUID()),
    column('kind', Text()),
    column('options', JSONB()),
    schema='public',
)


def _eligible() -> ColumnElement[bool]:
    hidden_answer = exists(
        select(_INTERACTION.c.id).where(
            _INTERACTION.c.id == EventRecord.interaction_id,
            or_(
                _INTERACTION.c.kind == 'propose_action',
                _INTERACTION.c.options['worker_attempt'].as_integer().is_not(None),
            ),
        ),
    )
    # NOTE: a chat turn beside it would take the schedule's request for its own work
    run = _RUN.alias()
    under_way = exists(
        select(run.c.id).where(
            run.c.id == EventRecord.agent_run_id,
            run.c.created_by.startswith('schedule:'),
            run.c.finished_at.is_(None),
        ),
    )
    return and_(
        EventRecord.body['non_replay'].as_boolean().is_not(True),
        ~and_(EventRecord.kind == 'answer', hidden_answer),
        ~and_(EventRecord.kind == 'trigger', under_way),
    )


def _conversation(
    chat: ConversationRecord,
    segment: EventConversationRecord | None,
    thread_key: str = '',
) -> Conversation:
    return Conversation(
        id=chat.id,
        channel=chat.channel,
        chat_id=chat.chat_id,
        thread_key=segment.thread_key if segment else thread_key,
        created_at=chat.created_at,
        updated_at=chat.updated_at,
        compact_version=chat.compact_version,
        event_conversation_id=segment.id if segment else None,
        last_seq=segment.last_seq if segment else 0,
        ended_at=segment.ended_at if segment else None,
    )


def _boundary() -> ColumnElement[bool]:
    return and_(
        _eligible(),
        or_(
            EventRecord.kind == 'trigger',
            and_(
                EventRecord.author == 'user',
                EventRecord.kind.in_(('message', 'answer')),
            ),
        ),
    )


class ConversationRepository:
    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        clock: ClockContract | datetime,
    ) -> None:
        self.session = session
        self.guid = guid
        self.clock = clock
        self.events = EventRepository(session, guid, clock)

    async def get_or_create(
        self,
        channel: str,
        chat_id: str,
        thread_key: str = '',
    ) -> Conversation:
        now = self.events.now()
        await self.session.execute(
            insert(ConversationRecord)
            .values(
                id=self.guid.generate(),
                channel=channel,
                external_id=chat_id,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[ConversationRecord.channel, ConversationRecord.chat_id],
            ),
        )
        conversation = await self.find_by_chat(channel, chat_id, thread_key)
        if conversation is None:
            raise LookupError('Chat not found')
        if conversation.event_conversation_id is None:
            segment = await self.events.open_conversation(conversation.id, thread_key)
            conversation = conversation.model_copy(
                update={'event_conversation_id': segment.id},
            )
        return conversation

    async def find_by_chat(
        self,
        channel: str,
        chat_id: str,
        thread_key: str = '',
    ) -> Conversation | None:
        chat = await self.session.scalar(
            select(ConversationRecord)
            .where(
                ConversationRecord.channel == channel,
                ConversationRecord.chat_id == chat_id,
            )
            .execution_options(populate_existing=True),
        )
        if chat is None:
            return None
        segment = await self.session.scalar(
            select(EventConversationRecord).where(
                EventConversationRecord.chat_id == chat.id,
                EventConversationRecord.thread_key == thread_key,
                EventConversationRecord.ended_at.is_(None),
            ),
        )
        return _conversation(chat, segment, thread_key)

    async def for_segment(
        self,
        identifier: UUID | None,
        cutoff: int | None = None,
        summary_seq: int | None = None,
    ) -> Conversation | None:
        row = (
            await self.session.execute(
                select(ConversationRecord, EventConversationRecord)
                .join(
                    EventConversationRecord,
                    EventConversationRecord.chat_id == ConversationRecord.id,
                )
                .where(EventConversationRecord.id == identifier),
            )
        ).one_or_none()
        return (
            None
            if row is None
            else _conversation(row[0], row[1]).model_copy(
                update={'cutoff_seq': cutoff, 'summary_seq': summary_seq},
            )
        )

    async def read_events(
        self,
        conversation: Conversation,
        *,
        after_seq: int = 0,
    ) -> tuple[Event, ...]:
        summary = None
        if (
            after_seq == 0
            and conversation.event_conversation_id is not None
            and conversation.summary_seq != 0
        ):
            if conversation.summary_seq is not None and conversation.summary_seq > 0:
                row = await self.session.scalar(
                    select(EventRecord).where(
                        EventRecord.conversation_id
                        == conversation.event_conversation_id,
                        EventRecord.seq == conversation.summary_seq,
                        EventRecord.kind == 'summary',
                    ),
                )
                if row is not None:
                    candidate = Event.model_validate(row)
                    if isinstance(candidate.body, dict):
                        through = candidate.body.get('through_seq')
                        if isinstance(through, int) and 0 <= through < candidate.seq:
                            summary = candidate
            else:
                summary = await self._summary(conversation)
            if summary is not None and isinstance(summary.body, dict):
                through = summary.body.get('through_seq')
                if isinstance(through, int) and through > 0:
                    after_seq = through
        query = (
            select(EventRecord)
            .where(
                EventRecord.conversation_id == conversation.event_conversation_id,
                EventRecord.seq > after_seq,
                _eligible(),
            )
            .order_by(EventRecord.seq)
        )
        if conversation.cutoff_seq is not None:
            query = query.where(
                or_(
                    EventRecord.seq < conversation.cutoff_seq,
                    and_(
                        EventRecord.seq == conversation.summary_seq,
                        EventRecord.kind == 'summary',
                        EventRecord.body['through_seq'].as_integer()
                        < conversation.cutoff_seq,
                    ),
                ),
            )
        events = tuple(
            Event.model_validate(row) for row in await self.session.scalars(query)
        )
        events = await self.with_run_kinds(events)
        if summary is not None and not any(event.id == summary.id for event in events):
            return (summary, *events)
        return events

    async def with_run_kinds(self, events: Sequence[Event]) -> tuple[Event, ...]:
        results = {
            event.agent_run_id
            for event in events
            if event.kind == 'run_result'
            and event.agent_run_id is not None
            and isinstance(event.body, dict)
            and 'run_kind' not in event.body
        }
        kinds = (
            dict(
                (
                    await self.session.execute(
                        select(_RUN.c.id, _RUN.c.kind).where(_RUN.c.id.in_(results)),
                    )
                ).all(),
            )
            if results
            else {}
        )
        return tuple(
            event.model_copy(
                update={
                    'body': dict(event.body, run_kind=kinds.get(event.agent_run_id)),
                },
            )
            if event.agent_run_id in kinds
            and event.kind == 'run_result'
            and isinstance(event.body, dict)
            and 'run_kind' not in event.body
            else event
            for event in events
        )

    async def render_context(self, events: Sequence[Event]) -> RenderContext:
        accounts = {
            event.account_id for event in events if event.account_id is not None
        }
        rows = (
            (
                await self.session.execute(
                    select(
                        _ACCOUNT.c.id,
                        _ACCOUNT.c.display_name,
                        _ACCOUNT.c.time_zone,
                    ).where(_ACCOUNT.c.id.in_(accounts)),
                )
            ).all()
            if accounts
            else []
        )
        return RenderContext(
            names={row.id: row.display_name for row in rows},
            time_zones={row.id: row.time_zone for row in rows},
        )

    async def _routing_projection(
        self,
        events: tuple[Event, ...],
        *,
        summary_seq: int | None = None,
    ) -> tuple[Turn, ...]:
        context = replace(await self.render_context(events), summary_seq=summary_seq)
        rendered = {item.first_seq: item for item in render_events(events, context)}
        texts = dict[UUID, str | None]()
        coverage = max(
            (
                through
                for event in events
                if event.kind == 'summary'
                and event.seq in rendered
                and isinstance(event.body, dict)
                and isinstance(through := event.body.get('through_seq'), int)
            ),
            default=0,
        )
        through = coverage
        for event in events:
            if (item := rendered.get(event.seq)) is not None:
                texts[event.id] = item.text
                through = item.last_seq
            elif event.seq <= through:
                texts[event.id] = None

        return routing_turns(events, texts)

    async def latest_agent(self, conversation: Conversation) -> str | None:
        agent = func.coalesce(EventRecord.agent, _RUN.c.agent)
        query = (
            select(agent)
            .outerjoin(_RUN, EventRecord.agent_run_id == _RUN.c.id)
            .where(
                EventRecord.conversation_id == conversation.event_conversation_id,
                EventRecord.kind.in_(('message', 'answer', 'trigger')),
                agent.is_not(None),
                _eligible(),
            )
            .order_by(EventRecord.seq.desc())
            .limit(1)
        )
        if conversation.cutoff_seq is not None:
            query = query.where(EventRecord.seq < conversation.cutoff_seq)
        return await self.session.scalar(query)

    async def _routed_many(
        self,
        turns: Sequence[Turn],
        events: tuple[Event, ...],
    ) -> tuple[Turn, ...]:
        parents = {
            event.id: event.agent_run_id
            for event in events
            if event.agent_run_id is not None
        }
        run_ids = {
            parents[turn.id]
            for turn in turns
            if turn.agent == 'push' and turn.id in parents
        }
        agents = dict[UUID, str]()
        if run_ids:
            for run_id, agent in (
                await self.session.execute(
                    select(_RUN.c.id, _RUN.c.agent).where(_RUN.c.id.in_(run_ids)),
                )
            ).all():
                if isinstance(agent, str):
                    agents[run_id] = agent
        return tuple(
            turn.model_copy(update={'agent': agents[parents[turn.id]]})
            if turn.agent == 'push'
            and turn.id in parents
            and parents[turn.id] in agents
            else turn
            for turn in turns
        )

    async def load_recent_turns(
        self,
        conversation: Conversation,
        limit: int,
    ) -> tuple[Turn, ...]:
        if limit <= 0 or conversation.event_conversation_id is None:
            return ()
        boundary_query = (
            select(EventRecord.seq)
            .where(
                EventRecord.conversation_id == conversation.event_conversation_id,
                _boundary(),
            )
            .order_by(EventRecord.seq.desc())
            .limit(limit)
        )
        if conversation.cutoff_seq is not None:
            boundary_query = boundary_query.where(
                EventRecord.seq < conversation.cutoff_seq,
            )
        boundary_seqs = list(await self.session.scalars(boundary_query))
        if not boundary_seqs:
            return ()
        after_seq = boundary_seqs[-1] - 1
        events = await self.read_events(conversation, after_seq=after_seq)
        projected = (await self._routing_projection(events, summary_seq=0))[-limit:]
        return await self._routed_many(projected, events)

    async def load_routing_turns(
        self,
        conversation: Conversation,
        limit: int,
    ) -> tuple[Turn, ...]:
        return await self.load_recent_turns(conversation, limit)

    async def routing_samples(
        self,
        channel: str,
        since: datetime,
        history_turns: int,
    ) -> AsyncIterator[tuple[Turn, tuple[Turn, ...]]]:
        query = (
            select(
                EventRecord,
                EventConversationRecord.chat_id,
                EventConversationRecord.thread_key,
            )
            .join(
                EventConversationRecord,
                EventRecord.conversation_id == EventConversationRecord.id,
            )
            .join(
                ConversationRecord,
                EventConversationRecord.chat_id == ConversationRecord.id,
            )
            .where(
                ConversationRecord.channel == channel,
                EventRecord.occurred_at >= since,
                _boundary(),
            )
            .order_by(EventRecord.occurred_at, EventRecord.id)
        )
        cursor = None
        while True:
            page = (
                query
                if cursor is None
                else query.where(
                    tuple_(EventRecord.occurred_at, EventRecord.id) > cursor,
                )
            )
            rows = (await self.session.execute(page.limit(100))).all()
            if not rows:
                break
            chat_ids = {chat_id for _, chat_id, _ in rows}
            all_events_rows = list(
                (
                    await self.session.execute(
                        select(
                            EventRecord,
                            EventConversationRecord.chat_id,
                            EventConversationRecord.thread_key,
                        )
                        .join(
                            EventConversationRecord,
                            EventRecord.conversation_id == EventConversationRecord.id,
                        )
                        .where(
                            EventConversationRecord.chat_id.in_(chat_ids),
                            _eligible(),
                        )
                        .order_by(EventRecord.conversation_id, EventRecord.seq),
                    )
                ).all(),
            )
            by_conv = dict[UUID, list[Event]]()
            by_chat_bounds = dict[tuple[UUID, str], list[Event]]()
            for ev_row, cid, thread in all_events_rows:
                ev = Event.model_validate(ev_row)
                by_conv.setdefault(ev.conversation_id, []).append(ev)
                if ev.kind in ('message', 'card', 'answer') and (
                    not isinstance(ev.body, dict) or not ev.body.get('non_replay')
                ):
                    by_chat_bounds.setdefault((cid, thread), []).append(ev)
            for bounds in by_chat_bounds.values():
                bounds.sort(key=lambda e: (e.occurred_at, e.id))

            conv_turns = dict[UUID, dict[UUID, Turn]]()
            for conv_id, evs in by_conv.items():
                ev_tuple = tuple(evs)
                projected = await self._routing_projection(ev_tuple, summary_seq=0)
                routed = await self._routed_many(projected, ev_tuple)
                conv_turns[conv_id] = {t.id: t for t in routed}

            for record, chat_id, thread in rows:
                current_turn = conv_turns.get(record.conversation_id, {}).get(record.id)
                if current_turn is None:
                    continue
                prior_turns = list[Turn]()
                if history_turns > 0:
                    bounds = by_chat_bounds.get((chat_id, thread), [])
                    key = (record.occurred_at, record.id)
                    before = [
                        b
                        for b in bounds
                        if (b.occurred_at, b.id) < key
                        and b.id in conv_turns.get(b.conversation_id, {})
                    ]
                    prior_turns = [
                        conv_turns[b.conversation_id][b.id]
                        for b in before[-history_turns:]
                    ]
                yield (current_turn, tuple(prior_turns))
            cursor = (rows[-1][0].occurred_at, rows[-1][0].id)

    async def _summary(self, conversation: Conversation) -> Event | None:
        if conversation.event_conversation_id is None:
            return None
        query = (
            select(EventRecord)
            .where(
                EventRecord.conversation_id == conversation.event_conversation_id,
                EventRecord.kind == 'summary',
            )
            .order_by(EventRecord.seq.desc())
        )
        if conversation.cutoff_seq is not None:
            query = query.where(EventRecord.seq < conversation.cutoff_seq)
        for row in await self.session.scalars(query):
            event = Event.model_validate(row)
            if isinstance(event.body, dict):
                through = event.body.get('through_seq')
                if isinstance(through, int) and 0 <= through < event.seq:
                    return event
        return None

    async def load_current_summary(
        self,
        conversation: Conversation,
    ) -> Mapping[str, JsonValue] | None:
        summary = await self._summary(conversation)
        if summary is None or not isinstance(summary.body, dict):
            return None
        return {
            key: value
            for key, value in summary.body.items()
            if key not in ('through_seq', 'covered')
        }

    async def load_turns_since_summary(
        self,
        conversation: Conversation,
    ) -> tuple[Turn, ...]:
        summary = await self._summary(conversation)
        through = (
            summary.body.get('through_seq', 0)
            if summary and isinstance(summary.body, dict)
            else 0
        )
        return tuple(
            event_turn(item)
            for item in await self.read_events(
                conversation,
                after_seq=through if isinstance(through, int) else 0,
            )
            if item.kind != 'summary'
        )

    async def referenced(self, ids: Collection[UUID]) -> frozenset[UUID]:
        if not ids:
            return frozenset()
        return frozenset(
            await self.session.scalars(
                select(EventBlobRecord.blob_id).where(EventBlobRecord.blob_id.in_(ids)),
            ),
        )

    async def load_document_blob_ids(
        self,
        conversation: Conversation,
    ) -> frozenset[str]:
        query = (
            select(EventRecord.body, EventBlobRecord.position, EventBlobRecord.blob_id)
            .join(
                EventBlobRecord,
                EventBlobRecord.event_id == EventRecord.id,
            )
            .where(EventRecord.conversation_id == conversation.event_conversation_id)
        )
        if conversation.cutoff_seq is not None:
            query = query.where(EventRecord.seq < conversation.cutoff_seq)
        blobs = set[str]()
        for body, position, blob in await self.session.execute(query):
            attachments = body.get('attachments') if isinstance(body, dict) else None
            if isinstance(attachments, list) and any(
                isinstance(item, dict)
                and item.get('purpose') == 'extracted'
                and item.get('position') == position
                for item in attachments
            ):
                blobs.add(str(blob))
        return frozenset(blobs)

    async def reset(
        self,
        conversation: Conversation,
        expected_version: int,
    ) -> Conversation | None:
        if conversation.event_conversation_id is None:
            return None
        bound = await self.events._lock_conversation(conversation.event_conversation_id)
        if bound.ended_at is not None:
            return None
        changed = await self.session.scalar(
            update(ConversationRecord)
            .where(
                ConversationRecord.id == conversation.id,
                ConversationRecord.compact_version == expected_version,
            )
            .values(
                compact_version=ConversationRecord.compact_version + 1,
                updated_at=self.events.now(),
            )
            .returning(ConversationRecord.id),
        )
        if changed is None:
            return None
        await self.events.end_conversation(bound.id)
        await self.events.open_conversation(conversation.id, bound.thread_key)
        return await self.find_by_chat(
            conversation.channel,
            conversation.chat_id,
            bound.thread_key,
        )

    async def summary_coverage(self, conversation: UUID | None) -> int:
        rows = await self.session.scalars(
            select(EventRecord)
            .where(
                EventRecord.conversation_id == conversation,
                EventRecord.kind == 'summary',
            )
            .order_by(EventRecord.seq.desc()),
        )
        for row in rows:
            through = (
                row.body.get('through_seq') if isinstance(row.body, dict) else None
            )
            if isinstance(through, int) and 0 <= through < row.seq:
                return through
        return 0

    async def append_summary(
        self,
        conversation: Conversation,
        summary_payload: Mapping[str, JsonValue],
        turns_folded: tuple[Turn, ...],
        expected_version: int,
    ) -> Conversation | None:
        if not turns_folded:
            raise NoTurnsToCompactError(
                'append_summary requires at least one folded event',
            )
        if conversation.event_conversation_id is None:
            return None
        segment = await self.events._lock_conversation(
            conversation.event_conversation_id,
        )
        if segment.ended_at is not None:
            return None
        if turns_folded[-1].seq < await self.summary_coverage(segment.id):
            return None
        changed = await self.session.scalar(
            update(ConversationRecord)
            .where(
                ConversationRecord.id == conversation.id,
                ConversationRecord.compact_version == expected_version,
            )
            .values(
                compact_version=ConversationRecord.compact_version + 1,
                updated_at=self.events.now(),
            )
            .returning(ConversationRecord.id),
        )
        if changed is None:
            return None
        await self.events.append(
            segment.id,
            [
                EventDraft(
                    kind='summary',
                    author='system',
                    body={
                        **summary_payload,
                        'through_seq': turns_folded[-1].seq,
                    },
                ),
            ],
        )
        chat = await self.session.get(
            ConversationRecord,
            conversation.id,
            populate_existing=True,
        )
        if chat is None:
            raise LookupError('Chat not found')
        return _conversation(chat, segment)
