from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import (
    Select,
    Text,
    column,
    delete,
    func,
    insert,
    or_,
    select,
    table,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import ExecutorSelection, RunOrigin
from app.core.claims import acting_claim
from app.core.executors import executor_selection
from app.features.conversations.providers import check_claim, lock_chats
from app.features.runs.entities import (
    RunScope,
    Schedule,
    ScheduleSpec,
    ScheduleStatus,
)
from app.features.runs.exceptions import RunNotFoundError
from app.features.runs.repositories.repository import upsert_conversation
from app.features.runs.repositories.tasks import check_task
from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord
from lib.database import GUID
from lib.guid import GUIDContract

_CHAT = table(
    'chat',
    column('id', GUID()),
    column('channel', Text()),
    column('external_id', Text()),
    schema='public',
)


def schedule_thread(origin_scope: object) -> str:
    """The topic a schedule was made in, and wakes in."""
    thread_key = (
        origin_scope.get('thread_key') if isinstance(origin_scope, dict) else None
    )
    return thread_key if isinstance(thread_key, str) else ''


def to_schedule(
    record: TriggerScheduleRecord,
    channel: str,
    chat: str,
) -> Schedule:
    origin = (
        None
        if record.origin_scope is None
        else RunOrigin.model_validate(record.origin_scope, strict=False)
    )
    return Schedule(
        id=record.id,
        task_id=record.task_id,
        creator=f'agent:{record.agent}',
        channel=channel,
        chat=chat,
        rrule=record.rrule,
        timezone=record.time_zone,
        status=cast(ScheduleStatus, record.status),
        next_run=None
        if record.status == 'paused'
        else record.next_run_at or record.dtstart_at,
        executor=record.executor
        if record.model is None or record.executor is None
        else ExecutorSelection(executor=record.executor, model=record.model),
        kind=record.kind,
        prompt=record.prompt,
        origin_scope=origin,
        timeout_s=record.timeout_s,
        max_attempts=record.max_attempts,
    )


def _due_candidates(
    now: datetime,
    runners: Sequence[str],
) -> Select[TriggerScheduleRecord, str, str]:
    target = (
        or_(
            TriggerScheduleRecord.executor.is_(None),
            func.split_part(TriggerScheduleRecord.executor, '/', 1).in_(runners),
        )
        if runners
        else TriggerScheduleRecord.executor.is_(None)
    )
    return (
        select(
            TriggerScheduleRecord,
            _CHAT.c.channel,
            _CHAT.c.external_id,
        )
        .join(_CHAT, TriggerScheduleRecord.chat_id == _CHAT.c.id)
        .where(
            TriggerScheduleRecord.status == 'active',
            TriggerScheduleRecord.next_run_at.is_not(None),
            TriggerScheduleRecord.next_run_at <= now,
            target,
        )
        .order_by(TriggerScheduleRecord.next_run_at, TriggerScheduleRecord.id)
        .limit(100)
    )


class ScheduleRepository:
    def __init__(self, session: AsyncSession, guid: GUIDContract) -> None:
        self.session = session
        self.guid = guid

    async def for_conversation(self, scope: RunScope) -> list[Schedule]:
        if scope.channel is None or scope.chat is None:
            return []
        rows = await self.session.execute(
            select(
                TriggerScheduleRecord,
                _CHAT.c.channel,
                _CHAT.c.external_id,
            )
            .join(
                _CHAT,
                TriggerScheduleRecord.chat_id == _CHAT.c.id,
            )
            .where(
                _CHAT.c.channel == scope.channel,
                _CHAT.c.external_id == scope.chat,
                TriggerScheduleRecord.status.in_(('active', 'paused')),
            )
            .order_by(TriggerScheduleRecord.next_run_at, TriggerScheduleRecord.id),
        )
        return [to_schedule(record, channel, chat) for record, channel, chat in rows]

    async def save(
        self,
        scope: RunScope,
        spec: ScheduleSpec,
        due: datetime,
        id: UUID | None,
        now: datetime,
    ) -> Schedule:
        if scope.channel is None or scope.chat is None:
            raise RunNotFoundError('Schedule requires a conversation.')
        chat_id = await upsert_conversation(
            self.session,
            self.guid,
            scope.channel,
            scope.chat,
            now,
        )
        origin, task_id = spec.origin_scope, spec.task_id
        # NOTE: a schedule is changed under the lock of its chat, which a stop holds too
        await lock_chats(self.session, [chat_id])
        paused = False
        if id is not None:
            stored = (
                await self.session.execute(
                    select(
                        TriggerScheduleRecord.origin_scope,
                        TriggerScheduleRecord.task_id,
                        TriggerScheduleRecord.status,
                    ).where(
                        TriggerScheduleRecord.id == id,
                        TriggerScheduleRecord.chat_id == chat_id,
                    ),
                )
            ).one_or_none()
            if stored is not None:
                paused = stored.status == 'paused'
                task_id = task_id or stored.task_id
                if origin is not None:
                    # NOTE: editing a schedule from another topic does not move it there
                    origin = origin.model_copy(
                        update={'thread_key': schedule_thread(stored.origin_scope)},
                    )
        if task_id is not None:
            await check_task(self.session, task_id, chat_id)
        if origin is not None:
            await check_claim(self.session, acting_claim(origin), 'work')
        agent = (
            spec.origin_scope.agent
            if spec.origin_scope is not None
            else scope.creator.removeprefix('agent:') or scope.creator
        )
        values = {
            'agent': agent,
            'task_id': task_id,
            'rrule': spec.rrule,
            'dtstart_at': spec.start or now.replace(second=0, microsecond=0),
            'time_zone': spec.timezone,
            'executor': None
            if spec.executor is None
            else executor_selection(spec.executor).executor,
            'model': None
            if spec.executor is None
            else executor_selection(spec.executor).model,
            'kind': spec.kind,
            'prompt': spec.prompt,
            'origin_scope': (
                None
                if origin is None
                else origin.model_dump(mode='json', exclude={'message_id'})
            ),
            'timeout_s': spec.timeout_s,
            'max_attempts': spec.max_attempts,
            # NOTE: only the person resumes what a stop paused, never an edit by a model
            'next_run_at': None if paused else due,
            'updated_at': now,
            'status': 'paused' if paused else 'active',
            'run_count': 0,
        }
        if id is None:
            statement = insert(TriggerScheduleRecord).values(
                id=self.guid.generate(),
                chat_id=chat_id,
                created_at=now,
                **values,
            )
        else:
            statement = (
                update(TriggerScheduleRecord)
                .where(
                    TriggerScheduleRecord.id == id,
                    TriggerScheduleRecord.chat_id == chat_id,
                )
                .values(**values)
            )
        saved = await self.session.scalar(statement.returning(TriggerScheduleRecord))
        if saved is None:
            raise RunNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )
        return to_schedule(saved, scope.channel, scope.chat)

    async def paused(
        self,
        scope: RunScope,
        account: UUID | None,
        id: UUID | None,
    ) -> list[tuple[TriggerScheduleRecord, str, str]]:
        """The paused schedules the person may resume, locked after their chat."""
        chat_id = await self.session.scalar(
            select(_CHAT.c.id).where(
                _CHAT.c.channel == scope.channel,
                _CHAT.c.external_id == scope.chat,
            ),
        )
        if chat_id is None or scope.channel is None or scope.chat is None:
            return []
        await lock_chats(self.session, [chat_id])
        origin = TriggerScheduleRecord.origin_scope
        owner = origin['account'].as_string()
        thread = func.coalesce(origin['thread_key'].as_string(), '')
        rows = await self.session.scalars(
            select(TriggerScheduleRecord)
            .where(
                TriggerScheduleRecord.chat_id == chat_id,
                TriggerScheduleRecord.status == 'paused',
                or_(owner.is_(None), owner == str(account)),
                thread == (scope.thread_key or '')
                if id is None
                else TriggerScheduleRecord.id == id,
            )
            .order_by(TriggerScheduleRecord.created_at, TriggerScheduleRecord.id)
            .with_for_update(key_share=True),
        )
        return [(row, scope.channel, scope.chat) for row in rows]

    async def delete(self, scope: RunScope, id: UUID) -> None:
        if scope.channel is None or scope.chat is None:
            raise RunNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )
        chat_id = await self.session.scalar(
            select(_CHAT.c.id).where(
                _CHAT.c.channel == scope.channel,
                _CHAT.c.external_id == scope.chat,
            ),
        )
        if chat_id is None:
            raise RunNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )
        await lock_chats(self.session, [chat_id])
        removed = await self.session.scalar(
            delete(TriggerScheduleRecord)
            .where(
                TriggerScheduleRecord.id == id,
                TriggerScheduleRecord.chat_id == chat_id,
            )
            .returning(TriggerScheduleRecord.id),
        )
        if removed is None:
            raise RunNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )

    async def compaction_targets(
        self,
        now: datetime,
        runners: Sequence[str],
        grace: timedelta,
    ) -> list[tuple[str, str, str, str]]:
        candidates = _due_candidates(now, runners).subquery()
        rows = await self.session.execute(
            select(
                candidates.c.channel,
                candidates.c.external_id,
                candidates.c.agent,
                func.coalesce(candidates.c.origin_scope['thread_key'].as_string(), ''),
            )
            .where(
                candidates.c.executor.is_not(None),
                candidates.c.next_run_at >= now - grace,
            )
            .distinct(),
        )
        return [(channel, chat, agent, thread) for channel, chat, agent, thread in rows]

    async def due(
        self,
        now: datetime,
        runners: Sequence[str],
    ) -> list[tuple[TriggerScheduleRecord, str, str]]:
        candidates = _due_candidates(now, runners)
        rows = (await self.session.execute(candidates)).all()
        due = []
        for record, _, _ in rows:
            identifier, chat_id = record.id, record.chat_id
            async with self.session.begin_nested() as reservation:
                parent = await self.session.scalar(
                    select(_CHAT.c.id)
                    .where(_CHAT.c.id == chat_id)
                    .with_for_update(key_share=True, skip_locked=True),
                )
                if parent is None:
                    await reservation.rollback()
                    continue
                locked = (
                    await self.session.execute(
                        candidates.where(
                            TriggerScheduleRecord.id == identifier,
                            TriggerScheduleRecord.chat_id == chat_id,
                        )
                        .with_for_update(
                            key_share=True,
                            of=TriggerScheduleRecord,
                            skip_locked=True,
                        )
                        .execution_options(populate_existing=True),
                    )
                ).one_or_none()
                if locked is None:
                    await reservation.rollback()
                    continue
                due.append(locked)
        return [(record, channel, chat) for record, channel, chat in due]
