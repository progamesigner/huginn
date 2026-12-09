import hashlib
import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    ColumnElement,
    and_,
    func,
    or_,
    select,
    true,
    tuple_,
    type_coerce,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.jobs import JobOrigin
from app.features.jobs.entities import (
    Attempt,
    AttemptStatus,
    ClaimedAttempt,
    Job,
    JobDetail,
    JobNotify,
    JobScope,
    JobSpec,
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

# NOTE: one PostgreSQL channel; the payload says whether a job queued or finished
CHANNEL = 'huginn_jobs'
type Signal = Literal['queued', 'finished']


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
        created_by=record.created_by,
        origin_channel=record.origin_channel,
        origin_chat=record.origin_chat,
        origin_scope=None
        if record.origin_scope is None
        else JobOrigin.model_validate(record.origin_scope, strict=False),
        notify=cast(JobNotify, record.notify),
        output=record.output,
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


def _visible(scope: JobScope) -> ColumnElement[bool]:
    if scope.unrestricted:
        return true()
    channels = list[ColumnElement[bool]]()
    if scope.channel is not None:
        channels.append(JobRecord.origin_channel == scope.channel)
    if scope.channel_prefix is not None:
        channels.append(
            JobRecord.origin_channel.startswith(scope.channel_prefix, autoescape=True),
        )
    seen = or_(*channels)
    if scope.chat is not None:
        seen = and_(seen, JobRecord.origin_chat == scope.chat)
    return seen


class JobRepository:
    session: AsyncSession
    guid: GUIDContract

    def __init__(self, session: AsyncSession, guid: GUIDContract) -> None:
        self.session = session
        self.guid = guid

    async def create(
        self,
        spec: JobSpec,
        creator: str,
        expires_at: datetime | None,
    ) -> tuple[Job, bool]:
        """The job, and whether this call created it rather than found it."""
        values = {
            'id': self.guid.generate(),
            'kind': spec.kind,
            'executors': list(spec.executors),
            'payload': spec.payload,
            'priority': spec.priority,
            'timeout_s': spec.timeout_s,
            'max_attempts': spec.max_attempts,
            'expires_at': expires_at,
            'idempotency_key': spec.idempotency_key,
            'created_by': creator,
            'origin_channel': spec.origin[0] if spec.origin else None,
            'origin_chat': spec.origin[1] if spec.origin else None,
            'origin_scope': None
            if spec.origin_scope is None
            else spec.origin_scope.model_dump(mode='json'),
            'notify': spec.notify,
        }
        if spec.not_before is not None:
            values['not_before'] = spec.not_before
        inserted = (
            insert(JobRecord)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[JobRecord.created_by, JobRecord.idempotency_key],
            )
            .returning(JobRecord)
        )
        record = (await self.session.execute(inserted)).scalar_one_or_none()
        if record is not None:
            await self.wake('queued')
            return _to_job(record), True

        existing = await self.session.scalar(
            select(JobRecord).where(
                JobRecord.created_by == creator,
                JobRecord.idempotency_key == spec.idempotency_key,
            ),
        )
        if existing is None:
            raise JobError(f'job {spec.idempotency_key!r} vanished while being created')
        # NOTE: the same key with the same request is a retry; anything else is a mistake
        if (existing.kind, list(existing.executors), existing.payload) != (
            spec.kind,
            list(spec.executors),
            spec.payload,
        ):
            raise JobConflictError(
                f'idempotency key {spec.idempotency_key!r} already names job'
                f' {existing.id} with a different kind, executors or payload',
            )
        return _to_job(existing), False

    async def wake(self, signal: Signal) -> None:
        # NOTE: delivered on commit, so a woken waiter sees the row
        await self.session.execute(select(func.pg_notify(CHANNEL, signal)))

    async def page(
        self,
        scope: JobScope,
        *,
        statuses: Sequence[JobStatus] = (),
        kind: str | None = None,
        limit: int = 20,
        before: UUID | None = None,
    ) -> tuple[list[Job], UUID | None]:
        """A page of jobs, newest first, and the cursor for the next page."""
        query = select(JobRecord).where(_visible(scope))
        if statuses:
            query = query.where(JobRecord.status.in_(statuses))
        if kind is not None:
            query = query.where(JobRecord.kind == kind)
        if before is not None:
            cursor = (
                select(JobRecord.created_at, JobRecord.id)
                .where(JobRecord.id == before)
                .subquery()
            )
            query = query.where(
                tuple_(JobRecord.created_at, JobRecord.id)
                < select(cursor.c.created_at, cursor.c.id).scalar_subquery(),
            )
        records = list(
            await self.session.scalars(
                query.order_by(JobRecord.created_at.desc(), JobRecord.id.desc()).limit(
                    limit + 1,
                ),
            ),
        )
        more = len(records) > limit
        jobs = [_to_job(record) for record in records[:limit]]
        return jobs, jobs[-1].id if more else None

    async def detail(self, scope: JobScope, id: UUID) -> JobDetail | None:
        job = await self.session.scalar(
            select(JobRecord).where(JobRecord.id == id, _visible(scope)),
        )
        if job is None:
            return None
        attempts = await self.session.scalars(
            select(AttemptRecord)
            .where(AttemptRecord.job_id == id)
            .order_by(AttemptRecord.number),
        )
        return JobDetail(
            job=_to_job(job),
            attempts=tuple(_to_attempt(attempt) for attempt in attempts),
        )

    async def cancel(self, scope: JobScope, id: UUID, now: datetime) -> Job | None:
        record = await self.session.scalar(
            select(JobRecord)
            .where(JobRecord.id == id, _visible(scope))
            .with_for_update(),
        )
        if record is None:
            return None
        if record.status in {'succeeded', 'failed'}:
            raise JobConflictError(f'job {id} already {record.status}')
        if record.status == 'queued':
            record.status = 'cancelled'
            record.finished_at = now
            await self.wake('finished')
        elif record.status == 'running':
            # NOTE: finished once the runner reports or its attempt ends
            record.status = 'cancelled'
        await self.session.flush()
        return _to_job(record)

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
        output: JsonValue = None,
        error: str | None = None,
        retry_after: timedelta | None = None,
    ) -> tuple[Outcome, Job | None] | None:
        """The outcome, and the job if this report ended it."""
        held = await self._held(id, token)
        if held is None:
            return None
        attempt, job = held
        if attempt.status != 'running':
            # NOTE: a runner that lost the answer may send the same result again
            if attempt.status == status:
                return Outcome(attempt=status, job=cast(JobStatus, job.status)), None
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )

        attempt.status = status
        attempt.error = error
        attempt.finished_at = now
        ended = True
        if job.status == 'cancelled':
            job.output = output
            job.finished_at = now
        elif status == 'succeeded':
            job.status = 'succeeded'
            job.output = output
            job.error = None
            job.finished_at = now
        elif retry_after is not None and job.attempt < job.max_attempts:
            job.status = 'queued'
            job.not_before = now + retry_after
            job.error = error
            ended = False
            await self.wake('queued')
        else:
            job.status = 'failed'
            job.output = output
            job.error = error
            job.finished_at = now
        if ended:
            await self.wake('finished')
        await self.session.flush()
        outcome = Outcome(attempt=status, job=cast(JobStatus, job.status))
        return outcome, _to_job(job) if ended else None

    async def sweep(self, now: datetime) -> list[Job]:
        """End overdue attempts and stale queued jobs; answer the jobs that ended."""
        ended = list[Job]()

        overdue = await self.session.scalars(
            select(AttemptRecord)
            .where(AttemptRecord.status == 'running', AttemptRecord.deadline <= now)
            .with_for_update(skip_locked=True),
        )
        for attempt in overdue:
            job = await self._job(attempt.job_id)
            error = f'attempt {attempt.number} ran past its {job.timeout_s}s timeout'
            self._end(attempt, 'timed_out', error, now)
            if job.status != 'cancelled':
                job.status = 'failed'
                job.error = error
            job.finished_at = now
            ended.append(_to_job(job))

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
                ended.append(_to_job(job))
            elif job.attempt < job.max_attempts:
                job.status = 'queued'
                job.error = error
                await self.wake('queued')
            else:
                job.status = 'failed'
                job.error = 'lease expired with no attempts left'
                job.finished_at = now
                ended.append(_to_job(job))

        stale = await self.session.scalars(
            select(JobRecord)
            .where(JobRecord.status == 'queued', JobRecord.expires_at <= now)
            .with_for_update(skip_locked=True),
        )
        for job in stale:
            job.status = 'failed'
            job.error = 'no runner claimed it before it expired'
            job.finished_at = now
            ended.append(_to_job(job))

        if ended:
            await self.wake('finished')
        await self.session.flush()
        return ended

    async def last_session(
        self,
        creator: str,
        channel: str,
        chat: str,
        executor: str,
    ) -> str | None:
        """The session the latest turn of this agent and chat reported, however it ended."""
        output = await self.session.scalar(
            select(JobRecord.output)
            .where(
                JobRecord.kind == 'turn',
                # NOTE: a failed or cut-off turn still left its work in the session
                func.jsonb_typeof(type_coerce(JobRecord.output, JSONB)['session'])
                == 'string',
                JobRecord.created_by == creator,
                JobRecord.origin_channel == channel,
                JobRecord.origin_chat == chat,
                JobRecord.executors == [executor],
            )
            .order_by(JobRecord.created_at.desc(), JobRecord.id.desc())
            .limit(1),
        )
        session = output.get('session') if isinstance(output, dict) else None
        return session if isinstance(session, str) else None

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
