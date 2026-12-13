from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import Text, column, delete, insert, or_, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import RunOrigin
from app.features.runs.entities import RunScope, Schedule, ScheduleSpec
from app.features.runs.exceptions import RunNotFoundError
from app.features.runs.repositories.repository import upsert_conversation
from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord
from lib.database import GUID
from lib.guid import GUIDContract

_CONVERSATION = table(
    'conversation',
    column('id', GUID()),
    column('channel', Text()),
    column('chat_id', Text()),
    schema='public',
)


def _to_schedule(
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
        creator=f'agent:{record.agent}',
        channel=channel,
        chat=chat,
        rrule=record.rrule,
        timezone=record.time_zone,
        next_run=record.next_run_at or record.dtstart_at,
        executor=record.executor,
        kind=record.kind,
        prompt=record.prompt,
        origin_scope=origin,
        timeout_s=record.timeout_s,
        max_attempts=record.max_attempts,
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
                _CONVERSATION.c.channel,
                _CONVERSATION.c.chat_id,
            )
            .join(
                _CONVERSATION,
                TriggerScheduleRecord.conversation_id == _CONVERSATION.c.id,
            )
            .where(
                _CONVERSATION.c.channel == scope.channel,
                _CONVERSATION.c.chat_id == scope.chat,
                TriggerScheduleRecord.status == 'active',
            )
            .order_by(TriggerScheduleRecord.next_run_at, TriggerScheduleRecord.id),
        )
        return [_to_schedule(record, channel, chat) for record, channel, chat in rows]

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
        conversation_id = await upsert_conversation(
            self.session,
            self.guid,
            scope.channel,
            scope.chat,
            now,
        )
        agent = (
            spec.origin_scope.agent
            if spec.origin_scope is not None
            else scope.creator.removeprefix('agent:') or scope.creator
        )
        values = {
            'agent': agent,
            'rrule': spec.rrule,
            'dtstart_at': spec.start or now.replace(second=0, microsecond=0),
            'time_zone': spec.timezone,
            'executor': spec.executor,
            'kind': spec.kind,
            'prompt': spec.prompt,
            'origin_scope': (
                None
                if spec.origin_scope is None
                else spec.origin_scope.model_dump(mode='json', exclude={'message_id'})
            ),
            'timeout_s': spec.timeout_s,
            'max_attempts': spec.max_attempts,
            'next_run_at': due,
            'updated_at': now,
            'status': 'active',
            'run_count': 0,
        }
        if id is None:
            statement = insert(TriggerScheduleRecord).values(
                id=self.guid.generate(),
                conversation_id=conversation_id,
                created_at=now,
                **values,
            )
        else:
            statement = (
                update(TriggerScheduleRecord)
                .where(
                    TriggerScheduleRecord.id == id,
                    TriggerScheduleRecord.conversation_id == conversation_id,
                )
                .values(**values)
            )
        saved = await self.session.scalar(statement.returning(TriggerScheduleRecord))
        if saved is None:
            raise RunNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )
        return _to_schedule(saved, scope.channel, scope.chat)

    async def delete(self, scope: RunScope, id: UUID) -> None:
        if scope.channel is None or scope.chat is None:
            raise RunNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )
        conversation_id = await self.session.scalar(
            select(_CONVERSATION.c.id).where(
                _CONVERSATION.c.channel == scope.channel,
                _CONVERSATION.c.chat_id == scope.chat,
            ),
        )
        if conversation_id is None:
            raise RunNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )
        removed = await self.session.scalar(
            delete(TriggerScheduleRecord)
            .where(
                TriggerScheduleRecord.id == id,
                TriggerScheduleRecord.conversation_id == conversation_id,
            )
            .returning(TriggerScheduleRecord.id),
        )
        if removed is None:
            raise RunNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )

    async def due(
        self,
        now: datetime,
        executors: Sequence[str],
    ) -> list[tuple[TriggerScheduleRecord, str, str]]:
        target = (
            or_(
                TriggerScheduleRecord.executor.is_(None),
                TriggerScheduleRecord.executor.in_(executors),
            )
            if executors
            else TriggerScheduleRecord.executor.is_(None)
        )
        rows = await self.session.execute(
            select(
                TriggerScheduleRecord,
                _CONVERSATION.c.channel,
                _CONVERSATION.c.chat_id,
            )
            .join(
                _CONVERSATION,
                TriggerScheduleRecord.conversation_id == _CONVERSATION.c.id,
            )
            .where(
                TriggerScheduleRecord.status == 'active',
                TriggerScheduleRecord.next_run_at.is_not(None),
                TriggerScheduleRecord.next_run_at <= now,
                target,
            )
            .order_by(TriggerScheduleRecord.next_run_at, TriggerScheduleRecord.id)
            .limit(100)
            .with_for_update(of=TriggerScheduleRecord, skip_locked=True),
        )
        return [(record, channel, chat) for record, channel, chat in rows]
