import secrets
from datetime import datetime, timedelta
from functools import lru_cache
from uuid import UUID

from sqlalchemy import (
    DateTime,
    Select,
    and_,
    bindparam,
    column,
    exists,
    func,
    or_,
    select,
    table,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.contracts.notices import Notice
from app.contracts.runs import (
    DELIVERY_LEASE,
    RUN_LEASE,
    TURN_LEASE,
    BegunRun,
    QueuedTurn,
    RunClaim,
    RunOrigin,
)
from app.core.channels import topic_key
from app.core.executors import executor_selection
from app.features.conversations.providers import (
    DeliveryRepository,
    Event,
    EventRecord,
    EventRepository,
    bind_conversation,
)
from app.features.interactions.contracts import InteractionServiceContract
from app.features.interactions.providers import InteractionRecord
from app.features.runs.entities import SCHEDULED, TURN, job_title
from app.features.runs.sources.sqlalchemy import (
    AgentRunRecord,
    AgentRunSteerRecord,
    TriggerScheduleRecord,
)
from lib.database import GUID
from lib.guid import GUIDContract, parse_guid
from lib.temporal import ClockContract

from .jobs import JOB_FAILURES, settle_job
from .repository import (
    RunRepository,
    _discussion_speaker,
    _workspace,
    lease_lapsed,
    tell_chat,
    unfinished_notice,
)

MAX_ATTEMPTS = 3
RETRY = timedelta(seconds=30)
_STEP = 2**32
# NOTE: the turns whose answer another worker can still deliver after a takeover
CHATS = ('http:', 'telegram:', 'continuation:')

_ACCOUNT = table('identity_account', column('id', GUID()), schema='public')


@lru_cache(maxsize=8)
def _claimable(
    topic: bool | None,
    sources: tuple[str, ...],
) -> Select[AgentRunRecord]:
    # Building this costs far more than running it, so only the time changes per claim.
    now = bindparam('now', type_=DateTime(timezone=True))
    run = AgentRunRecord
    other = aliased(AgentRunRecord)
    earlier = tuple_(other.created_at, other.id) < tuple_(run.created_at, run.id)
    # SKIP LOCKED skips candidates only. A locked predecessor still holds its place.
    waiting = exists().where(
        other.runtime_kind == 'api',
        other.finished_at.is_(None),
        other.id != run.id,
        other.topic_key == run.topic_key,
        or_(
            other.status.in_(('running', 'cancelled')),
            and_(run.status == 'queued', earlier),
        ),
    )
    delivery = run.created_by.startswith('trigger:')
    schedule = run.created_by.startswith(SCHEDULED)
    job = run.created_by.startswith('job:')
    chat = or_(
        run.created_by.startswith('continuation:'),
        run.created_by.startswith('http:'),
        run.created_by.startswith('telegram:'),
    )
    lapsed = or_(
        and_(delivery, lease_lapsed(run.not_before_at, DELIVERY_LEASE, now)),
        and_(or_(schedule, job), lease_lapsed(run.not_before_at, RUN_LEASE, now)),
        and_(
            ~delivery,
            ~schedule,
            ~job,
            lease_lapsed(run.not_before_at, TURN_LEASE, now),
        ),
    )
    query = select(run).where(
        run.runtime_kind == 'api',
        or_(
            and_(run.kind == TURN, ~job, or_(~chat, run.topic_key.is_not(None))),
            and_(
                job,
                run.kind == 'job',
                run.topic_key.is_(None),
                or_(
                    run.status == 'running',
                    run.expires_at.is_(None),
                    run.expires_at > now,
                ),
            ),
        ),
        run.parent_claim.is_(None),
        run.finished_at.is_(None),
        or_(*(run.created_by.startswith(prefix) for prefix in sources)),
        or_(
            and_(run.status == 'queued', run.not_before_at <= now),
            and_(run.status == 'running', lapsed),
        ),
    )
    if topic is not None:
        query = query.where(
            run.topic_key.is_not(None) if topic else run.topic_key.is_(None),
        )
    if topic is not False:
        query = query.where(or_(run.topic_key.is_(None), ~waiting))
    return (
        query.order_by(run.not_before_at, run.id)
        .limit(1)
        .with_for_update(key_share=True, of=run, skip_locked=True)
    )


class TurnRepository:
    """Claim queued API turns and settle them under the claim that earned the result."""

    def __init__(
        self,
        session: AsyncSession,
        guid: GUIDContract,
        interactions: InteractionServiceContract | None = None,
    ) -> None:
        self.session = session
        self.guid = guid
        self.runs = RunRepository(session, guid, interactions)

    async def under_way(self, schedule: UUID) -> bool:
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        AgentRunRecord.schedule_id == schedule,
                        AgentRunRecord.runtime_kind == 'api',
                        AgentRunRecord.finished_at.is_(None),
                    ),
                ),
            ),
        )

    async def queue(
        self,
        schedule: TriggerScheduleRecord,
        origin: RunOrigin,
        due: datetime,
        now: datetime,
    ) -> None:
        conversation = await bind_conversation(
            self.session,
            self.guid,
            schedule.chat_id,
            now,
            thread_key=origin.thread_key,
        )
        id = self.guid.generate()
        origin = origin.model_copy(update={'conversation_id': conversation.id})
        self.session.add(
            AgentRunRecord(
                id=id,
                chat_id=schedule.chat_id,
                conversation_id=conversation.id,
                schedule_id=schedule.id,
                task_id=schedule.task_id,
                # NOTE: a deleted account must not stop the schedules due with this one
                account_id=await self.session.scalar(
                    select(_ACCOUNT.c.id).where(
                        _ACCOUNT.c.id == parse_guid(origin.account),
                    ),
                ),
                agent=origin.agent,
                runtime_kind='api',
                kind=TURN,
                session_mode='isolated',
                status='queued',
                workspace_key=f'run:{id}',
                prompt=schedule.prompt,
                payload={},
                origin_scope=origin.model_dump(mode='json'),
                depth=origin.depth,
                notify_policy='none',
                timeout_s=schedule.timeout_s,
                max_attempts=MAX_ATTEMPTS,
                not_before_at=now,
                idempotency_key=f'{schedule.id}:{due.isoformat()}',
                created_by=f'{SCHEDULED}{origin.agent}',
                created_at=now,
                updated_at=now,
            ),
        )
        await self.session.flush()
        await self.runs.wake('queued')

    async def continuation(
        self,
        chat: UUID,
        origin: RunOrigin,
        prompt: str,
        task: UUID | None,
        now: datetime,
    ) -> None:
        segment = await bind_conversation(
            self.session,
            self.guid,
            chat,
            now,
            conversation_id=origin.conversation_id,
            thread_key=origin.thread_key,
        )
        key = topic_key(chat, segment.thread_key)
        tail = await self.session.scalar(
            select(func.max(AgentRunRecord.created_at)).where(
                AgentRunRecord.topic_key == key,
                AgentRunRecord.finished_at.is_(None),
            ),
        )
        self.session.add(
            AgentRunRecord(
                id=self.guid.generate(),
                chat_id=chat,
                conversation_id=segment.id,
                topic_key=key,
                parent_run_id=origin.run_id,
                interaction_id=origin.interaction_id,
                task_id=task,
                account_id=await self.session.scalar(
                    select(_ACCOUNT.c.id).where(
                        _ACCOUNT.c.id == parse_guid(origin.account),
                    ),
                ),
                agent=origin.agent,
                runtime_kind='api',
                kind=TURN,
                status='queued',
                workspace_key=_workspace(segment),
                prompt=prompt,
                payload={},
                origin_scope=origin.model_dump(mode='json'),
                depth=origin.depth,
                notify_policy='none',
                timeout_s=300,
                max_attempts=MAX_ATTEMPTS,
                not_before_at=now,
                created_by=f'continuation:{origin.channel}',
                created_at=max(now, tail + timedelta.resolution) if tail else now,
                updated_at=now,
            ),
        )
        await self.session.flush()
        await self.runs.wake('queued')

    async def claim(
        self,
        now: datetime,
        *,
        topic: bool | None = None,
        sources: tuple[str, ...] = (SCHEDULED, 'trigger:'),
    ) -> QueuedTurn | None:
        row = await self.session.scalar(_claimable(topic, sources), {'now': now})
        if row is None:
            return None
        source = row.created_by.partition(':')[0] + ':'
        abandoned = row.status == 'running'
        # v0.18 counts failed deliveries, but counts scheduled attempts on entry.
        failures = row.attempt_count + int(abandoned and source == 'trigger:')
        row.status = 'running'
        row.attempt_count = failures + int(source != 'trigger:')
        row.updated_at = now
        saved = None
        blocked = False
        begun = None
        if (
            not abandoned
            and row.interaction_id is not None
            and source in ('telegram:', 'continuation:')
        ):
            # A previous turn may have closed or spent the approval while this one waited.
            state = await self.session.scalar(
                select(InteractionRecord.status).where(
                    InteractionRecord.id == row.interaction_id,
                ),
            )
            if state != 'resolved' or await self.runs._spent(row):
                saved = ''
        if source == 'trigger:' and isinstance(row.output, dict):
            answer = row.output.get('answer')
            if isinstance(answer, str):
                saved = answer
        if (
            source == 'telegram:'
            and isinstance(row.payload, dict)
            and row.payload.get('command') == 'done'
        ):
            # The command notice and the marker committed together.
            saved = ''
        if saved is None and (abandoned or failures):
            family = await self._family(row.id)
            # Race the runner for the child row before deciding whether a retry is safe.
            stopped = await self.session.scalar(
                update(AgentRunRecord)
                .where(
                    AgentRunRecord.id.in_(family),
                    AgentRunRecord.runtime_kind == 'runner',
                    AgentRunRecord.kind == TURN,
                    AgentRunRecord.status == 'queued',
                    AgentRunRecord.attempt_count == 0,
                )
                .values(status='cancelled', finished_at=now, updated_at=now)
                .returning(AgentRunRecord.id),
            )
            if stopped is not None:
                await self.runs.wake('finished')
            event = await EventRepository(
                self.session,
                self.guid,
                now,
            ).completed_output(family)
            if event is not None:
                saved = (
                    str(event.body.get('text', ''))
                    if isinstance(event.body, dict)
                    else ''
                )
            else:
                if source in CHATS:
                    begun = await self._begun(row.id)
                # NOTE: waiting for a runner's run repeats none of what the runners did
                acted_in = [row.id] if begun else family
                blocked = (
                    failures >= row.max_attempts
                    or await self._failure_recorded(row)
                    or await self._acted(row, acted_in)
                )
                if not blocked and (begun is None or begun.status == 'failed'):
                    # NOTE: a steer handed to a run was created there as it was consumed here
                    handed = select(AgentRunSteerRecord.created_at).where(
                        AgentRunSteerRecord.agent_run_id == (begun and begun.id),
                    )
                    await self.session.execute(
                        update(AgentRunSteerRecord)
                        .where(
                            AgentRunSteerRecord.agent_run_id == row.id,
                            AgentRunSteerRecord.consumed_at.not_in(handed),
                        )
                        .values(consumed_at=None),
                    )
        lease = (
            DELIVERY_LEASE
            if source == 'trigger:'
            else RUN_LEASE
            if source in (SCHEDULED, 'job:')
            else TURN_LEASE
        )
        row.not_before_at = now + lease
        await self.session.flush()
        # A crash can take this claim back; a random step keeps its number from recurring.
        number = await self.session.scalar(
            update(AgentRunRecord)
            .where(AgentRunRecord.id == row.id)
            .values(claim=AgentRunRecord.claim + secrets.randbelow(_STEP))
            .returning(AgentRunRecord.claim)
            .execution_options(synchronize_session=False),
        )
        if number is None:
            raise LookupError('Missing claimed turn')
        reached = None
        if begun is not None and not blocked:
            begun.parent_claim = number
            await self.session.flush()
            targets = (await self.runs._executors_for([begun.id]))[begun.id]
            executors = tuple(executor_selection(target) for target in targets)
            deadline = begun.created_at + timedelta(seconds=begun.timeout_s)
            reached = BegunRun(begun.id, begun.agent, executors, deadline)
        return QueuedTurn(
            claim=RunClaim(row.id, number, reached),
            source=source,
            prompt=row.prompt,
            origin=row.origin_scope,
            payload=row.payload,
            abandoned=abandoned,
            failures=failures,
            saved=saved,
            blocked=blocked,
            lease=lease,
            waited=now - row.created_at,
        )

    async def hold(
        self,
        turn: QueuedTurn,
        lease: timedelta,
        clock: ClockContract,
    ) -> bool:
        """Renew the claim; False once it was cancelled or taken over."""
        return await self.runs.hold_local(turn.claim, lease, clock)

    async def hand_over(self, turn: QueuedTurn, now: datetime) -> None:
        """Give the claim up, so that another worker need not wait for its lease."""
        await self.session.execute(
            update(AgentRunRecord)
            .where(
                AgentRunRecord.id == turn.claim.run,
                AgentRunRecord.status == 'running',
                AgentRunRecord.claim == turn.claim.number,
            )
            .values(not_before_at=now, updated_at=now),
        )

    async def end(
        self,
        turn: QueuedTurn,
        error: str | None,
        now: datetime,
    ) -> tuple[UUID, ...]:
        """Settle the claim: done, tried again later, or failed with a notice in the chat.

        Returns the runner runs the turn left behind, for the caller to cancel.
        """
        run = await self.runs._ending(turn.claim.run, now)
        if (
            run is None
            or run.finished_at is not None
            or run.status not in {'running', 'cancelled'}
            or run.claim != turn.claim.number
        ):
            return ()
        events = EventRepository(self.session, self.guid, now)
        if run.status == 'cancelled':
            await self.runs.finish_local(turn.claim, 'cancelled', None, now)
        elif error is None:
            saved = (
                await events.completed_output(await self._family(run.id))
                if turn.source == 'job:'
                else None
            )
            await self._success(turn, run, saved, now)
            return ()
        else:
            family = await self._family(run.id)
            saved = await events.completed_output(family)
            checkpoint = (
                turn.source == 'trigger:'
                and isinstance(run.output, dict)
                and isinstance(run.output.get('answer'), str)
            )
            if checkpoint or saved is not None or turn.saved is not None:
                if turn.source == 'trigger:' and not checkpoint:
                    # The isolated answer still needs its result event in the original chat.
                    await self.hand_over(turn, now)
                else:
                    await self._success(turn, run, saved, now)
                return ()
            acted = await self._acted(run, family)
            tries = turn.failures + int(not turn.blocked)
            if turn.source not in CHATS and not acted and tries < run.max_attempts:
                run.attempt_count = tries
                run.status = 'queued'
                run.error = error
                run.not_before_at = now + RETRY
                run.updated_at = now
                await self.runs.wake('queued')
            else:
                # Increasing the counter on a running row would mint another claim.
                await self.runs.finish_local(turn.claim, 'failed', error, now)
                run.attempt_count = tries
                if turn.source == 'job:':
                    await settle_job(
                        self.session,
                        self.guid,
                        run,
                        answer=None,
                        acted=acted,
                        now=now,
                    )
                elif turn.source != 'http:' and not await self._failure_recorded(run):
                    await self._tell(
                        run,
                        acted=acted,
                        events=events,
                        family=family,
                    )
        return tuple(
            await self.session.scalars(
                select(AgentRunRecord.id).where(
                    AgentRunRecord.parent_run_id == run.id,
                    AgentRunRecord.kind == TURN,
                    AgentRunRecord.finished_at.is_(None),
                ),
            ),
        )

    async def _success(
        self,
        turn: QueuedTurn,
        run: AgentRunRecord,
        saved: Event | None,
        now: datetime,
    ) -> None:
        if turn.source != 'job:':
            await self.runs.finish_local(turn.claim, 'succeeded', None, now)
            return
        body = saved.body if saved is not None and isinstance(saved.body, dict) else {}
        answer = str(body.get('text', '')) if saved is not None else turn.saved
        answering = body.get('answering')
        ending = answering.get('job_ending') if isinstance(answering, dict) else None
        failure = JOB_FAILURES.get(ending) if isinstance(ending, str) else None
        if failure or answer is None:
            await self.runs.finish_local(
                turn.claim,
                'failed',
                failure or 'job ended without an answer',
                now,
            )
        else:
            await self.runs.finish_local(turn.claim, 'succeeded', None, now)
        await settle_job(
            self.session,
            self.guid,
            run,
            answer=answer,
            acted=failure is not None
            and await self._acted(run, await self._family(run.id)),
            now=now,
        )

    async def _failure_recorded(self, run: AgentRunRecord) -> bool:
        if not run.created_by.startswith('telegram:') or not isinstance(
            run.output,
            dict,
        ):
            return False
        marker = run.output.get('telegram_failure_event')
        if not isinstance(marker, str) or (event := parse_guid(marker)) is None:
            return False
        if not await DeliveryRepository(self.session, self.guid).for_event(event):
            return False
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        EventRecord.id == event,
                        EventRecord.agent_run_id == run.id,
                        EventRecord.kind == 'notice',
                        EventRecord.author == 'system',
                        EventRecord.body['code']
                        .as_string()
                        .in_(
                            (
                                'message_processing_failed',
                                'voice_unreadable',
                                'media_unreadable',
                                'input_too_large',
                                'input_unsupported',
                            ),
                        ),
                        EventRecord.body['delivery']['enabled'].as_boolean().is_(True),
                    ),
                ),
            ),
        )

    async def _begun(self, turn: UUID) -> AgentRunRecord | None:
        """The last run of the turn that a runner began."""
        run = await self.session.scalar(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.parent_run_id == turn,
                AgentRunRecord.runtime_kind == 'runner',
                AgentRunRecord.kind == TURN,
                AgentRunRecord.attempt_count > 0,
            )
            .order_by(AgentRunRecord.created_at.desc())
            .limit(1),
        )
        return None if run is None or _discussion_speaker(run) else run

    async def _family(self, run: UUID) -> list[UUID]:
        turns = (
            select(AgentRunRecord.id)
            .where(AgentRunRecord.id == run)
            .cte(recursive=True)
        )
        turns = turns.union(
            select(AgentRunRecord.id).where(
                AgentRunRecord.parent_run_id == turns.c.id,
                AgentRunRecord.kind == TURN,
            ),
        )
        return list(await self.session.scalars(select(turns.c.id)))

    async def _acted(self, run: AgentRunRecord, family: list[UUID]) -> bool:
        return await self.runs._spent(run) or bool(
            await self.session.scalar(
                select(
                    or_(
                        exists().where(
                            EventRecord.agent_run_id.in_(family),
                            or_(
                                EventRecord.kind == 'tool_call',
                                and_(
                                    EventRecord.kind == 'message',
                                    EventRecord.author == 'agent',
                                    EventRecord.body['text'].as_string() != '',
                                ),
                            ),
                        ),
                        exists().where(
                            AgentRunRecord.id.in_(family),
                            AgentRunRecord.runtime_kind == 'runner',
                            AgentRunRecord.attempt_count > 0,
                        ),
                    ),
                ),
            ),
        )

    async def _tell(
        self,
        run: AgentRunRecord,
        *,
        acted: bool,
        events: EventRepository,
        family: list[UUID],
    ) -> None:
        if run.conversation_id is None:
            return
        unfinished = []
        for member in family:
            unfinished.extend(await events.unfinished(member))
        if run.created_by.startswith(SCHEDULED):
            notice = Notice(
                code='schedule_failed_midway' if acted else 'schedule_failed',
                params={'job': job_title(run.prompt)},
                lines=unfinished_notice(tuple(unfinished)),
            )
        else:
            notice = Notice(
                code='message_failed_midway' if acted else 'message_processing_failed',
                lines=unfinished_notice(tuple(unfinished)),
            )
        await tell_chat(events, run, notice)
