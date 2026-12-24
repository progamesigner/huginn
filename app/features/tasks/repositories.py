import hashlib
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    ColumnElement,
    Select,
    Text,
    case,
    column,
    exists,
    func,
    or_,
    select,
    table,
    tuple_,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import RunOrigin
from app.features.conversations.providers import (
    ConversationRecord,
    EventConversationRecord,
    EventRecord,
)
from app.features.interactions.providers import InteractionRecord
from app.features.runs.entities import SCHEDULED, TURN
from lib.database import GUID, Timestamp
from lib.guid import GUIDContract, parse_guid

from .entities import (
    EXPIRING,
    Task,
    TaskActor,
    TaskCompletion,
    TaskDraft,
    TaskEventKind,
    TaskState,
    TaskStatus,
    TimelineEntry,
    WaitingItem,
    WaitingReason,
)
from .sources.sqlalchemy import TaskDigestRecord, TaskEventRecord, TaskRecord

OPEN = ('active', 'suggested')
# NOTE: enough to see what happened lately without filling a model's context
_TIMELINE = 20

_RUN = table(
    'agent_run',
    column('id', GUID()),
    column('chat_id', GUID()),
    column('parent_run_id', GUID()),
    column('schedule_id', GUID()),
    column('interaction_id', GUID()),
    column('task_id', GUID()),
    column('agent', Text()),
    column('runtime_kind', Text()),
    column('created_by', Text()),
    column('kind', Text()),
    column('status', Text()),
    column('error', Text()),
    column('created_at', Timestamp()),
    column('finished_at', Timestamp()),
    schema='public',
)
_SCHEDULE = table(
    'trigger_schedule',
    column('task_id', GUID()),
    column('status', Text()),
    column('next_run_at', Timestamp()),
    column('updated_at', Timestamp()),
    schema='public',
)


def _state(now: datetime) -> ColumnElement[str]:
    card = (
        InteractionRecord.task_id == TaskRecord.id,
        InteractionRecord.status == 'pending',
        InteractionRecord.expires_at > now,
    )
    return type_coerce(
        case(
            (TaskRecord.status != 'active', TaskRecord.status),
            (exists().where(*card, InteractionRecord.kind == 'review'), 'review'),
            (exists().where(*card, InteractionRecord.kind != 'review'), 'needs_you'),
            (
                exists().where(
                    _RUN.c.task_id == TaskRecord.id,
                    _RUN.c.status == 'running',
                ),
                'working',
            ),
            else_='waiting',
        ),
        Text(),
    )


def _tasks(now: datetime) -> Select[TaskRecord, str, str, str, datetime]:
    return (
        select(
            TaskRecord,
            ConversationRecord.channel,
            ConversationRecord.chat_id,
            _state(now),
            select(func.min(_SCHEDULE.c.next_run_at))
            .where(
                _SCHEDULE.c.task_id == TaskRecord.id,
                _SCHEDULE.c.status == 'active',
            )
            .scalar_subquery(),
        )
        .join(ConversationRecord, ConversationRecord.id == TaskRecord.chat_id)
        .order_by(TaskRecord.created_at.desc(), TaskRecord.id.desc())
    )


def _to_task(
    record: TaskRecord,
    channel: str,
    chat: str,
    state: str,
    next_check: datetime | None,
) -> Task:
    return Task(
        id=record.id,
        channel=channel,
        chat=chat,
        thread_key=record.thread_key,
        account_id=record.account_id,
        agent=record.agent,
        title=record.title,
        goal=record.goal,
        done_when=record.done_when,
        status=cast(TaskStatus, record.status),
        state=cast(TaskState, state),
        completion=cast(TaskCompletion, record.completion),
        summary=record.summary,
        until_at=record.until_at,
        next_check_at=next_check,
        closed_at=record.closed_at,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _task_reason(task: Task, now: datetime) -> WaitingReason | None:
    if task.state == 'suggested':
        return 'suggestion'
    if task.state == 'review':
        return 'review'
    # NOTE: a task with an open question already waits through that question
    if task.state != 'needs_you' and task.until_at <= now + EXPIRING:
        return 'expiring'
    return None


@dataclass(frozen=True)
class Assignment:
    """What a run was started for, and where."""

    task: UUID | None
    agent: str
    kind: str
    runtime: str
    schedule: UUID | None
    channel: str
    chat: str


class TaskRepository:
    """Rows of tasks; whoever changes one holds the lock of its chat."""

    def __init__(self, session: AsyncSession, guid: GUIDContract) -> None:
        self.session = session
        self.guid = guid

    async def attended(self, run: UUID | None) -> bool:
        """Whether a person's own message, answer or steer is what the run works on."""
        if run is None:
            return False
        asked = (
            select(
                _RUN.c.id,
                _RUN.c.parent_run_id,
                _RUN.c.interaction_id,
                _RUN.c.runtime_kind,
                _RUN.c.kind,
            )
            .where(_RUN.c.id == run)
            .cte('asked', recursive=True)
        )
        # NOTE: a runner that answers a chat turn works on what its parent was asked
        asked = asked.union(
            select(
                _RUN.c.id,
                _RUN.c.parent_run_id,
                _RUN.c.interaction_id,
                _RUN.c.runtime_kind,
                _RUN.c.kind,
            ).where(
                _RUN.c.id == asked.c.parent_run_id,
                asked.c.runtime_kind == 'runner',
                asked.c.kind == TURN,
            ),
        )
        return bool(
            await self.session.scalar(
                select(
                    or_(
                        exists(
                            select(asked.c.id).where(
                                asked.c.interaction_id.is_not(None),
                            ),
                        ),
                        exists(
                            select(EventRecord.id).where(
                                EventRecord.agent_run_id.in_(select(asked.c.id)),
                                EventRecord.author == 'user',
                            ),
                        ),
                    ),
                ),
            ),
        )

    async def create(
        self,
        chat_id: UUID,
        origin: RunOrigin,
        draft: TaskDraft,
        status: TaskStatus,
        until_at: datetime,
        now: datetime,
    ) -> tuple[TaskRecord, bool]:
        """The task, and whether it is new: a run that repeats a title gets the first."""
        creator = f'agent:{origin.agent}'
        key = (
            None
            if origin.run_id is None
            else f'{origin.run_id}:{hashlib.sha256(draft.title.encode()).hexdigest()}'
        )
        if key is not None:
            existing = await self.session.scalar(
                select(TaskRecord).where(
                    TaskRecord.created_by == creator,
                    TaskRecord.idempotency_key == key,
                ),
            )
            if existing is not None:
                return existing, False
        record = TaskRecord(
            id=self.guid.generate(),
            chat_id=chat_id,
            thread_key=origin.thread_key,
            account_id=parse_guid(origin.account),
            agent=origin.agent,
            title=draft.title,
            goal=draft.goal,
            done_when=draft.done_when,
            status=status,
            completion=draft.completion,
            until_at=until_at,
            created_by=creator,
            idempotency_key=key,
            created_at=now,
            updated_at=now,
        )
        self.session.add(record)
        await self.session.flush()
        return record, True

    async def locked(self, id: UUID) -> TaskRecord | None:
        return await self.session.get(
            TaskRecord,
            id,
            populate_existing=True,
            with_for_update={'key_share': True},
        )

    async def get(self, id: UUID, now: datetime) -> Task | None:
        await self.session.flush()
        row = (
            await self.session.execute(_tasks(now).where(TaskRecord.id == id))
        ).one_or_none()
        return None if row is None else _to_task(*row)

    async def page(
        self,
        now: datetime,
        *,
        channel: str,
        chat: str | None = None,
        agents: Collection[str] | None = None,
        statuses: Collection[TaskStatus] = (),
        before: tuple[datetime, UUID] | None = None,
        limit: int | None = None,
    ) -> tuple[Task, ...]:
        query = _tasks(now).where(ConversationRecord.channel == channel).limit(limit)
        if chat is not None:
            query = query.where(ConversationRecord.chat_id == chat)
        if agents is not None:
            query = query.where(TaskRecord.agent.in_(agents))
        if statuses:
            query = query.where(TaskRecord.status.in_(statuses))
        if before is not None:
            query = query.where(tuple_(TaskRecord.created_at, TaskRecord.id) < before)
        return tuple([_to_task(*row) for row in await self.session.execute(query)])

    async def waiting(
        self,
        channel: str,
        chat: str,
        now: datetime,
    ) -> tuple[WaitingItem, ...]:
        sensitive = exists().where(
            EventRecord.interaction_id == InteractionRecord.id,
            EventRecord.kind == 'card',
            EventRecord.body['sensitive'].as_boolean(),
        )
        cards = await self.session.execute(
            select(InteractionRecord, _RUN.c.agent, sensitive)
            .join(
                ConversationRecord,
                ConversationRecord.id == InteractionRecord.chat_id,
            )
            .outerjoin(_RUN, _RUN.c.id == InteractionRecord.agent_run_id)
            .where(
                ConversationRecord.channel == channel,
                ConversationRecord.chat_id == chat,
                InteractionRecord.status == 'pending',
                InteractionRecord.expires_at > now,
                InteractionRecord.kind != 'review',
            )
            .order_by(InteractionRecord.created_at, InteractionRecord.id),
        )
        items = [
            WaitingItem(
                reason='approval' if card.kind == 'propose_action' else 'question',
                text='' if hidden else card.prompt,
                expires_at=card.expires_at,
                agent=agent,
                interaction_id=card.id,
            )
            for card, agent, hidden in cards
        ]
        tasks = await self.page(now, channel=channel, chat=chat, statuses=OPEN)
        items.extend(
            WaitingItem(
                reason=reason,
                text=task.title,
                expires_at=task.until_at,
                agent=task.agent,
                task=task,
            )
            for task in reversed(tasks)
            if (reason := _task_reason(task, now)) is not None
        )
        return tuple(items)

    async def digest(
        self,
        account: UUID | None,
        default: str | None,
    ) -> str | None:
        """The time the person chose, None when they want no digest."""
        chosen = await self.session.get(TaskDigestRecord, account) if account else None
        return chosen.at if chosen else default

    async def set_digest(self, account: UUID, at: str | None, now: datetime) -> None:
        chosen = {'at': at, 'updated_at': now}
        await self.session.execute(
            insert(TaskDigestRecord)
            .values(account_id=account, **chosen)
            .on_conflict_do_update(index_elements=['account_id'], set_=chosen),
        )

    async def digests(
        self,
        now: datetime,
        default: str | None,
    ) -> tuple[tuple[UUID, str, str, UUID | None, str], ...]:
        """Each chat where something waits, with a person who gets a digest and when."""
        asked = select(InteractionRecord.chat_id, InteractionRecord.account_id).where(
            InteractionRecord.status == 'pending',
            InteractionRecord.expires_at > now,
        )
        decided = select(TaskRecord.chat_id, TaskRecord.account_id).where(
            TaskRecord.status.in_(OPEN),
            or_(
                TaskRecord.status == 'suggested',
                TaskRecord.until_at <= now + EXPIRING,
            ),
        )
        waiting = asked.union(decided).subquery()
        known = waiting.alias()
        at = case(
            (TaskDigestRecord.account_id.is_not(None), TaskDigestRecord.at),
            else_=default,
        )
        rows = await self.session.execute(
            select(
                ConversationRecord.id,
                ConversationRecord.channel,
                ConversationRecord.chat_id,
                waiting.c.account_id,
                at,
            )
            .join(waiting, waiting.c.chat_id == ConversationRecord.id)
            .outerjoin(
                TaskDigestRecord,
                TaskDigestRecord.account_id == waiting.c.account_id,
            )
            .where(
                at.is_not(None),
                # NOTE: work of no account must not bring back what the person turned off
                or_(
                    waiting.c.account_id.is_not(None),
                    ~exists().where(
                        known.c.chat_id == waiting.c.chat_id,
                        known.c.account_id.is_not(None),
                    ),
                ),
            )
            .order_by(ConversationRecord.id, waiting.c.account_id),
        )
        return tuple(
            [
                (id, channel, chat, cast(UUID | None, account), str(time))
                for id, channel, chat, account, time in rows
            ],
        )

    async def noticed(self, chat_id: UUID, code: str, since: datetime) -> bool:
        """Whether the chat got this notice since then."""
        return bool(
            await self.session.scalar(
                select(
                    exists(
                        select(EventRecord.id)
                        .join(
                            EventConversationRecord,
                            EventConversationRecord.id == EventRecord.conversation_id,
                        )
                        .where(
                            EventConversationRecord.chat_id == chat_id,
                            EventRecord.kind == 'notice',
                            EventRecord.body['code'].as_string() == code,
                            EventRecord.created_at >= since,
                        ),
                    ),
                ),
            ),
        )

    async def overdue(self, now: datetime) -> tuple[tuple[UUID, UUID], ...]:
        rows = await self.session.execute(
            select(TaskRecord.id, TaskRecord.chat_id)
            .where(TaskRecord.status.in_(OPEN), TaskRecord.until_at <= now)
            .order_by(TaskRecord.until_at, TaskRecord.id),
        )
        return tuple([(id, chat_id) for id, chat_id in rows])

    async def record(
        self,
        task: UUID,
        kind: TaskEventKind,
        actor: TaskActor,
        now: datetime,
        *,
        account: UUID | None = None,
        detail: dict[str, JsonValue] | None = None,
    ) -> None:
        self.session.add(
            TaskEventRecord(
                id=self.guid.generate(),
                task_id=task,
                kind=kind,
                actor=actor,
                account_id=account,
                detail=detail or {},
                created_at=now,
            ),
        )
        await self.session.flush()

    async def end_schedules(self, task: UUID, now: datetime) -> None:
        await self.session.execute(
            update(_SCHEDULE)
            .where(
                _SCHEDULE.c.task_id == task,
                _SCHEDULE.c.status.in_(('active', 'paused')),
            )
            .values(status='completed', next_run_at=None, updated_at=now),
        )

    async def pending_cards(
        self,
        task: UUID,
        *,
        questions: bool = False,
    ) -> tuple[UUID, ...]:
        """The review of the task that still waits, with its open questions if asked."""
        query = select(InteractionRecord.id).where(
            InteractionRecord.task_id == task,
            InteractionRecord.status == 'pending',
        )
        if not questions:
            query = query.where(InteractionRecord.kind == 'review')
        return tuple(await self.session.scalars(query.order_by(InteractionRecord.id)))

    async def extend_reviews(self, task: UUID, until_at: datetime) -> None:
        await self.session.execute(
            update(InteractionRecord)
            .where(
                InteractionRecord.task_id == task,
                InteractionRecord.kind == 'review',
                InteractionRecord.status == 'pending',
            )
            .values(expires_at=until_at),
        )

    async def background_runs(self, task: UUID) -> tuple[UUID, ...]:
        """The unfinished runs beside the chat; a chat turn ends on its own."""
        runs = await self.session.scalars(
            select(_RUN.c.id).where(
                _RUN.c.task_id == task,
                or_(
                    _RUN.c.kind != TURN,
                    _RUN.c.created_by.startswith(SCHEDULED),
                ),
                _RUN.c.finished_at.is_(None),
            ),
        )
        return tuple([run for run in runs if isinstance(run, UUID)])

    async def assignment(self, run: UUID) -> Assignment | None:
        row = (
            await self.session.execute(
                select(
                    _RUN.c.task_id,
                    _RUN.c.agent,
                    _RUN.c.kind,
                    _RUN.c.runtime_kind,
                    _RUN.c.schedule_id,
                    ConversationRecord.channel,
                    ConversationRecord.chat_id,
                )
                .join(ConversationRecord, ConversationRecord.id == _RUN.c.chat_id)
                .where(_RUN.c.id == run),
            )
        ).one_or_none()
        return None if row is None else Assignment(*row)

    async def timeline(self, task: UUID) -> tuple[TimelineEntry, ...]:
        """What happened to the task lately, newest first, from the rows that did it."""
        changes = await self.session.scalars(
            select(TaskEventRecord)
            .where(TaskEventRecord.task_id == task)
            .order_by(TaskEventRecord.created_at.desc())
            .limit(_TIMELINE),
        )
        entries = [
            TimelineEntry(
                at=item.created_at,
                kind='task',
                status=item.kind,
                text=str(item.detail.get('reason', ''))
                if isinstance(item.detail, dict)
                else '',
            )
            for item in changes
        ]
        runs = await self.session.execute(
            select(
                _RUN.c.id,
                _RUN.c.kind,
                _RUN.c.status,
                _RUN.c.error,
                _RUN.c.created_at,
            )
            .where(_RUN.c.task_id == task)
            .order_by(_RUN.c.created_at.desc())
            .limit(_TIMELINE),
        )
        entries.extend(
            TimelineEntry(
                at=created_at,
                kind='run',
                status=status,
                text=f'{kind} {id}' + (f': {error}' if error else ''),
            )
            for id, kind, status, error, created_at in runs
        )
        cards = await self.session.scalars(
            select(InteractionRecord)
            .where(InteractionRecord.task_id == task)
            .order_by(InteractionRecord.created_at.desc())
            .limit(_TIMELINE),
        )
        entries.extend(
            TimelineEntry(
                at=card.created_at,
                kind=card.kind,
                status=card.status,
                text=card.prompt,
            )
            for card in cards
        )
        entries.sort(key=lambda entry: entry.at, reverse=True)
        return tuple(entries[:_TIMELINE])
