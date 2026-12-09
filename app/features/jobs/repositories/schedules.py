from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.jobs import JobOrigin
from app.features.jobs.entities import JobScope, Schedule, ScheduleSpec
from app.features.jobs.exceptions import JobNotFoundError
from app.features.jobs.sources.sqlalchemy import ScheduleRecord
from lib.guid import GUIDContract


def _to_schedule(record: ScheduleRecord) -> Schedule:
    origin = (
        None
        if record.origin_scope is None
        else JobOrigin.model_validate(record.origin_scope, strict=False)
    )
    return Schedule(
        id=record.id,
        creator=record.creator,
        channel=record.channel,
        chat=record.chat,
        rrule=record.cron,
        timezone=record.timezone,
        next_run=record.next_run,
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

    @staticmethod
    def _visible(scope: JobScope) -> ColumnElement[bool]:
        return and_(
            ScheduleRecord.channel == scope.channel,
            ScheduleRecord.chat == scope.chat,
        )

    async def for_conversation(self, scope: JobScope) -> list[Schedule]:
        records = await self.session.scalars(
            select(ScheduleRecord)
            .where(self._visible(scope))
            .order_by(ScheduleRecord.next_run, ScheduleRecord.id),
        )
        return [_to_schedule(record) for record in records]

    async def save(
        self,
        scope: JobScope,
        spec: ScheduleSpec,
        due: datetime,
        id: UUID | None,
    ) -> Schedule:
        values = {
            'cron': spec.rrule,
            'timezone': spec.timezone,
            'executor': spec.executor,
            'kind': spec.kind,
            'prompt': spec.prompt,
            'origin_scope': (
                None
                if spec.origin_scope is None
                else spec.origin_scope.model_dump(mode='json')
            ),
            'timeout_s': spec.timeout_s,
            'max_attempts': spec.max_attempts,
            'creator': scope.creator,
            'next_run': due,
        }
        if id is None:
            statement = insert(ScheduleRecord).values(
                id=self.guid.generate(),
                channel=scope.channel,
                chat=scope.chat,
                **values,
            )
        else:
            statement = (
                update(ScheduleRecord)
                .where(
                    ScheduleRecord.id == id,
                    self._visible(scope),
                )
                .values(**values)
            )
        saved = await self.session.scalar(statement.returning(ScheduleRecord))
        if saved is None:
            raise JobNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )
        return _to_schedule(saved)

    async def delete(self, scope: JobScope, id: UUID) -> None:
        removed = await self.session.scalar(
            delete(ScheduleRecord)
            .where(
                ScheduleRecord.id == id,
                self._visible(scope),
            )
            .returning(ScheduleRecord.id),
        )
        if removed is None:
            raise JobNotFoundError(
                f'Schedule {id} does not exist in this conversation.',
            )

    async def due(
        self,
        now: datetime,
        executors: Sequence[str],
    ) -> Sequence[ScheduleRecord]:
        target = (
            or_(
                ScheduleRecord.executor.is_(None),
                ScheduleRecord.executor.in_(executors),
            )
            if executors
            else ScheduleRecord.executor.is_(None)
        )
        rows = await self.session.scalars(
            select(ScheduleRecord)
            .where(
                ScheduleRecord.next_run <= now,
                target,
            )
            .order_by(ScheduleRecord.next_run, ScheduleRecord.id)
            .limit(100)
            .with_for_update(skip_locked=True),
        )
        return rows.all()
