import hashlib
import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.jobs.entities import ClaimedJob, Job, JobStatus
from app.features.jobs.exceptions import JobError
from app.features.jobs.sources.sqlalchemy import JobRecord
from lib.guid import GUIDContract


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _to_job(record: JobRecord) -> Job:
    return Job(
        id=record.id,
        kind=record.kind,
        executors=tuple(record.executors),
        payload=record.payload,
        priority=record.priority,
        timeout_s=record.timeout_s,
        status=cast(JobStatus, record.status),
        attempt=record.attempt,
        max_attempts=record.max_attempts,
        not_before=record.not_before,
        idempotency_key=record.idempotency_key,
        claimed_by=record.claimed_by,
        lease_until=record.lease_until,
        origin_channel=record.origin_channel,
        origin_chat=record.origin_chat,
        result=record.result,
        error=record.error,
        created_at=record.created_at,
        finished_at=record.finished_at,
    )


class JobRepository:
    session: AsyncSession
    guid: GUIDContract

    def __init__(self, session: AsyncSession, guid: GUIDContract) -> None:
        self.session = session
        self.guid = guid

    async def create(
        self,
        kind: str,
        executors: Sequence[str],
        payload: JsonValue,
        *,
        timeout_s: int,
        max_attempts: int,
        priority: int = 0,
        not_before: datetime | None = None,
        idempotency_key: str | None = None,
        origin: tuple[str, str] | None = None,
    ) -> Job:
        values = {
            'id': self.guid.generate(),
            'kind': kind,
            'executors': list(executors),
            'payload': payload,
            'priority': priority,
            'timeout_s': timeout_s,
            'max_attempts': max_attempts,
            'idempotency_key': idempotency_key,
            'origin_channel': origin[0] if origin else None,
            'origin_chat': origin[1] if origin else None,
        }
        if not_before is not None:
            values['not_before'] = not_before
        inserted = (
            insert(JobRecord)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[JobRecord.idempotency_key])
            .returning(JobRecord)
        )
        record = (await self.session.execute(inserted)).scalar_one_or_none()
        if record is None:
            # NOTE: the key already names a job; creating it again is the same request
            record = await self.session.scalar(
                select(JobRecord).where(JobRecord.idempotency_key == idempotency_key),
            )
        if record is None:
            raise JobError(f'job {idempotency_key!r} vanished while being created')
        return _to_job(record)

    async def get(self, id: UUID) -> Job | None:
        record = await self.session.get(JobRecord, id)
        return None if record is None else _to_job(record)

    async def recent(self, limit: int) -> list[Job]:
        records = await self.session.scalars(
            select(JobRecord).order_by(JobRecord.created_at.desc()).limit(limit),
        )
        return [_to_job(record) for record in records]

    async def expire(self, now: datetime) -> None:
        """Fail running jobs whose lease lapsed with no attempts left."""
        await self.session.execute(
            update(JobRecord)
            .where(
                JobRecord.status == 'running',
                JobRecord.lease_until < now,
                JobRecord.attempt >= JobRecord.max_attempts,
            )
            .values(
                status='failed',
                error='lease expired with no attempts left',
                finished_at=now,
                token_hash=None,
            ),
        )

    async def claim(
        self,
        executors: Sequence[str],
        now: datetime,
        lease: timedelta,
    ) -> ClaimedJob | None:
        record = await self.session.scalar(
            select(JobRecord)
            .where(
                JobRecord.executors.overlap(list(executors)),
                JobRecord.not_before <= now,
                JobRecord.attempt < JobRecord.max_attempts,
                or_(
                    JobRecord.status == 'queued',
                    and_(JobRecord.status == 'running', JobRecord.lease_until < now),
                ),
            )
            .order_by(JobRecord.priority.desc(), JobRecord.created_at)
            .limit(1)
            .with_for_update(skip_locked=True),
        )
        if record is None:
            return None

        # NOTE: the job's own order wins over the runner's
        executor = next(name for name in record.executors if name in executors)
        token = secrets.token_urlsafe(32)
        record.status = 'running'
        record.attempt += 1
        record.claimed_by = executor
        record.lease_until = now + lease
        record.token_hash = hash_token(token)
        await self.session.flush()
        return ClaimedJob(job=_to_job(record), executor=executor, token=token)

    async def by_token(self, token: str) -> Job | None:
        record = await self.session.scalar(
            select(JobRecord).where(JobRecord.token_hash == hash_token(token)),
        )
        return None if record is None else _to_job(record)

    async def heartbeat(
        self,
        id: UUID,
        token: str,
        now: datetime,
        lease: timedelta,
    ) -> Job | None:
        record = await self._held(id, token)
        if record is None:
            return None
        if record.status == 'running':
            record.lease_until = now + lease
            await self.session.flush()
        return _to_job(record)

    async def finish(
        self,
        id: UUID,
        token: str,
        status: JobStatus,
        now: datetime,
        *,
        result: JsonValue = None,
        error: str | None = None,
    ) -> Job | None:
        record = await self._held(id, token)
        if record is None or record.status not in {'running', 'cancelled'}:
            return None
        if record.status == 'running':
            record.status = status
        record.result = result
        record.error = error
        record.finished_at = now
        record.lease_until = None
        await self.session.flush()
        return _to_job(record)

    async def cancel(self, id: UUID, now: datetime) -> Job | None:
        record = await self.session.get(JobRecord, id, with_for_update=True)
        if record is None:
            return None
        if record.status in {'queued', 'running'}:
            record.status = 'cancelled'
            if record.attempt == 0 or record.lease_until is None:
                record.finished_at = now
            await self.session.flush()
        return _to_job(record)

    async def _held(self, id: UUID, token: str) -> JobRecord | None:
        # NOTE: the token is the fence; a stale attempt's token no longer matches
        return await self.session.scalar(
            select(JobRecord)
            .where(JobRecord.id == id, JobRecord.token_hash == hash_token(token))
            .with_for_update(),
        )
