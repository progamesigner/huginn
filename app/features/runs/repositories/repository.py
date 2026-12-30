import hashlib
import re
import secrets
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Literal, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Text,
    Uuid,
    and_,
    any_,
    column,
    delete,
    exists,
    extract,
    func,
    literal,
    null,
    or_,
    select,
    table,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.contracts.notices import Notice
from app.contracts.runs import (
    DELIVERY_LEASE,
    RUN_CHANNEL,
    RUN_LEASE,
    STOPPED,
    TURN_LEASE,
    ExecutorSelection,
    ExecutorTarget,
    Interruption,
    LocalOutcome,
    RunClaim,
    RunOrigin,
    RunSteer,
)
from app.core.claims import acting_claim
from app.core.exceptions import RunCancelledError
from app.core.executors import executor_selection
from app.core.history import inject_turn_attrs, resolve_time_zone
from app.core.localization import localization_defaults
from app.core.streaming import schedule_signal
from app.features.conversations.providers import (
    ConversationRecord,
    ConversationRepository,
    DeliveryRepository,
    EventConversationRecord,
    EventDraft,
    EventRecord,
    EventRepository,
    EventSessionRepository,
    HTTPGroupMemberRecord,
    ResumedSession,
    ResumeIdentity,
    bind_conversation,
    check_claim,
    enclosing_held,
    render_events,
    try_lock_conversation,
)
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.entities import Interaction
from app.features.interactions.providers import InteractionApprovalRecord
from app.features.notices.providers import notice_body
from app.features.runs.entities import (
    SCHEDULED,
    TURN,
    AnsweringModel,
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
    InvalidRunError,
    RunConflictError,
    RunError,
)
from app.features.runs.repositories.jobs import settle_job
from app.features.runs.repositories.tasks import (
    carries_task,
    check_task,
    inherited_task,
    task_workspace,
)
from app.features.runs.sources.sqlalchemy import (
    AgentRunAttemptRecord,
    AgentRunExecutorRecord,
    AgentRunRecord,
    AgentRunSteerRecord,
    TurnInputRecord,
)
from lib.database import GUID, Timestamp
from lib.guid import GUIDContract, parse_guid
from lib.temporal import ClockContract

type Signal = Literal['queued', 'finished', 'cancelled']
# NOTE: past its timeout a turn still records and tidies its chat before it ends its run
LOCAL_GRACE_S = 60
_SESSION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}')
_NO_SESSION = 'cannot resume worker input without a valid session'
# NOTE: a finished chat turn is only worth listing for a while; its words live in the chat
TURN_RETENTION = timedelta(days=7)
PRUNE_BATCH = 500

_CHAT = table(
    'chat',
    column('id', GUID()),
    column('channel', Text()),
    column('external_id', Text()),
    column('created_at', Timestamp()),
    column('updated_at', Timestamp()),
    schema='public',
)


_CALLBACK = table(
    'trigger_callback',
    column('parent_run_id', GUID()),
    column('revoked_at', Timestamp()),
    column('expires_at', Timestamp()),
    schema='public',
)

_GRANT = table(
    'blob_grant',
    column('blob_id', GUID()),
    column('owner', Text()),
    schema='public',
)


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


# NOTE: a claim or an answered question rewrites these in the stored payload
_REWRITTEN = frozenset(
    {
        'continuation_input',
        'first_seq',
        'interaction_id',
        'prompt',
        'response',
        'session',
        'session_through_seq',
        'sessions',
    },
)


def _prompt(payload: JsonValue) -> str:
    prompt = payload.get('prompt') if isinstance(payload, dict) else None
    return prompt if isinstance(prompt, str) else ''


def _requested(payload: JsonValue, prompt: str) -> JsonValue:
    """What a claimed run still keeps of the payload it was created with."""
    kept = payload.items() if isinstance(payload, dict) else ()
    return {key: value for key, value in kept if key not in _REWRITTEN} | {
        'prompt': prompt,
    }


async def defer_flush(session: AsyncSession) -> None:
    """Let this transaction commit before it is on disk; a crash may still undo it."""
    await session.execute(text('SET LOCAL synchronous_commit = off'))


def lease_lapsed(
    until: InstrumentedAttribute[datetime],
    lease: timedelta,
    now: datetime | ColumnElement[datetime],
) -> ColumnElement[bool]:
    """Whether whoever holds a run until then has lost it; never ask it of a queued run."""
    # NOTE: no healthy lease is that far ahead, so a wrong clock wrote it
    return or_(until <= now, until > now + 2 * lease)


def _discussion_speaker(run: AgentRunRecord) -> bool:
    return (
        run.kind == TURN
        and isinstance(run.origin_scope, dict)
        and run.origin_scope.get('discussion') is True
    )


def _orphaned(run: AgentRunRecord) -> bool:
    # NOTE: deleting a parent clears the foreign key but leaves its claim behind
    return run.parent_claim is not None and run.parent_run_id is None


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
    inserted = await session.scalar(
        insert(_CHAT)
        .values(
            id=guid.generate(),
            channel=channel,
            external_id=chat,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=['channel', 'external_id'])
        .returning(_CHAT.c.id),
    )
    if isinstance(inserted, UUID):
        return inserted
    # A concurrent insert can win after the INSERT snapshot. Read it in a new statement.
    chat_id = await session.scalar(
        select(_CHAT.c.id).where(
            _CHAT.c.channel == channel,
            _CHAT.c.external_id == chat,
        ),
    )
    if not isinstance(chat_id, UUID):
        raise RunError(f'conversation {channel}:{chat} vanished during upsert')
    return chat_id


def _http_turn(run: AgentRunRecord) -> bool:
    return (
        run.runtime_kind == 'api'
        and run.kind == TURN
        and run.topic_key is not None
        and run.created_by.startswith('http:')
    )


def _http_options(payload: JsonValue) -> dict[str, JsonValue]:
    # Only model and effort are public, including after the queued request is discarded.
    if not isinstance(payload, dict):
        return {}
    request = payload.get('request', payload)
    if not isinstance(request, dict):
        return {}
    return {
        key: value
        for key in ('model', 'effort')
        if isinstance(value := request.get(key), str)
    }


def _to_run(
    record: AgentRunRecord,
    executors: Sequence[ExecutorTarget],
    origin: tuple[str, str] | None,
) -> Run:
    return Run(
        id=record.id,
        schedule_id=record.schedule_id,
        agent=record.agent,
        chat_id=record.chat_id,
        conversation_id=record.conversation_id,
        kind=record.kind,
        runtime=cast(RunRuntime, record.runtime_kind),
        executors=tuple(executors),
        payload=_http_options(record.payload) if _http_turn(record) else record.payload,
        priority=record.priority,
        timeout_s=record.timeout_s,
        claim_timeout_s=record.claim_timeout_s,
        status=cast(RunStatus, record.status),
        attempt=record.attempt_count,
        claim=record.claim,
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
        output=None if _http_turn(record) else record.output,
        error=record.error,
        created_at=record.created_at,
        finished_at=record.finished_at,
    )


def _to_attempt(record: AgentRunAttemptRecord, model: str | None = None) -> Attempt:
    return Attempt(
        id=record.id,
        run_id=record.agent_run_id,
        number=record.number,
        runner=record.runner,
        executor=record.executor,
        model=model,
        status=cast(AttemptStatus, record.status),
        lease_until=record.lease_until,
        deadline=record.deadline_at,
        error=record.error,
        started_at=record.started_at,
        finished_at=record.finished_at,
    )


def _attempt_target(
    attempt: AgentRunAttemptRecord,
    order: Mapping[int, ExecutorTarget],
) -> ExecutorTarget:
    position = attempt.executor_position
    if position not in order:
        raise RunError(f'attempt {attempt.id} has no executor at position {position}')
    target = order[position]
    if executor_selection(target).executor != attempt.executor:
        raise RunError(f'attempt {attempt.id} does not match its executor position')
    return target


def _first_due(
    order: Mapping[int, ExecutorTarget],
    offered: Collection[str],
    cooled: Collection[ExecutorTarget],
    waited: timedelta,
    window: timedelta,
    checked: Collection[ExecutorTarget] | None = None,
) -> tuple[int, ExecutorTarget]:
    ahead = 0
    for position, executor in order.items():
        if executor in cooled:
            continue
        if (
            executor_selection(executor).executor in offered
            and ahead * window <= waited
            and (checked is None or executor in checked)
        ):
            return position, executor
        ahead += 1
    raise RunError('the claimed run has no executor this runner may take')


def _to_steer(record: AgentRunSteerRecord) -> Steer:
    return Steer(id=record.id, text=record.text, created_at=record.created_at)


def _visible(scope: RunScope) -> ColumnElement[bool]:
    if scope.unrestricted:
        return true()
    channels = list[ColumnElement[bool]]()
    if scope.channel is not None:
        channels.append(_CHAT.c.channel == scope.channel)
    if (
        scope.channel is not None
        and scope.bound_channel is None
        and scope.agents is not None
    ):
        channels.append(
            and_(
                _CHAT.c.channel.startswith('http:group:'),
                AgentRunRecord.created_by == 'http:' + _CHAT.c.channel,
                AgentRunRecord.agent.in_(scope.agents),
                AgentRunRecord.payload['owner'].as_string() == scope.channel,
                exists(
                    select(HTTPGroupMemberRecord.id).where(
                        HTTPGroupMemberRecord.conversation_id
                        == AgentRunRecord.conversation_id,
                        HTTPGroupMemberRecord.member == scope.channel,
                    ),
                ),
            ),
        )
    if scope.channel_prefix is not None:
        channels.append(
            _CHAT.c.channel.startswith(scope.channel_prefix, autoescape=True),
        )
    if scope.bound_channel is not None and scope.bound_chat is not None:
        channels.append(
            and_(
                _CHAT.c.channel == scope.bound_channel,
                _CHAT.c.external_id == scope.bound_chat,
                true()
                if scope.agents is None
                else AgentRunRecord.agent.in_(scope.agents),
            ),
        )
    seen = or_(*channels)
    if scope.chat is not None:
        seen = and_(seen, _CHAT.c.external_id == scope.chat)
    if scope.thread_key is not None:
        thread = (
            select(EventConversationRecord.thread_key)
            .where(EventConversationRecord.id == AgentRunRecord.conversation_id)
            .scalar_subquery()
        )
        seen = and_(seen, func.coalesce(thread, '') == scope.thread_key)
    if scope.job_turn is not None:
        # A private turn can manage its own jobs without seeing the rest of the public chat.
        seen = or_(
            seen,
            and_(
                AgentRunRecord.parent_run_id == scope.job_turn,
                AgentRunRecord.runtime_kind == 'api',
                AgentRunRecord.kind == 'job',
            ),
        )
    return seen


def _workspace(conversation: EventConversationRecord) -> str:
    # NOTE: a chat outside topics keeps its workspace across /new, as it always has
    owner = conversation.id if conversation.thread_key else conversation.chat_id
    return f'conv:{owner}'


def unfinished_notice(tools: Sequence[str]) -> tuple[Notice, ...]:
    """The line about calls that had begun, for a turn that ended before they answered."""
    if not tools:
        return ()
    return (Notice(code='actions_unknown', params={'tools': ', '.join(tools)}),)


async def tell_chat(
    events: EventRepository,
    run: AgentRunRecord,
    notice: Notice,
) -> None:
    if run.conversation_id is None:
        return
    reply_to = None
    if run.created_by.startswith('telegram:'):
        reply_to = await events.session.scalar(
            select(TurnInputRecord.event_id)
            .join(EventRecord, EventRecord.id == TurnInputRecord.event_id)
            .where(
                TurnInputRecord.run_id == run.id,
                EventRecord.conversation_id == run.conversation_id,
            )
            .order_by(TurnInputRecord.update_id)
            .limit(1),
        )
    await events.append(
        run.conversation_id,
        [
            EventDraft(
                kind='notice',
                author='system',
                reply_to_id=reply_to,
                agent_run_id=run.id,
                body={
                    **notice_body(notice),
                    'delivery': {
                        'enabled': True,
                        'recipient': {'account': str(run.account_id)}
                        if run.account_id
                        else {},
                        'options': {'urgency': 'normal'},
                    },
                },
            ),
        ],
    )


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
        # NOTE: whether the last claim passed over a run that someone held locked
        self.contended = False

    async def _executor_choices_for(
        self,
        run_ids: Sequence[UUID],
    ) -> dict[UUID, dict[int, ExecutorTarget]]:
        if not run_ids:
            return {}
        rows = await self.session.execute(
            select(
                AgentRunExecutorRecord.agent_run_id,
                AgentRunExecutorRecord.position,
                AgentRunExecutorRecord.executor,
                AgentRunExecutorRecord.model,
            )
            .where(AgentRunExecutorRecord.agent_run_id.in_(run_ids))
            .order_by(
                AgentRunExecutorRecord.agent_run_id,
                AgentRunExecutorRecord.position,
            ),
        )
        grouped = defaultdict[UUID, dict[int, ExecutorTarget]](dict)
        for run_id, position, executor, model in rows:
            grouped[run_id][position] = (
                executor
                if model is None
                else ExecutorSelection(executor=executor, model=model)
            )
        return dict(grouped)

    async def _executors_for(
        self,
        run_ids: Sequence[UUID],
    ) -> dict[UUID, list[ExecutorTarget]]:
        choices = await self._executor_choices_for(run_ids)
        return {run_id: list(order.values()) for run_id, order in choices.items()}

    async def _origins_for(
        self,
        chat_ids: Sequence[UUID],
    ) -> dict[UUID, tuple[str, str]]:
        if not chat_ids:
            return {}
        rows = await self.session.execute(
            select(
                _CHAT.c.id,
                _CHAT.c.channel,
                _CHAT.c.external_id,
            ).where(_CHAT.c.id.in_(chat_ids)),
        )
        return {conv_id: (channel, chat) for conv_id, channel, chat in rows}

    async def _hydrate(self, records: Sequence[AgentRunRecord]) -> list[Run]:
        if not records:
            return []
        run_ids = [record.id for record in records]
        conv_ids = [record.chat_id for record in records if record.chat_id is not None]
        executors = await self._executors_for(run_ids)
        origins = await self._origins_for(conv_ids)
        return [
            _to_run(
                record,
                executors.get(record.id, ()),
                origins.get(record.chat_id) if record.chat_id is not None else None,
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
        if spec.idempotency_key is not None:
            existing = await self.session.scalar(
                select(AgentRunRecord).where(
                    AgentRunRecord.created_by == creator,
                    AgentRunRecord.idempotency_key == spec.idempotency_key,
                ),
            )
            if existing is not None:
                return await self._repeat(spec, existing)
        run_id = self.guid.generate()
        origin = spec.origin_scope
        binding = origin.run_id if origin else None
        if (
            spec.job
            and origin
            and origin.channel == 'job'
            and origin.depth > 1
            and binding is not None
        ):
            # Follow held turns to the public job without changing which turn invoked the tool.
            run = AgentRunRecord
            links = (
                select(run.parent_run_id, run.parent_claim)
                .where(
                    run.id == binding,
                    run.kind == TURN,
                )
                .cte(recursive=True)
            )
            links = links.union(
                select(run.parent_run_id, run.parent_claim).where(
                    run.id == links.c.parent_run_id,
                    run.claim == links.c.parent_claim,
                    run.kind == TURN,
                ),
            )
            parent = await self.session.scalar(
                select(run).where(
                    run.id == links.c.parent_run_id,
                    run.claim == links.c.parent_claim,
                    run.id == parse_guid(origin.chat),
                    run.runtime_kind == 'api',
                    run.kind == 'job',
                    run.account_id.is_not_distinct_from(
                        parse_guid(origin.account),
                    ),
                ),
            )
            if parent is None:
                raise InvalidRunError('The originating job is unavailable.')
            topic = RunOrigin.model_validate(parent.origin_scope, strict=False)
            binding = parent.id
            spec = spec.model_copy(
                update={
                    'origin': (topic.channel, topic.chat),
                    'origin_scope': origin.model_copy(
                        update={
                            'channel': topic.channel,
                            'chat': topic.chat,
                            'thread_key': topic.thread_key,
                        },
                    ),
                },
            )
        chat_id = None
        if spec.origin and spec.origin[0]:
            chat_id = await upsert_conversation(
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
        # NOTE: an HTTP run with no chat sits in its key's blank chat, so it is isolated too
        chat = spec.origin[1] if spec.origin else None
        conversation = (
            None
            if chat_id is None
            else await bind_conversation(
                self.session,
                self.guid,
                chat_id,
                now,
                conversation_id=spec.origin_scope.conversation_id
                if spec.origin_scope
                else None,
                parent_run_id=binding,
                thread_key=spec.origin_scope.thread_key
                if spec.origin_scope
                else spec.thread_key,
            )
        )
        if spec.task_id is not None:
            if chat_id is None:
                raise InvalidRunError('A run for a task needs the chat of the task.')
            await check_task(
                self.session,
                spec.task_id,
                chat_id,
                job=spec.origin_scope if spec.job else None,
            )
        if spec.origin_scope is not None:
            await check_claim(self.session, acting_claim(spec.origin_scope), 'work')
        task_id = spec.task_id or await inherited_task(
            self.session,
            schedule=spec.schedule_id,
            parent=spec.origin_scope.run_id if spec.origin_scope else None,
        )
        workspace_key = (
            _workspace(conversation)
            if conversation is not None and chat and spec.session_mode == 'shared'
            else f'run:{run_id}'
        )
        carries = False
        if spec.continues and task_id is not None:
            carries = await carries_task(self.session, task_id, spec.origin_scope)
            if carries:
                workspace_key = task_workspace(task_id)
        input_through_seq = None
        if spec.origin_scope is not None and spec.origin_scope.run_id is not None:
            input_through_seq = await self.session.scalar(
                select(AgentRunRecord.input_through_seq).where(
                    AgentRunRecord.id == spec.origin_scope.run_id,
                ),
            )
        values = {
            'schedule_id': spec.schedule_id,
            'task_id': task_id,
            'input_through_seq': input_through_seq,
            'parent_run_id': spec.origin_scope.run_id if spec.origin_scope else None,
            # NOTE: the runner answers inside the turn; other kinds of work outlive it
            'parent_claim': spec.origin_scope.run_claim.number
            if spec.kind == TURN and spec.origin_scope and spec.origin_scope.run_claim
            else None,
            'conversation_id': None if conversation is None else conversation.id,
            'id': run_id,
            'chat_id': chat_id,
            'agent': agent,
            'runtime_kind': 'api' if spec.job else 'runner',
            'account_id': parse_guid(spec.origin_scope.account)
            if spec.job and spec.origin_scope
            else None,
            'kind': spec.kind,
            'session_mode': 'shared' if carries else spec.session_mode,
            'resumes': spec.resumes or carries,
            'priority': spec.priority,
            'workspace_key': workspace_key,
            'prompt': _prompt(spec.payload),
            'payload': spec.payload,
            'origin_scope': None
            if spec.origin_scope is None
            else {
                **spec.origin_scope.model_dump(mode='json'),
                **({'discussion': True} if spec.origin_scope.discussion else {}),
            },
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
                        executor=executor_selection(executor).executor,
                        model=executor_selection(executor).model,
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
        return await self._repeat(spec, existing)

    async def _repeat(
        self,
        spec: RunSpec,
        existing: AgentRunRecord,
    ) -> tuple[Run, bool]:
        existing_executors = (await self._executors_for([existing.id])).get(
            existing.id,
            [],
        )
        stored, asked = existing.payload, spec.payload
        if existing.attempt_count:
            stored = _requested(stored, existing.prompt)
            asked = _requested(asked, _prompt(asked))
        # NOTE: the same key with the same request is a retry; anything else is a mistake
        if (existing.kind, existing_executors, stored) != (
            spec.kind,
            list(spec.executors),
            asked,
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
        before: tuple[datetime, UUID] | None = None,
        skip_kinds: Sequence[str] = (),
    ) -> tuple[list[Run], tuple[datetime, UUID] | None]:
        query = (
            select(AgentRunRecord)
            .outerjoin(
                _CHAT,
                AgentRunRecord.chat_id == _CHAT.c.id,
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
            query = query.where(
                tuple_(AgentRunRecord.created_at, AgentRunRecord.id) < before,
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
        return runs, (
            records[limit - 1].created_at,
            records[limit - 1].id,
        ) if more else None

    async def detail(self, scope: RunScope, id: UUID) -> RunDetail | None:
        run = await self.session.scalar(
            select(AgentRunRecord)
            .outerjoin(
                _CHAT,
                AgentRunRecord.chat_id == _CHAT.c.id,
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
        hydrated = await self._hydrate_one(run)
        choices = (await self._executor_choices_for([run.id])).get(run.id, {})
        answering = None
        if run.runtime_kind == 'api' and run.finished_at is not None:
            events = EventRepository(self.session, self.guid, run.finished_at)
            output = await events.completed_output([run.id])
            body = output.body if output is not None else None
            info = body.get('answering') if isinstance(body, dict) else None
            if (
                isinstance(info, dict)
                and isinstance(provider := info.get('provider'), str)
                and isinstance(model := info.get('model'), str)
            ):
                answering = AnsweringModel(
                    provider=provider,
                    model=model,
                    effort=level
                    if isinstance(level := info.get('effort'), str)
                    else None,
                )
        return RunDetail(
            answering=answering,
            run=hydrated,
            attempts=tuple(
                _to_attempt(
                    attempt,
                    executor_selection(_attempt_target(attempt, choices)).model,
                )
                for attempt in attempts
            ),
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
                _CHAT,
                AgentRunRecord.chat_id == _CHAT.c.id,
            )
            .where(AgentRunRecord.id == id, _visible(scope))
            .with_for_update(key_share=True, of=AgentRunRecord),
        )

    async def follow_up(
        self,
        scope: RunScope,
        id: UUID,
        text: str,
        account: UUID,
        message_id: str,
    ) -> RunSpec | None:
        """What carries on the task of an ended run, unless it is not this person's."""
        record = await self.session.scalar(
            select(AgentRunRecord)
            .outerjoin(_CHAT, AgentRunRecord.chat_id == _CHAT.c.id)
            .where(AgentRunRecord.id == id, _visible(scope)),
        )
        if (
            record is None
            or record.kind == TURN
            or record.finished_at is None
            or record.task_id is None
            or record.origin_scope is None
        ):
            return None
        origin = RunOrigin.model_validate(record.origin_scope, strict=False)
        origin = origin.model_copy(
            update={
                'conversation_id': None,
                'depth': 0,
                'interaction_id': None,
                'message_id': message_id,
                'run_id': None,
                'trigger_schedule_id': None,
            },
        )
        if parse_guid(origin.account) != account or not await carries_task(
            self.session,
            record.task_id,
            origin,
        ):
            return None
        return RunSpec(
            task_id=record.task_id,
            continues=True,
            kind=record.kind,
            executors=tuple((await self._executors_for([id])).get(id, ())),
            payload={'prompt': text},
            timeout_s=record.timeout_s,
            claim_timeout_s=record.claim_timeout_s,
            max_attempts=record.max_attempts,
            idempotency_key=f'reply:{record.chat_id}:{message_id}',
            origin=(origin.channel, origin.chat),
            origin_scope=origin,
            # NOTE: a person asked for this one, so its end is news whatever the last one was
            notify='finish',
            session_mode='isolated',
        )

    async def covers(self, id: UUID, through: int) -> None:
        """Note how far into the chat the run reads before its own prompt."""
        await self.session.execute(
            update(AgentRunRecord)
            .where(AgentRunRecord.id == id)
            .values(input_through_seq=through),
        )

    async def _terminal(self, run: AgentRunRecord, *, claimed: bool = True) -> None:
        if run.runtime_kind != 'api' or run.kind != TURN or run.topic_key is None:
            return
        if (
            run.status == 'failed'
            and run.interaction_id is not None
            and self.interactions is not None
        ):
            await self.interactions.give_up(run.interaction_id, session=self.session)
        if run.created_by.startswith('telegram:'):
            await self.session.execute(
                update(TurnInputRecord)
                .where(TurnInputRecord.run_id == run.id)
                .values(message=null()),
            )
        elif _http_turn(run):
            options = _http_options(run.payload)
            if run.created_by.startswith('http:http:group:') and isinstance(
                run.payload,
                dict,
            ):
                options['owner'] = run.payload.get('owner')
            run.payload = options
            run.output = {
                **(run.output if isinstance(run.output, dict) else {}),
                'http_pending': {
                    'run': str(run.id),
                    'channel': run.created_by.removeprefix('http:'),
                    'status': run.status,
                    'claim': run.claim if claimed else None,
                },
            }
            schedule_signal(self.session, 'http:finished')
        await self.wake('queued')

    async def cancel(self, scope: RunScope, id: UUID, now: datetime) -> Run | None:
        record = await self._visible_for_update(scope, id)
        if record is None:
            return None
        if record.status in {'succeeded', 'failed'}:
            raise RunConflictError(f'run {id} already {record.status}')
        if record.status in {'running', 'waiting_for_input'}:
            await self._input(record, 'cancel')
        if (
            record.runtime_kind == 'api'
            and record.interaction_id is not None
            and record.status in {'queued', 'running'}
            and self.interactions is not None
        ):
            await self.interactions.give_up(record.interaction_id, session=self.session)
        if record.status in {'queued', 'waiting_for_input'}:
            record.status = 'cancelled'
            record.updated_at = now
            record.finished_at = now
            await self._terminal(record, claimed=False)
            await self.wake('finished')
        elif record.status == 'running':
            # NOTE: finished once the runner reports or its attempt ends
            record.status = 'cancelled'
            record.updated_at = now
            await self.wake('cancelled')
        await self.session.flush()
        return await self._hydrate_one(record)

    async def claim_targets(self, offered: Sequence[str]) -> list[ExecutorTarget]:
        offered_run = aliased(AgentRunExecutorRecord)
        rows = await self.session.execute(
            select(AgentRunExecutorRecord.executor, AgentRunExecutorRecord.model)
            .join(
                AgentRunRecord,
                AgentRunRecord.id == AgentRunExecutorRecord.agent_run_id,
            )
            .where(
                AgentRunRecord.status == 'queued',
                exists(
                    select(1).where(
                        offered_run.agent_run_id == AgentRunRecord.id,
                        offered_run.executor.in_(offered),
                    ),
                ),
            )
            .distinct(),
        )
        return [
            name if model is None else ExecutorSelection(executor=name, model=model)
            for name, model in rows
        ]

    async def claim(
        self,
        runner: str,
        executors: Sequence[str],
        now: datetime,
        lease: timedelta,
        cooled: Collection[ExecutorTarget] = (),
        *,
        checked: Collection[ExecutorTarget] | None = None,
    ) -> ClaimedAttempt | None:
        """Claim an eligible executor/model, skipping its active cooldown."""
        resting = [
            (executor_selection(value).executor, executor_selection(value).model or '')
            for value in cooled
        ]
        checked_pairs = [
            (executor_selection(value).executor, executor_selection(value).model or '')
            for value in checked or ()
        ]
        mine = aliased(AgentRunExecutorRecord)
        ahead = aliased(AgentRunExecutorRecord)
        # NOTE: each usable executor ahead of this one holds it back one claim window
        waiting_ahead = (
            select(func.count())
            .where(
                ahead.agent_run_id == mine.agent_run_id,
                ahead.position < mine.position,
                tuple_(ahead.executor, func.coalesce(ahead.model, '')).not_in(resting)
                if resting
                else true(),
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
                tuple_(mine.executor, func.coalesce(mine.model, '')).in_(checked_pairs)
                if checked is not None
                else true(),
                tuple_(mine.executor, func.coalesce(mine.model, '')).not_in(resting)
                if resting
                else true(),
                waiting_ahead * AgentRunRecord.claim_timeout_s <= waited,
            ),
        )
        # A harness session belongs to one executor on one runner, even after a retry.
        paused = select(AgentRunAttemptRecord).where(
            AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
            AgentRunAttemptRecord.status == 'waiting_for_input',
        )
        pinned_usable = exists(
            select(1).where(
                mine.agent_run_id == AgentRunRecord.id,
                mine.position == AgentRunAttemptRecord.executor_position,
                tuple_(mine.executor, func.coalesce(mine.model, '')).in_(checked_pairs)
                if checked is not None
                else true(),
                tuple_(mine.executor, func.coalesce(mine.model, '')).not_in(resting)
                if resting
                else true(),
            ),
        ).correlate(AgentRunRecord, AgentRunAttemptRecord)
        eligible = or_(
            and_(~paused.exists(), has_executor),
            paused.where(
                AgentRunAttemptRecord.runner == runner,
                AgentRunAttemptRecord.executor.in_(list(executors)),
                pinned_usable,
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
        candidate = (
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
        )
        skipped = set[UUID]()
        while True:
            async with self.session.begin_nested() as reservation:
                run = await self.session.scalar(
                    candidate.where(
                        AgentRunRecord.id.not_in(skipped),
                    ).execution_options(populate_existing=True),
                )
                if run is None:
                    self.contended = bool(skipped)
                    return None
                identifier = run.id
                chat_id, conversation_id = run.chat_id, run.conversation_id
                if conversation_id is not None and (
                    chat_id is None
                    or not await try_lock_conversation(
                        self.session,
                        chat_id,
                        conversation_id,
                    )
                ):
                    await reservation.rollback()
                    skipped.add(identifier)
                    continue
                run = await self.session.scalar(
                    candidate.where(
                        AgentRunRecord.id == identifier,
                        AgentRunRecord.chat_id.is_not_distinct_from(chat_id),
                        AgentRunRecord.conversation_id.is_not_distinct_from(
                            conversation_id,
                        ),
                    )
                    .with_for_update(key_share=True, skip_locked=True)
                    .execution_options(populate_existing=True),
                )
                if run is None:
                    await reservation.rollback()
                    skipped.add(identifier)
                    continue
                if not await self.session.scalar(
                    select(
                        func.pg_try_advisory_xact_lock(
                            func.hashtext(run.workspace_key),
                        ),
                    ),
                ) or await self.session.scalar(
                    select(
                        exists().where(
                            AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
                            AgentRunRecord.workspace_key == run.workspace_key,
                            AgentRunRecord.conversation_id.is_not_distinct_from(
                                run.conversation_id,
                            ),
                            AgentRunAttemptRecord.status == 'running',
                        ),
                    ),
                ):
                    await reservation.rollback()
                    skipped.add(identifier)
                    continue
            break

        choices = (await self._executor_choices_for([run.id])).get(run.id, {})
        run_executors = list(choices.values())
        # NOTE: the run's own order wins over the runner's
        pinned = (
            await self.session.scalar(
                select(AgentRunAttemptRecord.executor_position)
                .where(
                    AgentRunAttemptRecord.agent_run_id == run.id,
                    AgentRunAttemptRecord.status == 'waiting_for_input',
                )
                .limit(1),
            )
            if run.attempt_count
            else None
        )
        if pinned is not None:
            position, target = pinned, choices[pinned]
        else:
            position, target = _first_due(
                choices,
                executors,
                cooled,
                now - run.not_before_at,
                timedelta(seconds=run.claim_timeout_s),
                checked,
            )
        executor = executor_selection(target).executor
        if (
            run.schedule_id is not None
            and run.conversation_id is not None
            and pinned is None
        ):
            events = EventRepository(self.session, self.guid, now)
            trigger = await events.trigger_for_run(run.conversation_id, run.id)
            if trigger is None:
                trigger = (
                    await events.append(
                        run.conversation_id,
                        [
                            EventDraft(
                                kind='trigger',
                                author='system',
                                agent_run_id=run.id,
                                trigger_schedule_id=run.schedule_id,
                                body={'text': run.prompt or '', 'source': 'trigger'},
                            ),
                        ],
                    )
                )[0]
                run.input_through_seq = trigger.seq
            payload = dict(run.payload) if isinstance(run.payload, dict) else {}
            payload['first_seq'] = trigger.seq
            run.payload = payload
        run.payload = await self._resumed(
            run,
            run_executors,
            executor,
            now,
            pinned is not None,
        )
        token = secrets.token_urlsafe(32)
        deadline = now + timedelta(seconds=run.timeout_s)
        run.status = 'running'
        run.updated_at = now
        run.attempt_count += 1
        attempt = AgentRunAttemptRecord(
            id=self.guid.generate(),
            agent_run_id=run.id,
            number=run.attempt_count,
            executor_position=position,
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
        await self.session.refresh(run, ['claim'])
        return ClaimedAttempt(
            attempt=_to_attempt(attempt, executor_selection(target).model),
            run=await self._hydrate_one(run),
            token=token,
        )

    async def renew(
        self,
        id: UUID,
        token: str,
        clock: ClockContract,
        lease: timedelta,
        consumed: Sequence[UUID] = (),
    ) -> tuple[Lease, UUID] | None:
        """The renewed lease, and the run it is for."""
        # NOTE: lock enclosing turns before the attempt, in the same order as a report
        owner = await self.session.scalar(
            select(AgentRunAttemptRecord.agent_run_id).where(
                AgentRunAttemptRecord.id == id,
                AgentRunAttemptRecord.token_hash == hash_token(token),
            ),
        )
        if owner is None:
            return None
        enclosed = await enclosing_held(self.session, owner)
        held = await self._held(id, token)
        if held is None:
            return None
        attempt, run = held
        if attempt.status != 'running':
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )
        if not enclosed or _orphaned(run):
            return Lease(lease_until=attempt.lease_until, cancelled=True), run.id
        # NOTE: read once the rows are held, so that waiting takes nothing off the lease
        now = clock.now()
        # NOTE: a cancelled run gets one last lease to report in, then frees its workspace
        if run.status != 'cancelled':
            # NOTE: never past the deadline, so a stuck run times out even while it beats
            attempt.deadline_at = min(
                attempt.deadline_at,
                now + timedelta(seconds=run.timeout_s),
            )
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

    async def prior_steer(self, run: UUID, steer_id: UUID) -> Steer | None:
        record = await self.session.get(AgentRunSteerRecord, steer_id)
        if record is None or record.agent_run_id != run:
            return None
        return _to_steer(record)

    async def steer(
        self,
        scope: RunScope,
        id: UUID,
        text: str,
        account: UUID | None,
        now: datetime,
        *,
        steer_id: UUID | None = None,
    ) -> Steer | None:
        record = await self._visible_for_update(scope, id)
        if record is None:
            return None
        if record.status not in {'queued', 'running'}:
            raise RunConflictError(f'run {id} already {record.status}')
        steer = AgentRunSteerRecord(
            id=steer_id or self.guid.generate(),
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
        lost: Literal['untouched', 'begun'] | None = None,
    ) -> tuple[Outcome, Run | None, Run | None] | None:
        """The outcome, the run if this report ended it, and the run if it changed."""
        parent = (
            await self.session.execute(
                select(
                    AgentRunRecord.id,
                    AgentRunRecord.chat_id,
                    AgentRunRecord.conversation_id,
                )
                .join(
                    AgentRunAttemptRecord,
                    AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
                )
                .where(
                    AgentRunAttemptRecord.id == id,
                    AgentRunAttemptRecord.token_hash == hash_token(token),
                ),
            )
        ).one_or_none()
        if (
            parent is not None
            and parent.chat_id is not None
            and parent.conversation_id is not None
        ):
            await bind_conversation(
                self.session,
                self.guid,
                parent.chat_id,
                now,
                conversation_id=parent.conversation_id,
            )
        # NOTE: before the run itself, as every writer locks a turn before what works in it
        enclosed = parent is None or await enclosing_held(self.session, parent.id)
        held = await self._held(id, token)
        if held is None:
            return None
        attempt, record = held
        if attempt.status != 'running':
            # NOTE: a runner that lost the answer may send the same result again
            if attempt.status == status or (
                status == 'succeeded'
                and (
                    attempt.status == 'waiting_for_input'
                    or attempt.error == _NO_SESSION
                )
            ):
                outcome = Outcome(
                    attempt=cast(AttemptStatus, attempt.status),
                    run=cast(RunStatus, record.status),
                )
                return outcome, None, None
            raise AttemptConflictError(
                f'attempt {id} already ended as {attempt.status}',
            )
        if record.status == 'running' and (not enclosed or _orphaned(record)):
            # NOTE: nobody can use the answer any more, so it counts as one that came too late
            record.status = 'cancelled'

        item = await self._input(
            record,
            'read'
            if status == 'succeeded' and record.status == 'running'
            else 'cancel',
        )
        if item is not None and record.status == 'running' and status == 'succeeded':
            session_id = output.get('session') if isinstance(output, dict) else None
            if isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id):
                status = 'waiting_for_input'
            else:
                await self._input(record, 'cancel')
                status = 'failed'
                error = _NO_SESSION
                retry_after = None
        restarts = lost is not None and await self._restarts(record, attempt, lost)
        record.updated_at = now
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
        elif restarts:
            # NOTE: without stored sessions the next attempt cannot lose one, so this ends
            record.resumes = False
            record.max_attempts += 1
            _requeue(record, now, await self._executor_count(record.id))
            record.error = error
            ended = False
            await self.wake('queued')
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
        if status == 'waiting_for_input':
            payload = dict(record.payload) if isinstance(record.payload, dict) else {}
            payload['session_through_seq'] = record.input_through_seq or 0
            record.payload = payload
        if ended:
            # Discussion answers commit together after every speaker has finished.
            if record.conversation_id is not None and not _discussion_speaker(record):
                result_text = output.get('text') if isinstance(output, dict) else output
                blobs = tuple(
                    await self.session.scalars(
                        select(_GRANT.c.blob_id)
                        .where(
                            _GRANT.c.owner == f'artifacts:{record.id}',
                        )
                        .order_by(_GRANT.c.blob_id),
                    ),
                )
                await EventRepository(self.session, self.guid, now).append(
                    record.conversation_id,
                    [
                        EventDraft(
                            kind='run_result',
                            author='agent',
                            agent=record.agent,
                            agent_run_id=record.id,
                            trigger_schedule_id=record.schedule_id,
                            blob_ids=blobs,
                            body={
                                'text': result_text
                                if isinstance(result_text, str)
                                else '',
                                'status': record.status,
                                'run_kind': record.kind,
                                'attachments': [
                                    {'purpose': 'artifact', 'position': index}
                                    for index in range(len(blobs))
                                ],
                            },
                        ),
                    ],
                )
            await self.wake('finished')
        external = output.get('session') if isinstance(output, dict) else None
        if (
            record.kind == TURN
            and record.status == 'succeeded'
            and record.session_mode == 'shared'
            and record.conversation_id is not None
            and isinstance(external, str)
            and _SESSION_ID.fullmatch(external)
        ):
            coverage = record.input_through_seq
            if coverage is not None:
                await EventSessionRepository(self.session, self.guid).write(
                    record.conversation_id,
                    record.agent,
                    attempt.executor,
                    external,
                    coverage,
                )
        await self.session.flush()
        outcome = Outcome(attempt=status, run=cast(RunStatus, record.status))
        run = await self._hydrate_one(record)
        return outcome, run if ended else None, run

    async def _restarts(
        self,
        run: AgentRunRecord,
        attempt: AgentRunAttemptRecord,
        lost: Literal['untouched', 'begun'],
    ) -> bool:
        """Forget the session the attempt lost; whether the run can start over without it."""
        session = run.payload.get('session') if isinstance(run.payload, dict) else None
        if run.conversation_id is None or not isinstance(session, str):
            return False
        await EventSessionRepository(self.session, self.guid).forget(
            run.conversation_id,
            run.agent,
            attempt.executor,
            session,
        )
        if lost == 'begun' or not run.resumes:
            return False
        steered = exists().where(
            AgentRunSteerRecord.agent_run_id == run.id,
            AgentRunSteerRecord.consumed_at >= attempt.started_at,
        )
        return not await self.session.scalar(select(steered))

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
        available: ColumnElement[bool],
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
            .where(available, AgentRunRecord.status == 'waiting_for_input')
            .with_for_update(key_share=True, of=AgentRunRecord, skip_locked=True),
        )
        for run, executor in waiting:
            item = await self._input(run, 'consume')
            if item is not None and item.status == 'pending' and item.expires_at > now:
                continue
            run.updated_at = now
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
                continuation_input=prompt,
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

    async def _sweepable(self) -> ColumnElement[bool]:
        """Lock chats before conversations and leave busy ones for the next sweep."""
        unfinished = AgentRunRecord.finished_at.is_(None)
        chats = (
            select(ConversationRecord.id)
            .where(
                ConversationRecord.id.in_(
                    select(AgentRunRecord.chat_id).where(unfinished),
                ),
            )
            .order_by(ConversationRecord.id)
            .with_for_update(key_share=True, skip_locked=True)
        )
        conversations = await self.session.scalars(
            select(EventConversationRecord.id)
            .where(
                EventConversationRecord.chat_id.in_(chats),
                EventConversationRecord.id.in_(
                    select(AgentRunRecord.conversation_id).where(unfinished),
                ),
            )
            .order_by(EventConversationRecord.chat_id, EventConversationRecord.id)
            .with_for_update(key_share=True, skip_locked=True),
        )
        return or_(
            AgentRunRecord.chat_id.is_(None),
            AgentRunRecord.conversation_id.is_(None),
            AgentRunRecord.conversation_id
            == any_(literal(list(conversations), ARRAY(Uuid))),
        )

    async def sweep(self, now: datetime) -> tuple[list[Run], list[Run]]:
        """The runs the sweep ended, and those it queued again for another attempt."""
        ended = list[AgentRunRecord]()
        requeued = list[AgentRunRecord]()

        available = await self._sweepable()
        runs = select(AgentRunRecord.id).where(available)
        await self._resume_waiting(now, ended, requeued, available)
        overdue = await self.session.scalars(
            select(AgentRunAttemptRecord)
            .where(
                AgentRunAttemptRecord.agent_run_id.in_(runs),
                AgentRunAttemptRecord.status == 'running',
                AgentRunAttemptRecord.deadline_at <= now,
            )
            .with_for_update(key_share=True, skip_locked=True),
        )
        for attempt in overdue:
            run = await self._claimed_run(attempt.agent_run_id)
            run.updated_at = now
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
                AgentRunAttemptRecord.agent_run_id.in_(runs),
                AgentRunAttemptRecord.status == 'running',
                lease_lapsed(AgentRunAttemptRecord.lease_until, RUN_LEASE, now),
            )
            .with_for_update(key_share=True, skip_locked=True),
        )
        for attempt in lapsed:
            run = await self._claimed_run(attempt.agent_run_id)
            run.updated_at = now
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
                available,
                AgentRunRecord.runtime_kind == 'runner',
                AgentRunRecord.status == 'queued',
                AgentRunRecord.expires_at <= now,
            )
            .with_for_update(key_share=True, skip_locked=True),
        )
        for run in stale:
            run.updated_at = now
            run.status = 'failed'
            run.error = 'no runner claimed it before it expired'
            run.finished_at = now
            ended.append(run)

        ended.extend(await self._sweep_local(now, available))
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
            select(AgentRunRecord.id, _CHAT.c.channel)
            .join(_CHAT, AgentRunRecord.chat_id == _CHAT.c.id)
            .where(
                AgentRunRecord.runtime_kind == 'runner',
                AgentRunRecord.finished_at.is_(None),
            ),
        )
        return [(run, channel) for run, channel in rows]

    async def _sweep_local(
        self,
        now: datetime,
        available: ColumnElement[bool],
    ) -> list[AgentRunRecord]:
        """End the API runs whose process stopped before it could end them."""
        # NOTE: a worker takes these up again once their lease lapses
        deliveries = AgentRunRecord.created_by.startswith('trigger:')
        scheduled = AgentRunRecord.created_by.startswith(SCHEDULED)
        job = and_(
            AgentRunRecord.kind == 'job',
            AgentRunRecord.created_by.startswith('job:'),
            AgentRunRecord.topic_key.is_(None),
        )
        chat = and_(
            AgentRunRecord.kind == TURN,
            AgentRunRecord.topic_key.is_not(None),
            or_(
                AgentRunRecord.created_by.startswith('http:'),
                AgentRunRecord.created_by.startswith('telegram:'),
                AgentRunRecord.created_by.startswith('continuation:'),
            ),
        )
        resumed = or_(deliveries, scheduled, job, chat)
        held = AgentRunRecord.not_before_at
        # NOTE: v0.18 leaves the start time here, so only the timeout tells it was cut off
        unleased = AgentRunRecord.not_before_at == AgentRunRecord.created_at
        overdue = (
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
        records = list(
            await self.session.scalars(
                select(AgentRunRecord)
                .where(
                    available,
                    AgentRunRecord.runtime_kind == 'api',
                    AgentRunRecord.finished_at.is_(None),
                    or_(
                        and_(
                            job,
                            AgentRunRecord.status == 'queued',
                            AgentRunRecord.expires_at <= now,
                        ),
                        and_(
                            AgentRunRecord.status == 'cancelled',
                            or_(
                                and_(
                                    deliveries,
                                    lease_lapsed(held, DELIVERY_LEASE, now),
                                ),
                                and_(
                                    or_(scheduled, job),
                                    lease_lapsed(held, RUN_LEASE, now),
                                ),
                                and_(chat, lease_lapsed(held, TURN_LEASE, now)),
                            ),
                        ),
                        and_(
                            ~resumed,
                            AgentRunRecord.status.in_(('running', 'cancelled')),
                            lease_lapsed(held, TURN_LEASE, now),
                            or_(~unleased, overdue),
                        ),
                    ),
                )
                .order_by(AgentRunRecord.not_before_at, AgentRunRecord.id)
                .limit(PRUNE_BATCH)
                .with_for_update(key_share=True, skip_locked=True),
            ),
        )
        ended = []
        for record in records:
            if record.status == 'running':
                record.status = 'failed'
                record.error = STOPPED
            elif record.status == 'queued':
                record.status = 'failed'
                record.error = 'job expired before it was claimed'
                record.finished_at = now
                await settle_job(
                    self.session,
                    self.guid,
                    record,
                    answer=None,
                    acted=False,
                    now=now,
                )
            elif not _http_turn(record):
                await self._tell_unfinished(record, now)
            record.finished_at = now
            record.updated_at = now
            await self._terminal(record)
            ended.append(record)
        return ended

    async def _prune(self, now: datetime) -> None:
        """Delete a batch of chat turns Huginn answered and finished long ago."""
        old = (
            select(AgentRunRecord.id)
            .where(
                AgentRunRecord.runtime_kind == 'api',
                AgentRunRecord.kind == TURN,
                or_(
                    AgentRunRecord.created_by.startswith('chat:'),
                    AgentRunRecord.created_by.startswith('telegram:'),
                    AgentRunRecord.created_by.startswith('continuation:'),
                    AgentRunRecord.created_by.startswith(SCHEDULED),
                ),
                AgentRunRecord.finished_at < now - TURN_RETENTION,
                # Deleting a maker clears the link a task stop needs to revoke its URLs.
                ~exists().where(
                    _CALLBACK.c.parent_run_id == AgentRunRecord.id,
                    _CALLBACK.c.revoked_at.is_(None),
                    _CALLBACK.c.expires_at > now,
                ),
            )
            .limit(PRUNE_BATCH)
            .with_for_update(skip_locked=True)
        )
        await self.session.execute(
            delete(AgentRunRecord).where(AgentRunRecord.id.in_(old.scalar_subquery())),
        )

    async def _task_session(
        self,
        run: AgentRunRecord,
        executor: str,
    ) -> ResumedSession | None:
        """The session that the task's last run in this workspace left on the executor."""
        row = (
            await self.session.execute(
                select(
                    AgentRunRecord.output['session'].as_string(),
                    AgentRunRecord.input_through_seq,
                    AgentRunRecord.conversation_id,
                )
                .join(
                    AgentRunAttemptRecord,
                    and_(
                        AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
                        AgentRunAttemptRecord.number == AgentRunRecord.attempt_count,
                    ),
                )
                .where(
                    AgentRunRecord.task_id == run.task_id,
                    AgentRunRecord.workspace_key == run.workspace_key,
                    AgentRunRecord.agent == run.agent,
                    AgentRunRecord.status == 'succeeded',
                    AgentRunRecord.output['session'].as_string().is_not(None),
                    AgentRunAttemptRecord.executor == executor,
                )
                .order_by(AgentRunRecord.finished_at.desc(), AgentRunRecord.id.desc())
                .limit(1),
            )
        ).one_or_none()
        if row is None or _SESSION_ID.fullmatch(row[0]) is None:
            return None
        # NOTE: after /new the session has read nothing of the conversation there is now
        read = row[1] if row[2] == run.conversation_id else None
        return ResumedSession(row[0], read or 0)

    async def _resumed(
        self,
        run: AgentRunRecord,
        executors: Sequence[ExecutorTarget],
        selected: str,
        now: datetime,
        pinned: bool,
    ) -> JsonValue:
        payload = dict(run.payload) if isinstance(run.payload, dict) else {}
        # The speaker prompt already contains the visible history and contributions.
        if _discussion_speaker(run):
            return payload
        sessions = dict[str, JsonValue]()
        states = {}
        carries = run.task_id is not None and run.workspace_key == task_workspace(
            run.task_id,
        )
        if (
            run.resumes
            and run.conversation_id is not None
            and run.session_mode == 'shared'
        ):
            for value in executors:
                executor = executor_selection(value).executor
                state = (
                    await self._task_session(run, executor)
                    if carries
                    else await EventSessionRepository(self.session, self.guid).read(
                        run.conversation_id,
                        run.agent,
                        executor,
                    )
                )
                states[executor] = state
                sessions[executor] = state.external_session_id if state else None
        state = states.get(selected)
        external = state.external_session_id if state else None
        through = state.through_seq if state else 0
        if pinned:
            if not isinstance(payload.get('continuation_input'), str):
                payload['continuation_input'] = payload.get('prompt', '')
            candidate = payload.get('session')
            external = candidate if isinstance(candidate, str) else None
            cursor = payload.get('session_through_seq')
            through = cursor if isinstance(cursor, int) else 0
            sessions = dict[str, JsonValue]({selected: external})
        if run.kind == TURN or run.resumes or carries or pinned:
            payload['sessions'] = sessions or {
                executor_selection(value).executor: None for value in executors
            }
            payload['session'] = external
        if run.conversation_id is None:
            return payload
        events = EventRepository(self.session, self.guid, now)
        first = (
            payload.get('first_seq')
            if run.kind == TURN or run.schedule_id is not None
            else None
        )
        first = first if isinstance(first, int) and first > 0 else None
        answer = None
        if pinned:
            identifier = payload.get('interaction_id')
            if isinstance(identifier, str):
                answer = await events.for_interaction(
                    run.conversation_id,
                    UUID(identifier),
                    'answer',
                )
                if answer is None:
                    item = await self._input(run, 'read')
                    if item is not None and item.account_id is not None:
                        card = await events.for_interaction(
                            run.conversation_id,
                            item.id,
                            'card',
                        )
                        answer = (
                            await events.append(
                                run.conversation_id,
                                [
                                    EventDraft(
                                        kind='answer',
                                        author='user',
                                        account_id=item.account_id,
                                        interaction_id=item.id,
                                        agent_run_id=run.id,
                                        reply_to_id=card.id if card else None,
                                        body={'text': item.answer_text()},
                                    ),
                                ],
                            )
                        )[0]
                if answer is not None:
                    first = answer.seq
                    run.input_through_seq = answer.seq
        if first is None:
            first = (
                (run.input_through_seq + 1)
                if run.input_through_seq is not None
                else None
            )
        summary = payload.get('summary_seq') if run.kind == TURN else None
        repository = ConversationRepository(self.session, self.guid, now)
        snapshot = await repository.for_segment(
            run.conversation_id,
            first,
            summary if isinstance(summary, int) else None,
        )
        if snapshot is None:
            return payload
        history = await repository.read_events(snapshot)
        if run.input_through_seq is None:
            run.input_through_seq = (
                (first - 1) if first is not None else snapshot.last_seq
            )
        context = await repository.render_context(history)
        if carries and first is not None:
            # NOTE: a run of the task may have read further than the turn that queued this one
            through = min(through, first - 1)
        if external is not None and (
            through < 0
            or through > snapshot.last_seq
            or (first is not None and through >= first)
        ):
            external, through = None, 0
            payload['session'] = None
            payload['sessions'] = {selected: None}
        inputs = (
            await events.between(run.conversation_id, first, run.input_through_seq)
            if first is not None
            and run.input_through_seq is not None
            and first <= run.input_through_seq
            else ()
        )
        if answer is not None and isinstance(answer.body, dict):
            inputs = tuple(
                item
                if item.id != answer.id
                else answer.model_copy(
                    update={
                        'body': dict(
                            answer.body,
                            text=payload.get(
                                'continuation_input',
                                payload.get('prompt', answer.body.get('text', '')),
                            ),
                        ),
                    },
                )
                for item in inputs
            )
        inputs = await repository.with_run_kinds(inputs)
        input_context = await repository.render_context(inputs)
        account = next(
            (event.account_id for event in reversed(inputs) if event.author == 'user'),
            None,
        ) or next(
            (event.account_id for event in reversed(history) if event.author == 'user'),
            None,
        )
        time_zone = resolve_time_zone(
            (input_context.time_zones.get(account) or context.time_zones.get(account))
            if account
            else None,
            localization_defaults(self.session.info)[1],
        ).key
        # NOTE: the prompt is rendered again here, so the turn has to say it is for a group
        group = run.kind == TURN and payload.get('group') is True
        context = replace(
            context,
            time_zone=time_zone,
            include_user_author=group,
            current_agent=run.agent,
            summary_seq=snapshot.summary_seq,
            after_seq=through if external else 0,
            resume=ResumeIdentity(run.agent, selected, external) if external else None,
        )
        items = render_events(history, context)
        text = [item.transcript_text() for item in items]
        input_events = tuple(
            event.model_copy(
                update={
                    'kind': 'trigger'
                    if event.author == 'system' and event.kind == 'message'
                    else event.kind,
                    'body': dict(event.body, media_kind='text'),
                },
            )
            if isinstance(event.body, dict)
            else event
            for event in inputs
        )
        rendered_input = render_events(
            input_events,
            replace(
                input_context,
                time_zone=time_zone,
                include_user_author=group,
                current_agent=run.agent,
                resume=context.resume,
                apply_summary=False,
            ),
        )
        if rendered_input:
            text.extend(item.transcript_text() for item in rendered_input)
            previous = (
                rendered_input[-2].occurred_at
                if len(rendered_input) > 1
                else items[-1].occurred_at
                if items
                else None
            )
            text[-1] = inject_turn_attrs(
                text[-1],
                now,
                previous,
                time_zone,
                occurred_at=rendered_input[-1].occurred_at,
            )
        else:
            raw = (
                payload.get('continuation_input', '')
                if pinned
                else payload.get('input', run.prompt or '')
            )
            if isinstance(raw, str) and raw:
                text.append(raw)
        payload['prompt'] = '\n\n'.join(text)
        return payload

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
        # NOTE: not a conflict; a runner drops an attempt it lost without reporting its end
        if run.status == 'cancelled':
            raise RunCancelledError(f'run {run.id} was cancelled')
        hydrated = await self._hydrate_one(run)
        choices = (await self._executor_choices_for([run.id])).get(run.id, {})
        model = executor_selection(_attempt_target(attempt, choices)).model
        return _to_attempt(attempt, model), hydrated

    async def route(
        self,
        id: UUID,
        token: str,
    ) -> tuple[ExecutorTarget, list[ExecutorTarget]] | None:
        """The executor this attempt runs on, and its run's executors in order."""
        attempt = await self.session.scalar(
            select(AgentRunAttemptRecord).where(
                AgentRunAttemptRecord.id == id,
                AgentRunAttemptRecord.token_hash == hash_token(token),
                # NOTE: a failure already reported has rested its executor; this is a resend
                AgentRunAttemptRecord.status != 'failed',
            ),
        )
        if attempt is None:
            return None
        order = await self._executor_choices_for([attempt.agent_run_id])
        choices = order.get(attempt.agent_run_id, {})
        target = _attempt_target(attempt, choices)
        return target, list(choices.values())

    async def event_credential(
        self,
        token: str,
        now: datetime,
        *,
        lock: bool = False,
    ) -> Run | None:
        query = (
            select(AgentRunRecord)
            .join(
                AgentRunAttemptRecord,
                AgentRunAttemptRecord.agent_run_id == AgentRunRecord.id,
            )
            .where(
                AgentRunAttemptRecord.token_hash == hash_token(token),
                AgentRunAttemptRecord.status == 'running',
                AgentRunAttemptRecord.lease_until > now,
                AgentRunAttemptRecord.deadline_at > now,
                AgentRunRecord.status == 'running',
                AgentRunRecord.conversation_id.is_not(None),
                AgentRunRecord.agent != 'unknown',
            )
        )
        if lock:
            query = query.with_for_update(
                key_share=True,
                of=(AgentRunRecord, AgentRunAttemptRecord),
            )
        row = await self.session.scalar(query)
        if row is None or _discussion_speaker(row):
            return None
        return await self._hydrate_one(row)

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
                # NOTE: a cancelled run keeps its attempt running until the runner reports
                AgentRunRecord.status == 'running',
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
            .with_for_update(key_share=True),
        )
        if attempt is None:
            return None
        return attempt, await self._claimed_run(attempt.agent_run_id)

    async def _claimed_run(self, id: UUID) -> AgentRunRecord:
        run = await self.session.get(
            AgentRunRecord,
            id,
            with_for_update={'key_share': True},
        )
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
        lease: timedelta,
        clock: ClockContract,
    ) -> RunClaim:
        """A running API run for a turn this process answers now."""
        now = clock.now()
        chat_id = await upsert_conversation(
            self.session,
            self.guid,
            origin.channel,
            origin.chat,
            now,
        )
        conversation = await bind_conversation(
            self.session,
            self.guid,
            chat_id,
            now,
            conversation_id=origin.conversation_id,
            thread_key=origin.thread_key,
        )
        if origin.run_claim is not None:
            await check_claim(self.session, acting_claim(origin), 'write')
        # NOTE: the chat may have kept it waiting, and a lease counts from when it is granted
        now = clock.now()
        run_id = self.guid.generate()
        schedule_id = (
            origin.trigger_schedule_id if origin.interaction_id is None else None
        )
        self.session.add(
            AgentRunRecord(
                id=run_id,
                chat_id=chat_id,
                conversation_id=conversation.id,
                schedule_id=schedule_id,
                task_id=await inherited_task(
                    self.session,
                    schedule=schedule_id,
                    interaction=origin.interaction_id,
                    parent=origin.run_id,
                ),
                interaction_id=origin.interaction_id,
                parent_run_id=origin.run_id,
                parent_claim=origin.run_claim.number if origin.run_claim else None,
                account_id=parse_guid(origin.account),
                agent=origin.agent,
                runtime_kind='api',
                kind=TURN,
                session_mode='shared',
                status='running',
                workspace_key=_workspace(conversation),
                prompt=prompt,
                payload={},
                origin_scope=origin.model_dump(mode='json'),
                depth=origin.depth,
                notify_policy='none',
                timeout_s=timeout_s,
                attempt_count=1,
                max_attempts=1,
                not_before_at=now + lease,
                created_by=creator,
                created_at=now,
                updated_at=now,
            ),
        )
        await self.session.flush()
        return RunClaim(run=run_id, number=1)

    async def prevent_replay(self, claim: RunClaim) -> None:
        await check_claim(self.session, claim, 'write')
        await self.session.execute(
            update(AgentRunRecord)
            .where(AgentRunRecord.id == claim.run)
            .values(max_attempts=AgentRunRecord.attempt_count),
        )

    async def take_steers(self, claim: RunClaim, now: datetime) -> list[RunSteer]:
        pending = select(AgentRunSteerRecord).where(
            AgentRunSteerRecord.agent_run_id == claim.run,
            AgentRunSteerRecord.consumed_at.is_(None),
        )
        # Even a row lock writes WAL. Only a poll that might consume a steer needs it.
        if not await self.session.scalar(select(pending.exists())):
            await check_claim(self.session, claim, 'read')
            return []
        await check_claim(self.session, claim, 'write')
        records = list(
            await self.session.scalars(
                pending.order_by(
                    AgentRunSteerRecord.created_at,
                    AgentRunSteerRecord.id,
                ).with_for_update(key_share=True, skip_locked=True),
            ),
        )
        for record in records:
            record.consumed_at = now
        return [
            RunSteer(text=record.text, account=record.account_id) for record in records
        ]

    async def hold_local(
        self,
        claim: RunClaim,
        lease: timedelta,
        clock: ClockContract,
    ) -> bool:
        """Renew the lease of a running API run; False once its worker has lost it."""
        record = await self._lock_local(claim.run)
        if record is None or record.status != 'running' or record.claim != claim.number:
            return False
        # NOTE: read once the row is held, so that waiting for it takes nothing off the lease
        now = clock.now()
        record.not_before_at = now + lease
        # NOTE: after a clock rollback, avoid the start time reserved for unleased v0.18 turns
        if record.not_before_at == record.created_at:
            record.not_before_at -= timedelta.resolution
        record.updated_at = now
        return True

    async def status(self, run: UUID) -> str | None:
        return await self.session.scalar(
            select(AgentRunRecord.status).where(AgentRunRecord.id == run),
        )

    async def finish_local(
        self,
        claim: RunClaim,
        outcome: LocalOutcome,
        error: str | None,
        now: datetime,
    ) -> None:
        record = await self._ending(claim.run, now)
        if record is None or record.claim != claim.number:
            return
        if outcome != 'succeeded' and record.status != 'succeeded':
            await self._release(claim.run)
        if record.finished_at is not None:
            return
        if record.status == 'cancelled':
            if not _http_turn(record):
                await self._tell_unfinished(record, now)
        else:
            record.status = outcome
            record.error = error
        record.finished_at = now
        record.updated_at = now
        await self._terminal(record)
        await self.wake('finished')

    async def _tell_unfinished(self, run: AgentRunRecord, now: datetime) -> None:
        """Name what a stopped turn had begun; whoever stopped it cannot see the outcome."""
        events = EventRepository(self.session, self.guid, now)
        for notice in unfinished_notice(await events.unfinished(run.id)):
            await tell_chat(events, run, notice)

    async def _ending(self, run: UUID, now: datetime) -> AgentRunRecord | None:
        """The run's row, locked after its conversation like a press locks its card."""
        place = (
            await self.session.execute(
                select(AgentRunRecord.chat_id, AgentRunRecord.conversation_id).where(
                    AgentRunRecord.id == run,
                ),
            )
        ).one_or_none()
        if place is None:
            return None
        if place.chat_id is not None and place.conversation_id is not None:
            await bind_conversation(
                self.session,
                self.guid,
                place.chat_id,
                now,
                conversation_id=place.conversation_id,
            )
        return await self._lock_local(run)

    async def _lock_local(self, run: UUID) -> AgentRunRecord | None:
        # NOTE: lock enclosing turns first, even when the child is finishing a cancellation
        if not await enclosing_held(self.session, run):
            return None
        record = await self.session.get(
            AgentRunRecord,
            run,
            populate_existing=True,
            with_for_update={'key_share': True},
        )
        if record and _orphaned(record):
            return None
        return record

    async def _spent(self, run: AgentRunRecord) -> bool:
        return run.interaction_id is not None and bool(
            await self.session.scalar(
                select(
                    exists().where(
                        InteractionApprovalRecord.interaction_id == run.interaction_id,
                    ),
                ),
            ),
        )

    async def _release(self, run: UUID) -> bool:
        """Settle the approval cards of a turn that ended badly and of its helpers."""
        if self.interactions is None:
            return False
        family = select(AgentRunRecord.id).where(AgentRunRecord.id == run)
        turns = family.cte('family', recursive=True)
        turns = turns.union(
            select(AgentRunRecord.id).where(
                AgentRunRecord.parent_run_id == turns.c.id,
                AgentRunRecord.kind == TURN,
            ),
        )
        return await self.interactions.release(
            self.session,
            tuple(await self.session.scalars(select(turns.c.id))),
        )

    async def interrupted(
        self,
        channel: str,
        chat: str,
        message: str,
        interaction: UUID | None,
        now: datetime,
    ) -> Interruption:
        """End the turn a stopped process left for the message, and say how far it got."""
        events = EventRepository(self.session, self.guid, now)
        asked = None
        if interaction is None:
            mapping = await DeliveryRepository(self.session, self.guid).lookup(
                channel,
                chat,
                message,
            )
            if mapping is not None:
                asked = await self.session.get(EventRecord, mapping.event_id)
            if asked is None:
                return Interruption(progress='untouched')
        found = await self.session.scalar(
            select(AgentRunRecord.id)
            .where(
                AgentRunRecord.interaction_id == interaction
                if asked is None
                else AgentRunRecord.id == asked.agent_run_id,
            )
            .order_by(AgentRunRecord.created_at.desc(), AgentRunRecord.id.desc())
            .limit(1),
        )
        run = None if found is None else await self._ending(found, now)
        told = asked is not None and await events.told(asked.id)
        if run is None:
            return Interruption(progress='answered' if told else 'untouched')
        done = run.status in {'succeeded', 'cancelled'} or (
            await events.completed_output([run.id]) is not None
        )
        if run.finished_at is None:
            if run.status == 'running':
                run.status = 'succeeded' if done else 'failed'
                run.error = None if done else STOPPED
            else:
                await self._tell_unfinished(run, now)
            run.finished_at = now
            run.updated_at = now
            await self._terminal(run)
            await self.wake('finished')
        # NOTE: an approval already being carried out is answered by the turn that does it
        carried = run.status != 'succeeded' and await self._release(run.id)
        if told or done:
            return Interruption(progress='answered')
        delegated = (
            await self.session.execute(
                select(
                    AgentRunRecord.id,
                    AgentRunRecord.attempt_count,
                    AgentRunRecord.finished_at,
                ).where(
                    AgentRunRecord.parent_run_id == run.id,
                    AgentRunRecord.kind == TURN,
                    AgentRunRecord.runtime_kind == 'runner',
                ),
            )
        ).all()
        claimed = any(row.attempt_count for row in delegated)
        return Interruption(
            progress='answered'
            if carried
            else 'acted'
            if claimed or await events.acted(run.id) or await self._spent(run)
            else 'untouched',
            interaction=run.interaction_id,
            unfinished=await events.unfinished(run.id),
            delegated=tuple(row.id for row in delegated if row.finished_at is None),
        )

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
