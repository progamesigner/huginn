import hashlib
import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.jobs.entities import (
    Attempt,
    AttemptStatus,
    ClaimedAttempt,
    Job,
    JobStatus,
    Lease,
    Outcome,
)
from app.features.jobs.exceptions import (
    AttemptConflictError,
    JobConflictError,
    JobError,
)
from app.features.jobs.sources.sqlalchemy import AttemptRecord, JobRecord
from lib.guid import GUIDContract

# NOTE: PostgreSQL channel a waiting claim listens on for newly claimable jobs
CHANNEL = 'huginn_jobs'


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
        expires_at=record.expires_at,
        idempotency_key=record.idempotency_key,
        origin_channel=record.origin_channel,
        origin_chat=record.origin_chat,
        result=record.result,
        error=record.error,
        created_at=record.created_at,
        finished_at=record.finished_at,
    )


def _to_attempt(record: AttemptRecord) -> Attempt:
    return Attempt(
        id=record.id,
        job_id=record.job_id,
        number=record.number,
        runner=record.runner,
        executor=record.executor,
        status=cast(AttemptStatus, record.status),
        lease_until=record.lease_until,
        deadline=record.deadline,
        error=record.error,
        started_at=record.started_at,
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
        expires_at: datetime | None = None,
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
            'expires_at': expires_at,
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
        if record is not None:
            await self.wake()
            return _to_job(record)

        existing = await self.session.scalar(
            select(JobRecord).where(JobRecord.idempotency_key == idempotency_key),
        )
        if existing is None:
            raise JobError(f'job {idempotency_key!r} vanished while being created')
        # NOTE: the same key with the same request is a retry; anything else is a mistake
        if (existing.kind, list(existing.executors), existing.payload) != (
            kind,
            list(executors),
            payload,
        ):
            raise JobConflictError(
                f'idempotency key {idempotency_key!r} already names job {existing.id}'
                ' with a different kind, executors or payload',
            )
        return _to_job(existing)

    async def wake(self) -> None:
        # NOTE: delivered on commit, so a woken claim sees the row
        await self.session.execute(select(func.pg_notify(CHANNEL, '')))

    async def get(self, id: UUID) -> Job | None:
        record = await self.session.get(JobRecord, id)
        return None if record is None else _to_job(record)

    async def recent(self, limit: int) -> list[Job]:
        records = await self.session.scalars(
            select(JobRecord).order_by(JobRecord.created_at.desc()).limit(limit),
        )
        return [_to_job(record) for record in records]

    async def claim(
        self,
        runner: str,
        executors: Sequence[str],
        now: datetime,
        lease: timedelta,
    ) -> ClaimedAttempt | None:
        job = await self.session.scalar(
            select(JobRecord)
            .where(
                JobRecord.status == 'queued',
                JobRecord.executors.overlap(list(executors)),
                JobRecord.not_before <= now,
                JobRecord.attempt < JobRecord.max_attempts,
                or_(JobRecord.expires_at.is_(None), JobRecord.expires_at > now),
            )
            .order_by(JobRecord.priority.desc(), JobRecord.created_at)
            .limit(1)
            .with_for_update(skip_locked=True),
        )
        if job is None:
            return None

        # NOTE: the job's own order wins over the runner's
        executor = next(name for name in job.executors if name in executors)
        token = secrets.token_urlsafe(32)
        deadline = now + timedelta(seconds=job.timeout_s)
        job.status = 'running'
        job.attempt += 1
        attempt = AttemptRecord(
            id=self.guid.generate(),
            job_id=job.id,
            number=job.attempt,
            runner=runner,
            executor=executor,
            status='running',
            token_hash=hash_token(token),
            lease_until=min(now + lease, deadline),
            deadline=deadline,
            started_at=now,
        )
        self.session.add(attempt)
        await self.session.flush()
        return ClaimedAttempt(
            attempt=_to_attempt(attempt),
            job=_to_job(job),
            token=token,
        )

    async def renew(
        self,
        id: UUID,
        token: str,
        now: datetime,
        lease: timedelta,
    ) -> Lease | None:
        held = await self._held(id, token)
        if held is None:
            return None
        attempt, job = held
        if attempt.status != 'running':
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )
        # NOTE: never past the deadline, so a stuck job times out even while it beats
        attempt.lease_until = min(now + lease, attempt.deadline)
        await self.session.flush()
        return Lease(
            lease_until=attempt.lease_until,
            cancelled=job.status == 'cancelled',
        )

    async def report(
        self,
        id: UUID,
        token: str,
        status: AttemptStatus,
        now: datetime,
        *,
        result: JsonValue = None,
        error: str | None = None,
        retry_after: timedelta | None = None,
    ) -> tuple[Outcome, Job | None] | None:
        """The outcome, and the job if this report failed it for good."""
        held = await self._held(id, token)
        if held is None:
            return None
        attempt, job = held
        if attempt.status != 'running':
            # NOTE: a runner that lost the answer may send the same outcome again
            if attempt.status == status:
                return Outcome(attempt=status, job=cast(JobStatus, job.status)), None
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )

        attempt.status = status
        attempt.error = error
        attempt.finished_at = now
        failed = None
        if job.status == 'cancelled':
            job.finished_at = now
        elif status == 'succeeded':
            job.status = 'succeeded'
            job.result = result
            job.error = None
            job.finished_at = now
        elif retry_after is not None and job.attempt < job.max_attempts:
            job.status = 'queued'
            job.not_before = now + retry_after
            job.error = error
            await self.wake()
        else:
            job.status = 'failed'
            job.result = result
            job.error = error
            job.finished_at = now
            failed = job
        await self.session.flush()
        outcome = Outcome(attempt=status, job=cast(JobStatus, job.status))
        return outcome, None if failed is None else _to_job(failed)

    async def sweep(self, now: datetime) -> list[Job]:
        """End overdue attempts and stale queued jobs; answer the jobs that failed."""
        failed = list[Job]()

        overdue = await self.session.scalars(
            select(AttemptRecord)
            .where(AttemptRecord.status == 'running', AttemptRecord.deadline <= now)
            .with_for_update(skip_locked=True),
        )
        for attempt in overdue:
            job = await self._job(attempt.job_id)
            error = f'attempt {attempt.number} ran past its {job.timeout_s}s timeout'
            self._end(attempt, 'timed_out', error, now)
            if job.status == 'cancelled':
                job.finished_at = now
                continue
            job.status = 'failed'
            job.error = error
            job.finished_at = now
            failed.append(_to_job(job))

        lapsed = await self.session.scalars(
            select(AttemptRecord)
            .where(AttemptRecord.status == 'running', AttemptRecord.lease_until < now)
            .with_for_update(skip_locked=True),
        )
        for attempt in lapsed:
            job = await self._job(attempt.job_id)
            error = f'attempt {attempt.number} lost its lease'
            self._end(attempt, 'lost', error, now)
            if job.status == 'cancelled':
                job.finished_at = now
            elif job.attempt < job.max_attempts:
                job.status = 'queued'
                job.error = error
                await self.wake()
            else:
                job.status = 'failed'
                job.error = 'lease expired with no attempts left'
                job.finished_at = now
                failed.append(_to_job(job))

        stale = await self.session.scalars(
            select(JobRecord)
            .where(JobRecord.status == 'queued', JobRecord.expires_at <= now)
            .with_for_update(skip_locked=True),
        )
        for job in stale:
            job.status = 'failed'
            job.error = 'no runner claimed it before it expired'
            job.finished_at = now
            failed.append(_to_job(job))

        await self.session.flush()
        return failed

    async def running(self, token: str) -> Job | None:
        job = await self.session.scalar(
            select(JobRecord)
            .join(AttemptRecord, AttemptRecord.job_id == JobRecord.id)
            .where(
                AttemptRecord.token_hash == hash_token(token),
                AttemptRecord.status == 'running',
            ),
        )
        return None if job is None else _to_job(job)

    async def cancel(self, id: UUID, now: datetime) -> Job | None:
        record = await self.session.get(JobRecord, id, with_for_update=True)
        if record is None:
            return None
        if record.status == 'queued':
            record.status = 'cancelled'
            record.finished_at = now
        elif record.status == 'running':
            # NOTE: finished once the runner reports or its attempt ends
            record.status = 'cancelled'
        await self.session.flush()
        return _to_job(record)

    async def _held(
        self,
        id: UUID,
        token: str,
    ) -> tuple[AttemptRecord, JobRecord] | None:
        # NOTE: the token is the fence; another attempt's token never matches this id
        attempt = await self.session.scalar(
            select(AttemptRecord)
            .where(
                AttemptRecord.id == id,
                AttemptRecord.token_hash == hash_token(token),
            )
            .with_for_update(),
        )
        if attempt is None:
            return None
        return attempt, await self._job(attempt.job_id)

    async def _job(self, id: UUID) -> JobRecord:
        job = await self.session.get(JobRecord, id, with_for_update=True)
        if job is None:
            raise JobError(f'job {id} vanished under its attempt')
        return job

    @staticmethod
    def _end(
        attempt: AttemptRecord,
        status: AttemptStatus,
        error: str,
        now: datetime,
    ) -> None:
        attempt.status = status
        attempt.error = error
        attempt.finished_at = now
