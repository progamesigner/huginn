import hashlib
import re
import secrets
from collections import defaultdict
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Literal, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    ColumnElement,
    Text,
    and_,
    column,
    delete,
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

from app.contracts.runs import RUN_CHANNEL, LocalOutcome, RunOrigin, RunSteer
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Interaction
from app.features.runs.entities import (
    TURN,
    Attempt,
    AttemptStatus,
    ClaimedAttempt,
    Lease,
    Outcome,
    Run,
    RunDetail,
    RunNotify,
    RunRuntime,
    RunScope,
    RunSpec,
    RunStatus,
    SessionMode,
    Steer,
)
from app.features.runs.exceptions import (
    AttemptConflictError,
    RunConflictError,
    RunError,
)
from app.features.runs.sources.sqlalchemy import (
    AgentRunAttemptRecord,
    AgentRunExecutorRecord,
    AgentRunRecord,
    AgentRunSteerRecord,
)
from lib.database import GUID, Timestamp
from lib.guid import GUIDContract, parse_guid

type Signal = Literal['queued', 'finished']
# NOTE: past its timeout a turn still records and tidies its chat before it ends its run
LOCAL_GRACE_S = 60
# NOTE: a finished chat turn is only worth listing for a while; its words live in the chat
TURN_RETENTION = timedelta(days=7)
PRUNE_BATCH = 500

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


def _requeue(run: AgentRunRecord, due: datetime, executors: int) -> None:
    """Queue the run again from `due`, with a fresh window per executor to claim it."""
    run.status = 'queued'
    run.not_before_at = due
    # NOTE: the expiry bounds the wait for a claim, not the time earlier attempts spent working
    if run.expires_at is not None:
        window = due + timedelta(seconds=run.claim_timeout_s) * max(executors, 1)
        run.expires_at = max(run.expires_at, window)


async def upsert_conversation(
    session: AsyncSession,
    guid: GUIDContract,
    channel: str,
    chat: str,
    now: datetime,
) -> UUID:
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
        raise RunError(f'conversation {channel}:{chat} vanished during upsert')
    return conversation_id


def _to_run(
    record: AgentRunRecord,
    executors: Sequence[str],
    origin: tuple[str, str] | None,
) -> Run:
    return Run(
        id=record.id,
        kind=record.kind,
        runtime=cast(RunRuntime, record.runtime_kind),
        executors=tuple(executors),
        payload=record.payload,
        priority=record.priority,
        timeout_s=record.timeout_s,
        claim_timeout_s=record.claim_timeout_s,
        status=cast(RunStatus, record.status),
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
        else RunOrigin.model_validate(record.origin_scope, strict=False),
        notify=cast(RunNotify, record.notify_policy),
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
    raise RunError('the claimed run has no executor this runner may take')


def _to_steer(record: AgentRunSteerRecord) -> Steer:
    return Steer(id=record.id, text=record.text, created_at=record.created_at)


def _visible(scope: RunScope) -> ColumnElement[bool]:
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


class RunRepository:
    session: AsyncSession
    guid: GUIDContract

    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        interactions: InteractionServiceContract | None = None,
    ) -> None:
        self.interactions = interactions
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

    async def _hydrate(self, records: Sequence[AgentRunRecord]) -> list[Run]:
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
            _to_run(
                record,
                executors.get(record.id, ()),
                origins.get(record.conversation_id)
                if record.conversation_id is not None
                else None,
            )
            for record in records
        ]

    async def _hydrate_one(self, record: AgentRunRecord) -> Run:
        return (await self._hydrate([record]))[0]

    async def create(
        self,
        spec: RunSpec,
        creator: str,
        expires_at: datetime | None,
        now: datetime,
    ) -> tuple[Run, bool]:
        """The run, and whether this call created it rather than found it."""
        run_id = self.guid.generate()
        conversation_id = None
        if spec.origin and spec.origin[0]:
            conversation_id = await upsert_conversation(
                self.session,
                self.guid,
                spec.origin[0],
                spec.origin[1] or '',
                now,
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
        # NOTE: an HTTP run with no chat sits in its key's blank chat, so it is isolated too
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
            'resumes': spec.resumes,
            'priority': spec.priority,
            'workspace_key': workspace_key,
            'prompt': prompt,
            'payload': spec.payload,
            'origin_scope': None
            if spec.origin_scope is None
            else spec.origin_scope.model_dump(mode='json'),
            'depth': 0 if spec.origin_scope is None else spec.origin_scope.depth,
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
        values['not_before_at'] = spec.not_before or now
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
            return _to_run(record, spec.executors, origin), True

        existing = await self.session.scalar(
            select(AgentRunRecord).where(
                AgentRunRecord.created_by == creator,
                AgentRunRecord.idempotency_key == spec.idempotency_key,
            ),
        )
        if existing is None:
            raise RunError(f'run {spec.idempotency_key!r} vanished while being created')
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
            raise RunConflictError(
                f'idempotency key {spec.idempotency_key!r} already names run'
                f' {existing.id} with a different kind, executors or payload',
            )
        return await self._hydrate_one(existing), False

    async def wake(self, signal: Signal) -> None:
        # NOTE: delivered on commit, so a woken waiter sees the row
        await self.session.execute(select(func.pg_notify(RUN_CHANNEL, signal)))

    async def page(
        self,
        scope: RunScope,
        *,
        statuses: Sequence[RunStatus] = (),
        kind: str | None = None,
        limit: int = 20,
        before: UUID | None = None,
        skip_kinds: Sequence[str] = (),
    ) -> tuple[list[Run], UUID | None]:
        query = (
            select(AgentRunRecord)
            .outerjoin(
                _CONVERSATION,
                AgentRunRecord.conversation_id == _CONVERSATION.c.id,
            )
            .where(_visible(scope))
        )
        if statuses:
            query = query.where(AgentRunRecord.status.in_(statuses))
        if kind is not None:
            query = query.where(AgentRunRecord.kind == kind)
        if skip_kinds:
            query = query.where(AgentRunRecord.kind.not_in(list(skip_kinds)))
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
        runs = await self._hydrate(records[:limit])
        return runs, runs[-1].id if more else None

    async def detail(self, scope: RunScope, id: UUID) -> RunDetail | None:
        run = await self.session.scalar(
            select(AgentRunRecord)
            .outerjoin(
                _CONVERSATION,
                AgentRunRecord.conversation_id == _CONVERSATION.c.id,
            )
            .where(AgentRunRecord.id == id, _visible(scope)),
        )
        if run is None:
            return None
        attempts = await self.session.scalars(
            select(AgentRunAttemptRecord)
            .where(AgentRunAttemptRecord.agent_run_id == id)
            .order_by(AgentRunAttemptRecord.number),
        )
        return RunDetail(
            run=await self._hydrate_one(run),
            attempts=tuple(_to_attempt(attempt) for attempt in attempts),
            unapplied=()
            if run.finished_at is None
            else tuple(await self.pending_steers(run.id)),
        )

    async def _visible_for_update(
        self,
        scope: RunScope,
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

    async def cancel(self, scope: RunScope, id: UUID, now: datetime) -> Run | None:
        record = await self._visible_for_update(scope, id)
        if record is None:
            return None
        if record.status in {'succeeded', 'failed'}:
            raise RunConflictError(f'run {id} already {record.status}')
        if record.status in {'running', 'waiting_for_input'}:
            await self._input(record, 'cancel')
        if record.status in {'queued', 'waiting_for_input'}:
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
        # A harness session belongs to one executor on one runner, even after a retry.
        paused = select(AgentRunAttemptRecord).where(
            AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
            AgentRunAttemptRecord.status == 'waiting_for_input',
        )
        eligible = or_(
            and_(~paused.exists(), has_executor),
            paused.where(
                AgentRunAttemptRecord.runner == runner,
                AgentRunAttemptRecord.executor.in_(list(executors)),
            ).exists(),
        )
        busy = aliased(AgentRunRecord)
        # NOTE: one attempt per workspace at a time, so a chat's runs share its session in turn
        workspace_busy = exists(
            select(1)
            .select_from(busy)
            .join(AgentRunAttemptRecord, AgentRunAttemptRecord.agent_run_id == busy.id)
            .where(
                busy.workspace_key == AgentRunRecord.workspace_key,
                AgentRunAttemptRecord.status == 'running',
            ),
        )
        run = await self.session.scalar(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.runtime_kind == 'runner',
                AgentRunRecord.status == 'queued',
                eligible,
                ~workspace_busy,
                AgentRunRecord.not_before_at <= now,
                AgentRunRecord.attempt_count < AgentRunRecord.max_attempts,
                or_(
                    AgentRunRecord.expires_at.is_(None),
                    AgentRunRecord.expires_at > now,
                ),
            )
            .order_by(
                AgentRunRecord.priority.desc(),
                AgentRunRecord.created_at,
                AgentRunRecord.id,
            )
            .limit(1)
            .with_for_update(skip_locked=True),
        )
        if run is None:
            return None
        # NOTE: two claims may each see the workspace idle; the second to lock it backs off
        await self.session.execute(
            select(func.pg_advisory_xact_lock(func.hashtext(run.workspace_key))),
        )
        if await self.session.scalar(
            select(
                exists().where(
                    AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
                    AgentRunRecord.workspace_key == run.workspace_key,
                    AgentRunAttemptRecord.status == 'running',
                ),
            ),
        ):
            return None

        run_executors = (await self._executors_for([run.id])).get(run.id, [])
        # NOTE: the run's own order wins over the runner's
        pinned = (
            await self.session.scalar(
                select(AgentRunAttemptRecord.executor)
                .where(
                    AgentRunAttemptRecord.agent_run_id == run.id,
                    AgentRunAttemptRecord.status == 'waiting_for_input',
                )
                .limit(1),
            )
            if run.attempt_count
            else None
        )
        executor = pinned or _first_due(
            run_executors,
            executors,
            cooled,
            now - run.not_before_at,
            timedelta(seconds=run.claim_timeout_s),
        )
        if run.resumes and pinned is None:
            run.payload = await self._resumed(run, run_executors)
        token = secrets.token_urlsafe(32)
        deadline = now + timedelta(seconds=run.timeout_s)
        run.status = 'running'
        run.attempt_count += 1
        attempt = AgentRunAttemptRecord(
            id=self.guid.generate(),
            agent_run_id=run.id,
            number=run.attempt_count,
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
            run=await self._hydrate_one(run),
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
        attempt, run = held
        if attempt.status != 'running':
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )
        # NOTE: never past the deadline, so a stuck run times out even while it beats
        attempt.lease_until = min(now + lease, attempt.deadline_at)
        if consumed:
            # NOTE: scoped to this run, so one run's token cannot ack another's steers
            await self.session.execute(
                update(AgentRunSteerRecord)
                .where(
                    AgentRunSteerRecord.agent_run_id == run.id,
                    AgentRunSteerRecord.id.in_(list(consumed)),
                    AgentRunSteerRecord.consumed_at.is_(None),
                )
                .values(consumed_at=now),
            )
        await self.session.flush()
        renewed = Lease(
            lease_until=attempt.lease_until,
            cancelled=run.status == 'cancelled',
            steers=tuple(await self.pending_steers(run.id)),
        )
        return renewed, run.id

    async def steer(
        self,
        scope: RunScope,
        id: UUID,
        text: str,
        account: UUID | None,
        now: datetime,
    ) -> Steer | None:
        record = await self._visible_for_update(scope, id)
        if record is None:
            return None
        if record.status not in {'queued', 'running'}:
            raise RunConflictError(f'run {id} already {record.status}')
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
    ) -> tuple[Outcome, Run | None, Run | None] | None:
        """The outcome, the run if this report ended it, and the run if it changed."""
        held = await self._held(id, token)
        if held is None:
            return None
        attempt, record = held
        if attempt.status != 'running':
            # NOTE: a runner that lost the answer may send the same result again
            if attempt.status == status or (
                attempt.status == 'waiting_for_input' and status == 'succeeded'
            ):
                outcome = Outcome(
                    attempt=cast(AttemptStatus, attempt.status),
                    run=cast(RunStatus, record.status),
                )
                return outcome, None, None
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )

        item = await self._input(
            record,
            'read'
            if status == 'succeeded' and record.status == 'running'
            else 'cancel',
        )
        if item is not None and record.status == 'running' and status == 'succeeded':
            session_id = output.get('session') if isinstance(output, dict) else None
            if isinstance(session_id, str) and re.fullmatch(
                r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}',
                session_id,
            ):
                status = 'waiting_for_input'
            else:
                await self._input(record, 'cancel')
                status = 'failed'
                error = 'cannot resume worker input without a valid session'
                retry_after = None
        attempt.status = status
        attempt.error = error
        attempt.finished_at = now
        ended = True
        if record.status == 'cancelled':
            record.output = output
            record.finished_at = now
        elif status == 'waiting_for_input':
            record.status = status
            record.output = output
            record.error = None
            ended = False
        elif status == 'succeeded':
            record.status = 'succeeded'
            record.output = output
            record.error = None
            record.finished_at = now
        elif retry_after is not None and record.attempt_count < record.max_attempts:
            _requeue(record, now + retry_after, await self._executor_count(record.id))
            record.error = error
            ended = False
            await self.wake('queued')
        else:
            record.status = 'failed'
            record.output = output
            record.error = error
            record.finished_at = now
        if ended:
            await self.wake('finished')
        await self.session.flush()
        outcome = Outcome(attempt=status, run=cast(RunStatus, record.status))
        run = await self._hydrate_one(record)
        return outcome, run if ended else None, run

    async def _input(
        self,
        run: AgentRunRecord,
        action: Literal['read', 'consume', 'cancel'],
    ) -> Interaction | None:
        if self.interactions is None or run.kind == TURN or run.origin_scope is None:
            return None
        return await self.interactions.worker_input(
            self.session,
            run.id,
            run.attempt_count,
            action=action,
        )

    async def _resume_waiting(
        self,
        now: datetime,
        ended: list[AgentRunRecord],
        requeued: list[AgentRunRecord],
    ) -> None:
        waiting = await self.session.execute(
            select(AgentRunRecord, AgentRunAttemptRecord.executor)
            .join(
                AgentRunAttemptRecord,
                and_(
                    AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
                    AgentRunAttemptRecord.number == AgentRunRecord.attempt_count,
                ),
            )
            .where(AgentRunRecord.status == 'waiting_for_input')
            .with_for_update(of=AgentRunRecord, skip_locked=True),
        )
        for run, executor in waiting:
            item = await self._input(run, 'consume')
            if item is not None and item.status == 'pending' and item.expires_at > now:
                continue
            if (
                item is None
                or item.status != 'resolved'
                or item.response is None
                or item.account_id is None
                or item.resolved_by_account_id != item.account_id
                or not isinstance(run.origin_scope, dict)
                or run.origin_scope.get('account') != str(item.account_id)
                or (item.kind == 'propose_action' and item.expires_at <= now)
            ):
                cancelled = item is not None and item.status == 'cancelled'
                run.status = 'cancelled' if cancelled else 'failed'
                run.error = None if cancelled else 'worker input expired or unavailable'
                run.finished_at = now
                ended.append(run)
                continue
            session_id = run.output['session'] if isinstance(run.output, dict) else None
            payload = dict(run.payload) if isinstance(run.payload, dict) else {}
            prompt = item.answer_text()
            if item.kind == 'propose_action':
                prompt += ' Do not execute the action based on this message.'
            payload.update(
                prompt=prompt,
                session=session_id,
                sessions={executor: session_id},
                interaction_id=str(item.id),
                response=item.response.model_dump(mode='json'),
            )
            run.payload = payload
            run.output = None
            # Waiting for input does not spend a retry.
            run.max_attempts += 1
            _requeue(run, now, 1)
            requeued.append(run)
            await self.wake('queued')

    async def sweep(self, now: datetime) -> tuple[list[Run], list[Run]]:
        """The runs the sweep ended, and those it queued again for another attempt."""
        ended = list[AgentRunRecord]()
        requeued = list[AgentRunRecord]()

        await self._resume_waiting(now, ended, requeued)
        overdue = await self.session.scalars(
            select(AgentRunAttemptRecord)
            .where(
                AgentRunAttemptRecord.status == 'running',
                AgentRunAttemptRecord.deadline_at <= now,
            )
            .with_for_update(skip_locked=True),
        )
        for attempt in overdue:
            run = await self._claimed_run(attempt.agent_run_id)
            await self._input(run, 'cancel')
            error = f'attempt {attempt.number} ran past its {run.timeout_s}s timeout'
            self._end(attempt, 'timed_out', error, now)
            if run.status != 'cancelled':
                run.status = 'failed'
                run.error = error
            run.finished_at = now
            ended.append(run)

        lapsed = await self.session.scalars(
            select(AgentRunAttemptRecord)
            .where(
                AgentRunAttemptRecord.status == 'running',
                AgentRunAttemptRecord.lease_until < now,
            )
            .with_for_update(skip_locked=True),
        )
        for attempt in lapsed:
            run = await self._claimed_run(attempt.agent_run_id)
            await self._input(run, 'cancel')
            error = f'attempt {attempt.number} lost its lease'
            self._end(attempt, 'lost', error, now)
            if run.status == 'cancelled':
                run.finished_at = now
                ended.append(run)
            elif run.attempt_count < run.max_attempts:
                _requeue(run, now, await self._executor_count(run.id))
                run.error = error
                requeued.append(run)
                await self.wake('queued')
            else:
                run.status = 'failed'
                run.error = 'lease expired with no attempts left'
                run.finished_at = now
                ended.append(run)

        stale = await self.session.scalars(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.runtime_kind == 'runner',
                AgentRunRecord.status == 'queued',
                AgentRunRecord.expires_at <= now,
            )
            .with_for_update(skip_locked=True),
        )
        for run in stale:
            run.status = 'failed'
            run.error = 'no runner claimed it before it expired'
            run.finished_at = now
            ended.append(run)

        ended.extend(await self._sweep_local(now))
        await self._prune(now)
        if ended:
            await self.wake('finished')
        await self.session.flush()
        return await self._hydrate(ended), await self._hydrate(requeued)

    async def _executor_count(self, run: UUID) -> int:
        return len((await self._executors_for([run])).get(run, []))

    async def unended_streams(self) -> list[tuple[UUID, str]]:
        """Each runner run that has not ended and has a chat to stream to, with that chat."""
        rows = await self.session.execute(
            select(AgentRunRecord.id, _CONVERSATION.c.channel)
            .join(_CONVERSATION, AgentRunRecord.conversation_id == _CONVERSATION.c.id)
            .where(
                AgentRunRecord.runtime_kind == 'runner',
                AgentRunRecord.finished_at.is_(None),
            ),
        )
        return [(run, channel) for run, channel in rows]

    async def _sweep_local(self, now: datetime) -> list[AgentRunRecord]:
        """End the API runs whose process stopped before it could end them."""
        triggered = AgentRunRecord.created_by.startswith('trigger:')
        # NOTE: a chat turn outlives no turn timeout, so one still open past it was cut off
        cut_off = (
            AgentRunRecord.created_at
            + func.make_interval(
                0,
                0,
                0,
                0,
                0,
                0,
                AgentRunRecord.timeout_s + LOCAL_GRACE_S,
            )
            <= now
        )
        # NOTE: a running trigger run comes back to the worker once its lease lapses
        abandoned = and_(
            AgentRunRecord.status == 'cancelled',
            AgentRunRecord.not_before_at <= now,
        )
        records = list(
            await self.session.scalars(
                select(AgentRunRecord)
                .where(
                    AgentRunRecord.runtime_kind == 'api',
                    AgentRunRecord.status.in_(('running', 'cancelled')),
                    AgentRunRecord.finished_at.is_(None),
                    or_(and_(~triggered, cut_off), and_(triggered, abandoned)),
                )
                .with_for_update(skip_locked=True),
            ),
        )
        for record in records:
            if record.status == 'running':
                record.status = 'failed'
                record.error = 'Huginn stopped before the turn ended'
            record.finished_at = now
            record.updated_at = now
        return records

    async def _prune(self, now: datetime) -> None:
        """Delete a batch of chat turns Huginn answered and finished long ago."""
        old = (
            select(AgentRunRecord.id)
            .where(
                AgentRunRecord.runtime_kind == 'api',
                AgentRunRecord.kind == TURN,
                AgentRunRecord.created_by.startswith('chat:'),
                AgentRunRecord.finished_at < now - TURN_RETENTION,
            )
            .limit(PRUNE_BATCH)
            .with_for_update(skip_locked=True)
        )
        await self.session.execute(
            delete(AgentRunRecord).where(AgentRunRecord.id.in_(old.scalar_subquery())),
        )

    async def _resumed(
        self,
        run: AgentRunRecord,
        executors: Sequence[str],
    ) -> JsonValue:
        """The run's payload with the sessions its workspace's latest runs reported."""
        sessions = dict[str, JsonValue]()
        for executor in executors:
            sessions[executor] = await self._last_session(run, executor)
        payload = dict(run.payload) if isinstance(run.payload, dict) else {}
        payload['session'] = sessions.get(executors[0]) if executors else None
        payload['sessions'] = sessions
        return payload

    async def _last_session(self, run: AgentRunRecord, executor: str) -> str | None:
        """The session the workspace's latest attempt on `executor` reported, however it ended."""
        output = await self.session.scalar(
            select(AgentRunRecord.output)
            .join(
                AgentRunAttemptRecord,
                AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
            )
            .where(
                AgentRunRecord.workspace_key == run.workspace_key,
                AgentRunRecord.id != run.id,
                AgentRunAttemptRecord.executor == executor,
                AgentRunAttemptRecord.status != 'waiting_for_input',
                # NOTE: a run's output is its last attempt's, so only that executor may resume it
                AgentRunAttemptRecord.number == AgentRunRecord.attempt_count,
                # NOTE: a failed or cut-off turn still left its work in the session
                func.jsonb_typeof(type_coerce(AgentRunRecord.output, JSONB)['session'])
                == 'string',
            )
            .order_by(
                AgentRunAttemptRecord.started_at.desc(),
                AgentRunAttemptRecord.id.desc(),
            )
            .limit(1),
        )
        session = output.get('session') if isinstance(output, dict) else None
        return session if isinstance(session, str) else None

    async def holding(self, id: UUID, token: str) -> tuple[Attempt, Run] | None:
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
        run = await self.session.get(AgentRunRecord, attempt.agent_run_id)
        if run is None:
            raise RunError(f'run {attempt.agent_run_id} vanished under its attempt')
        return _to_attempt(attempt), await self._hydrate_one(run)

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

    async def running(self, token: str) -> Run | None:
        run = await self.session.scalar(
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
        return None if run is None else await self._hydrate_one(run)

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
        return attempt, await self._claimed_run(attempt.agent_run_id)

    async def _claimed_run(self, id: UUID) -> AgentRunRecord:
        run = await self.session.get(AgentRunRecord, id, with_for_update=True)
        if run is None:
            raise RunError(f'run {id} vanished under its attempt')
        return run

    async def start_local(
        self,
        origin: RunOrigin,
        prompt: str,
        *,
        creator: str,
        timeout_s: int,
        now: datetime,
    ) -> UUID:
        """A running API run for a turn this process answers now."""
        conversation_id = await upsert_conversation(
            self.session,
            self.guid,
            origin.channel,
            origin.chat,
            now,
        )
        run_id = self.guid.generate()
        self.session.add(
            AgentRunRecord(
                id=run_id,
                conversation_id=conversation_id,
                account_id=parse_guid(origin.account),
                agent=origin.agent,
                runtime_kind='api',
                kind=TURN,
                session_mode='shared',
                status='running',
                workspace_key=f'conv:{conversation_id}',
                prompt=prompt,
                payload={},
                origin_scope=origin.model_dump(mode='json'),
                depth=origin.depth,
                notify_policy='none',
                timeout_s=timeout_s,
                attempt_count=1,
                max_attempts=1,
                not_before_at=now,
                created_by=creator,
                created_at=now,
                updated_at=now,
            ),
        )
        await self.session.flush()
        return run_id

    async def take_steers(self, run: UUID, now: datetime) -> list[RunSteer]:
        records = list(
            await self.session.scalars(
                select(AgentRunSteerRecord)
                .where(
                    AgentRunSteerRecord.agent_run_id == run,
                    AgentRunSteerRecord.consumed_at.is_(None),
                )
                .order_by(AgentRunSteerRecord.created_at, AgentRunSteerRecord.id)
                .with_for_update(skip_locked=True),
            ),
        )
        for record in records:
            record.consumed_at = now
        return [
            RunSteer(text=record.text, account=record.account_id) for record in records
        ]

    async def status(self, run: UUID) -> str | None:
        return await self.session.scalar(
            select(AgentRunRecord.status).where(AgentRunRecord.id == run),
        )

    async def finish_local(
        self,
        run: UUID,
        outcome: LocalOutcome,
        error: str | None,
        now: datetime,
    ) -> None:
        record = await self.session.get(AgentRunRecord, run, with_for_update=True)
        if record is None or record.finished_at is not None:
            return
        if record.status != 'cancelled':
            record.status = outcome
            record.error = error
        record.finished_at = now
        record.updated_at = now
        await self.wake('finished')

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
