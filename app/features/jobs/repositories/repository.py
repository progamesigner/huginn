import hashlib
import secrets
from collections import defaultdict
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    column,
    exists,
    extract,
    func,
    literal,
    or_,
    select,
    table,
    true,
    tuple_,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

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
    SessionMode,
    Steer,
)
from app.features.jobs.exceptions import (
    AttemptConflictError,
    JobConflictError,
    JobError,
)
from app.features.jobs.sources.sqlalchemy import (
    AgentRunAttemptRecord,
    AgentRunExecutorRecord,
    AgentRunRecord,
    AgentRunSteerRecord,
)
from lib.database import GUID, Timestamp
from lib.guid import GUIDContract

# NOTE: one PostgreSQL channel; the payload says whether a job queued or finished
CHANNEL = 'huginn_jobs'
type Signal = Literal['queued', 'finished']

_CONVERSATION = table(
    'conversation',
    column('id', GUID()),
    column('channel', Text()),
    column('chat_id', Text()),
    column('created_at', Timestamp()),
    column('updated_at', Timestamp()),
    schema='public',
)


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def upsert_conversation(
    session: AsyncSession,
    guid: GUIDContract,
    channel: str,
    chat: str,
) -> UUID:
    now = datetime.now(UTC)
    await session.execute(
        insert(_CONVERSATION)
        .values(
            id=guid.generate(),
            channel=channel,
            chat_id=chat,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=['channel', 'chat_id']),
    )
    conversation_id = await session.scalar(
        select(_CONVERSATION.c.id).where(
            _CONVERSATION.c.channel == channel,
            _CONVERSATION.c.chat_id == chat,
        ),
    )
    if not isinstance(conversation_id, UUID):
        raise JobError(f'conversation {channel}:{chat} vanished during upsert')
    return conversation_id


def _to_job(
    record: AgentRunRecord,
    executors: Sequence[str],
    origin: tuple[str, str] | None,
) -> Job:
    return Job(
        id=record.id,
        kind=record.kind,
        executors=tuple(executors),
        payload=record.payload,
        priority=record.priority,
        timeout_s=record.timeout_s,
        claim_timeout_s=record.claim_timeout_s,
        status=cast(JobStatus, record.status),
        attempt=record.attempt_count,
        max_attempts=record.max_attempts,
        not_before=record.not_before_at,
        expires_at=record.expires_at,
        idempotency_key=record.idempotency_key,
        created_by=record.created_by,
        origin_channel=origin[0] if origin else None,
        origin_chat=(origin[1] or None) if origin else None,
        origin_scope=None
        if record.origin_scope is None
        else JobOrigin.model_validate(record.origin_scope, strict=False),
        notify=cast(JobNotify, record.notify_policy),
        session_mode=cast(SessionMode, record.session_mode),
        workspace_key=record.workspace_key,
        output=record.output,
        error=record.error,
        created_at=record.created_at,
        finished_at=record.finished_at,
    )


def _to_attempt(record: AgentRunAttemptRecord) -> Attempt:
    return Attempt(
        id=record.id,
        run_id=record.agent_run_id,
        number=record.number,
        runner=record.runner,
        executor=record.executor,
        status=cast(AttemptStatus, record.status),
        lease_until=record.lease_until,
        deadline=record.deadline_at,
        error=record.error,
        started_at=record.started_at,
        finished_at=record.finished_at,
    )


def _first_due(
    order: Sequence[str],
    offered: Collection[str],
    cooled: Collection[str],
    waited: timedelta,
    window: timedelta,
) -> str:
    ahead = 0
    for executor in order:
        if executor in cooled:
            continue
        if executor in offered and ahead * window <= waited:
            return executor
        ahead += 1
    raise JobError('the claimed job has no executor this runner may take')


def _to_steer(record: AgentRunSteerRecord) -> Steer:
    return Steer(id=record.id, text=record.text, created_at=record.created_at)


def _visible(scope: JobScope) -> ColumnElement[bool]:
    if scope.unrestricted:
        return true()
    channels = list[ColumnElement[bool]]()
    if scope.channel is not None:
        channels.append(_CONVERSATION.c.channel == scope.channel)
    if scope.channel_prefix is not None:
        channels.append(
            _CONVERSATION.c.channel.startswith(scope.channel_prefix, autoescape=True),
        )
    seen = or_(*channels)
    if scope.chat is not None:
        seen = and_(seen, _CONVERSATION.c.chat_id == scope.chat)
    return seen


class JobRepository:
    session: AsyncSession
    guid: GUIDContract

    def __init__(self, session: AsyncSession, guid: GUIDContract) -> None:
        self.session = session
        self.guid = guid

    async def _executors_for(self, run_ids: Sequence[UUID]) -> dict[UUID, list[str]]:
        if not run_ids:
            return {}
        rows = await self.session.execute(
            select(
                AgentRunExecutorRecord.agent_run_id,
                AgentRunExecutorRecord.executor,
            )
            .where(AgentRunExecutorRecord.agent_run_id.in_(run_ids))
            .order_by(
                AgentRunExecutorRecord.agent_run_id,
                AgentRunExecutorRecord.position,
            ),
        )
        grouped = defaultdict[UUID, list[str]](list)
        for run_id, executor in rows:
            grouped[run_id].append(executor)
        return dict(grouped)

    async def _origins_for(
        self,
        conversation_ids: Sequence[UUID],
    ) -> dict[UUID, tuple[str, str]]:
        if not conversation_ids:
            return {}
        rows = await self.session.execute(
            select(
                _CONVERSATION.c.id,
                _CONVERSATION.c.channel,
                _CONVERSATION.c.chat_id,
            ).where(_CONVERSATION.c.id.in_(conversation_ids)),
        )
        return {conv_id: (channel, chat) for conv_id, channel, chat in rows}

    async def _hydrate(self, records: Sequence[AgentRunRecord]) -> list[Job]:
        if not records:
            return []
        run_ids = [record.id for record in records]
        conv_ids = [
            record.conversation_id
            for record in records
            if record.conversation_id is not None
        ]
        executors = await self._executors_for(run_ids)
        origins = await self._origins_for(conv_ids)
        return [
            _to_job(
                record,
                executors.get(record.id, ()),
                origins.get(record.conversation_id)
                if record.conversation_id is not None
                else None,
            )
            for record in records
        ]

    async def _hydrate_one(self, record: AgentRunRecord) -> Job:
        return (await self._hydrate([record]))[0]

    async def create(
        self,
        spec: JobSpec,
        creator: str,
        expires_at: datetime | None,
    ) -> tuple[Job, bool]:
        """The job, and whether this call created it rather than found it."""
        run_id = self.guid.generate()
        now = datetime.now(UTC)
        conversation_id = None
        if spec.origin and spec.origin[0]:
            conversation_id = await upsert_conversation(
                self.session,
                self.guid,
                spec.origin[0],
                spec.origin[1] or '',
            )
        agent = (
            spec.origin_scope.agent
            if spec.origin_scope is not None
            else creator.removeprefix('agent:') or creator
        )
        prompt = (
            spec.payload.get('prompt', '')
            if isinstance(spec.payload, dict)
            and isinstance(spec.payload.get('prompt'), str)
            else ''
        )
        # NOTE: an HTTP run with no chat sits in its key's blank chat, which is no
        # conversation to share, so it is isolated too
        chat = spec.origin[1] if spec.origin else None
        workspace_key = (
            f'conv:{conversation_id}'
            if conversation_id is not None and chat and spec.session_mode == 'shared'
            else f'run:{run_id}'
        )
        values = {
            'id': run_id,
            'conversation_id': conversation_id,
            'agent': agent,
            'runtime_kind': 'runner',
            'kind': spec.kind,
            'session_mode': spec.session_mode,
            'priority': spec.priority,
            'workspace_key': workspace_key,
            'prompt': prompt,
            'payload': spec.payload,
            'origin_scope': None
            if spec.origin_scope is None
            else spec.origin_scope.model_dump(mode='json'),
            'notify_policy': spec.notify,
            'timeout_s': spec.timeout_s,
            'claim_timeout_s': spec.claim_timeout_s,
            'max_attempts': spec.max_attempts,
            'expires_at': expires_at,
            'idempotency_key': spec.idempotency_key,
            'created_by': creator,
            'created_at': now,
            'updated_at': now,
        }
        if spec.not_before is not None:
            values['not_before_at'] = spec.not_before
        inserted = (
            insert(AgentRunRecord)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[
                    AgentRunRecord.created_by,
                    AgentRunRecord.idempotency_key,
                ],
            )
            .returning(AgentRunRecord)
        )
        record = (await self.session.execute(inserted)).scalar_one_or_none()
        if record is not None:
            for position, executor in enumerate(spec.executors, start=1):
                self.session.add(
                    AgentRunExecutorRecord(
                        id=self.guid.generate(),
                        agent_run_id=record.id,
                        position=position,
                        executor=executor,
                    ),
                )
            await self.session.flush()
            await self.wake('queued')
            origin = (spec.origin[0], spec.origin[1] or '') if spec.origin else None
            return _to_job(record, spec.executors, origin), True

        existing = await self.session.scalar(
            select(AgentRunRecord).where(
                AgentRunRecord.created_by == creator,
                AgentRunRecord.idempotency_key == spec.idempotency_key,
            ),
        )
        if existing is None:
            raise JobError(f'job {spec.idempotency_key!r} vanished while being created')
        existing_executors = (await self._executors_for([existing.id])).get(
            existing.id,
            [],
        )
        # NOTE: the same key with the same request is a retry; anything else is a mistake
        if (existing.kind, existing_executors, existing.payload) != (
            spec.kind,
            list(spec.executors),
            spec.payload,
        ):
            raise JobConflictError(
                f'idempotency key {spec.idempotency_key!r} already names job'
                f' {existing.id} with a different kind, executors or payload',
            )
        return await self._hydrate_one(existing), False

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
        query = (
            select(AgentRunRecord)
            .outerjoin(
                _CONVERSATION,
                AgentRunRecord.conversation_id == _CONVERSATION.c.id,
            )
            .where(AgentRunRecord.runtime_kind == 'runner', _visible(scope))
        )
        if statuses:
            query = query.where(AgentRunRecord.status.in_(statuses))
        if kind is not None:
            query = query.where(AgentRunRecord.kind == kind)
        if before is not None:
            cursor = (
                select(AgentRunRecord.created_at, AgentRunRecord.id)
                .where(AgentRunRecord.id == before)
                .subquery()
            )
            query = query.where(
                tuple_(AgentRunRecord.created_at, AgentRunRecord.id)
                < select(cursor.c.created_at, cursor.c.id).scalar_subquery(),
            )
        records = list(
            await self.session.scalars(
                query.order_by(
                    AgentRunRecord.created_at.desc(),
                    AgentRunRecord.id.desc(),
                ).limit(limit + 1),
            ),
        )
        more = len(records) > limit
        jobs = await self._hydrate(records[:limit])
        return jobs, jobs[-1].id if more else None

    async def detail(self, scope: JobScope, id: UUID) -> JobDetail | None:
        job = await self.session.scalar(
            select(AgentRunRecord)
            .outerjoin(
                _CONVERSATION,
                AgentRunRecord.conversation_id == _CONVERSATION.c.id,
            )
            .where(AgentRunRecord.id == id, _visible(scope)),
        )
        if job is None:
            return None
        attempts = await self.session.scalars(
            select(AgentRunAttemptRecord)
            .where(AgentRunAttemptRecord.agent_run_id == id)
            .order_by(AgentRunAttemptRecord.number),
        )
        return JobDetail(
            run=await self._hydrate_one(job),
            attempts=tuple(_to_attempt(attempt) for attempt in attempts),
        )

    async def _visible_for_update(
        self,
        scope: JobScope,
        id: UUID,
    ) -> AgentRunRecord | None:
        return await self.session.scalar(
            select(AgentRunRecord)
            .outerjoin(
                _CONVERSATION,
                AgentRunRecord.conversation_id == _CONVERSATION.c.id,
            )
            .where(AgentRunRecord.id == id, _visible(scope))
            .with_for_update(of=AgentRunRecord),
        )

    async def cancel(self, scope: JobScope, id: UUID, now: datetime) -> Job | None:
        record = await self._visible_for_update(scope, id)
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
        return await self._hydrate_one(record)

    async def claim(
        self,
        runner: str,
        executors: Sequence[str],
        now: datetime,
        lease: timedelta,
        cooled: Collection[str] = (),
    ) -> ClaimedAttempt | None:
        """Claim for one of `executors`, none of which may be in `cooled`."""
        mine = aliased(AgentRunExecutorRecord)
        ahead = aliased(AgentRunExecutorRecord)
        # NOTE: each usable executor ahead of this one holds it back one claim window
        waiting_ahead = (
            select(func.count())
            .where(
                ahead.agent_run_id == mine.agent_run_id,
                ahead.position < mine.position,
                ahead.executor.not_in(list(cooled)) if cooled else true(),
            )
            .scalar_subquery()
        )
        waited = extract(
            'epoch',
            literal(now, Timestamp()) - AgentRunRecord.not_before_at,
        )
        has_executor = exists(
            select(1).where(
                mine.agent_run_id == AgentRunRecord.id,
                mine.executor.in_(list(executors)),
                waiting_ahead * AgentRunRecord.claim_timeout_s <= waited,
            ),
        )
        job = await self.session.scalar(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.runtime_kind == 'runner',
                AgentRunRecord.status == 'queued',
                has_executor,
                AgentRunRecord.not_before_at <= now,
                AgentRunRecord.attempt_count < AgentRunRecord.max_attempts,
                or_(
                    AgentRunRecord.expires_at.is_(None),
                    AgentRunRecord.expires_at > now,
                ),
            )
            .order_by(AgentRunRecord.priority.desc(), AgentRunRecord.created_at)
            .limit(1)
            .with_for_update(skip_locked=True),
        )
        if job is None:
            return None

        run_executors = (await self._executors_for([job.id])).get(job.id, [])
        # NOTE: the job's own order wins over the runner's
        executor = _first_due(
            run_executors,
            executors,
            cooled,
            now - job.not_before_at,
            timedelta(seconds=job.claim_timeout_s),
        )
        token = secrets.token_urlsafe(32)
        deadline = now + timedelta(seconds=job.timeout_s)
        job.status = 'running'
        job.attempt_count += 1
        attempt = AgentRunAttemptRecord(
            id=self.guid.generate(),
            agent_run_id=job.id,
            number=job.attempt_count,
            runner=runner,
            executor=executor,
            status='running',
            token_hash=hash_token(token),
            lease_until=min(now + lease, deadline),
            deadline_at=deadline,
            started_at=now,
        )
        self.session.add(attempt)
        await self.session.flush()
        return ClaimedAttempt(
            attempt=_to_attempt(attempt),
            run=await self._hydrate_one(job),
            token=token,
        )

    async def renew(
        self,
        id: UUID,
        token: str,
        now: datetime,
        lease: timedelta,
        consumed: Sequence[UUID] = (),
    ) -> tuple[Lease, UUID] | None:
        """The renewed lease, and the run it is for."""
        held = await self._held(id, token)
        if held is None:
            return None
        attempt, job = held
        if attempt.status != 'running':
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )
        # NOTE: never past the deadline, so a stuck job times out even while it beats
        attempt.lease_until = min(now + lease, attempt.deadline_at)
        if consumed:
            # NOTE: scoped to this run, so one run's token cannot ack another's steers
            await self.session.execute(
                update(AgentRunSteerRecord)
                .where(
                    AgentRunSteerRecord.agent_run_id == job.id,
                    AgentRunSteerRecord.id.in_(list(consumed)),
                    AgentRunSteerRecord.consumed_at.is_(None),
                )
                .values(consumed_at=now),
            )
        await self.session.flush()
        renewed = Lease(
            lease_until=attempt.lease_until,
            cancelled=job.status == 'cancelled',
            steers=tuple(await self.pending_steers(job.id)),
        )
        return renewed, job.id

    async def steer(
        self,
        scope: JobScope,
        id: UUID,
        text: str,
        account: UUID | None,
        now: datetime,
    ) -> Steer | None:
        record = await self._visible_for_update(scope, id)
        if record is None:
            return None
        if record.status not in {'queued', 'running'}:
            raise JobConflictError(f'job {id} already {record.status}')
        steer = AgentRunSteerRecord(
            id=self.guid.generate(),
            agent_run_id=id,
            account_id=account,
            text=text,
            created_at=now,
        )
        self.session.add(steer)
        await self.session.flush()
        return _to_steer(steer)

    async def pending_steers(self, run: UUID) -> list[Steer]:
        records = await self.session.scalars(
            select(AgentRunSteerRecord)
            .where(
                AgentRunSteerRecord.agent_run_id == run,
                AgentRunSteerRecord.consumed_at.is_(None),
            )
            .order_by(AgentRunSteerRecord.created_at, AgentRunSteerRecord.id),
        )
        return [_to_steer(record) for record in records]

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
    ) -> tuple[Outcome, Job | None, Job | None] | None:
        """The outcome, the job if this report ended it, and the job if it changed."""
        held = await self._held(id, token)
        if held is None:
            return None
        attempt, job = held
        if attempt.status != 'running':
            # NOTE: a runner that lost the answer may send the same result again
            if attempt.status == status:
                outcome = Outcome(attempt=status, run=cast(JobStatus, job.status))
                return outcome, None, None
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
        elif retry_after is not None and job.attempt_count < job.max_attempts:
            job.status = 'queued'
            job.not_before_at = now + retry_after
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
        outcome = Outcome(attempt=status, run=cast(JobStatus, job.status))
        run = await self._hydrate_one(job)
        return outcome, run if ended else None, run

    async def sweep(self, now: datetime) -> list[Job]:
        ended = list[AgentRunRecord]()

        overdue = await self.session.scalars(
            select(AgentRunAttemptRecord)
            .where(
                AgentRunAttemptRecord.status == 'running',
                AgentRunAttemptRecord.deadline_at <= now,
            )
            .with_for_update(skip_locked=True),
        )
        for attempt in overdue:
            job = await self._job(attempt.agent_run_id)
            error = f'attempt {attempt.number} ran past its {job.timeout_s}s timeout'
            self._end(attempt, 'timed_out', error, now)
            if job.status != 'cancelled':
                job.status = 'failed'
                job.error = error
            job.finished_at = now
            ended.append(job)

        lapsed = await self.session.scalars(
            select(AgentRunAttemptRecord)
            .where(
                AgentRunAttemptRecord.status == 'running',
                AgentRunAttemptRecord.lease_until < now,
            )
            .with_for_update(skip_locked=True),
        )
        for attempt in lapsed:
            job = await self._job(attempt.agent_run_id)
            error = f'attempt {attempt.number} lost its lease'
            self._end(attempt, 'lost', error, now)
            if job.status == 'cancelled':
                job.finished_at = now
                ended.append(job)
            elif job.attempt_count < job.max_attempts:
                job.status = 'queued'
                job.error = error
                await self.wake('queued')
            else:
                job.status = 'failed'
                job.error = 'lease expired with no attempts left'
                job.finished_at = now
                ended.append(job)

        stale = await self.session.scalars(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.runtime_kind == 'runner',
                AgentRunRecord.status == 'queued',
                AgentRunRecord.expires_at <= now,
            )
            .with_for_update(skip_locked=True),
        )
        for job in stale:
            job.status = 'failed'
            job.error = 'no runner claimed it before it expired'
            job.finished_at = now
            ended.append(job)

        if ended:
            await self.wake('finished')
        await self.session.flush()
        return await self._hydrate(ended)

    async def last_session(
        self,
        creator: str,
        channel: str,
        chat: str,
        executor: str,
    ) -> str | None:
        """The session the latest turn of this agent and chat reported, however it ended."""
        output = await self.session.scalar(
            select(AgentRunRecord.output)
            .join(
                _CONVERSATION,
                AgentRunRecord.conversation_id == _CONVERSATION.c.id,
            )
            .join(
                AgentRunExecutorRecord,
                AgentRunExecutorRecord.agent_run_id == AgentRunRecord.id,
            )
            .where(
                AgentRunRecord.kind == 'turn',
                # NOTE: a failed or cut-off turn still left its work in the session
                func.jsonb_typeof(type_coerce(AgentRunRecord.output, JSONB)['session'])
                == 'string',
                AgentRunRecord.created_by == creator,
                _CONVERSATION.c.channel == channel,
                _CONVERSATION.c.chat_id == chat,
                AgentRunExecutorRecord.executor == executor,
            )
            .order_by(AgentRunRecord.created_at.desc(), AgentRunRecord.id.desc())
            .limit(1),
        )
        session = output.get('session') if isinstance(output, dict) else None
        return session if isinstance(session, str) else None

    async def holding(self, id: UUID, token: str) -> tuple[Attempt, Job] | None:
        """The running attempt this token holds, with its run."""
        attempt = await self.session.scalar(
            select(AgentRunAttemptRecord).where(
                AgentRunAttemptRecord.id == id,
                AgentRunAttemptRecord.token_hash == hash_token(token),
            ),
        )
        if attempt is None:
            return None
        if attempt.status != 'running':
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )
        job = await self.session.get(AgentRunRecord, attempt.agent_run_id)
        if job is None:
            raise JobError(f'job {attempt.agent_run_id} vanished under its attempt')
        return _to_attempt(attempt), await self._hydrate_one(job)

    async def route(self, id: UUID, token: str) -> tuple[str, list[str]] | None:
        """The executor this attempt runs on, and its run's executors in order."""
        attempt = await self.session.scalar(
            select(AgentRunAttemptRecord).where(
                AgentRunAttemptRecord.id == id,
                AgentRunAttemptRecord.token_hash == hash_token(token),
            ),
        )
        if attempt is None:
            return None
        order = await self._executors_for([attempt.agent_run_id])
        return attempt.executor, order.get(attempt.agent_run_id, [])

    async def running(self, token: str) -> Job | None:
        job = await self.session.scalar(
            select(AgentRunRecord)
            .join(
                AgentRunAttemptRecord,
                AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
            )
            .where(
                AgentRunAttemptRecord.token_hash == hash_token(token),
                AgentRunAttemptRecord.status == 'running',
            ),
        )
        return None if job is None else await self._hydrate_one(job)

    async def _held(
        self,
        id: UUID,
        token: str,
    ) -> tuple[AgentRunAttemptRecord, AgentRunRecord] | None:
        # NOTE: the token is the fence; another attempt's token never matches this id
        attempt = await self.session.scalar(
            select(AgentRunAttemptRecord)
            .where(
                AgentRunAttemptRecord.id == id,
                AgentRunAttemptRecord.token_hash == hash_token(token),
            )
            .with_for_update(),
        )
        if attempt is None:
            return None
        return attempt, await self._job(attempt.agent_run_id)

    async def _job(self, id: UUID) -> AgentRunRecord:
        job = await self.session.get(AgentRunRecord, id, with_for_update=True)
        if job is None:
            raise JobError(f'job {id} vanished under its attempt')
        return job

    @staticmethod
    def _end(
        attempt: AgentRunAttemptRecord,
        status: AttemptStatus,
        error: str,
        now: datetime,
    ) -> None:
        attempt.status = status
        attempt.error = error
        attempt.finished_at = now
