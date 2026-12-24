from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, column, exists, or_, select, table, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.notices import Notice
from app.contracts.runs import RUN_LEASE, RunClaim, RunOrigin
from app.features.conversations.providers import (
    EventDraft,
    EventRecord,
    EventRepository,
    bind_conversation,
)
from app.features.interactions.contracts import InteractionServiceContract
from app.features.notices.providers import notice_body
from app.features.runs.entities import SCHEDULED, TURN
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TriggerScheduleRecord
from lib.database import GUID
from lib.guid import GUIDContract, parse_guid
from lib.temporal import ClockContract

from .repository import RunRepository, lease_lapsed

MAX_ATTEMPTS = 3
RETRY = timedelta(seconds=30)
_EXCERPT = 80

_ACCOUNT = table('identity_account', column('id', GUID()), schema='public')


@dataclass(frozen=True)
class BackgroundTurn:
    claim: RunClaim
    prompt: str
    origin: RunOrigin
    # NOTE: its last worker went silent, so nobody knows yet how far the turn got
    abandoned: bool

    @property
    def id(self) -> UUID:
        return self.claim.run


class BackgroundTurnRepository:
    """The turns a schedule started, which a worker answers beside the chat."""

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

    async def claim(self, now: datetime, lease: timedelta) -> BackgroundTurn | None:
        """The next turn that waits, or that its worker left, held until `lease` passes."""
        run = await self.session.scalar(
            select(AgentRunRecord)
            .where(
                AgentRunRecord.runtime_kind == 'api',
                AgentRunRecord.finished_at.is_(None),
                AgentRunRecord.created_by.startswith(SCHEDULED),
                or_(
                    and_(
                        AgentRunRecord.status == 'queued',
                        AgentRunRecord.not_before_at <= now,
                    ),
                    and_(
                        AgentRunRecord.status == 'running',
                        lease_lapsed(AgentRunRecord.not_before_at, RUN_LEASE, now),
                    ),
                ),
            )
            .order_by(AgentRunRecord.not_before_at, AgentRunRecord.id)
            .limit(1)
            .with_for_update(key_share=True, skip_locked=True),
        )
        if run is None:
            return None
        abandoned = run.status == 'running'
        run.status = 'running'
        run.attempt_count += 1
        run.not_before_at = now + lease
        run.updated_at = now
        await self.session.flush()
        await self.session.refresh(run, ['claim'])
        return BackgroundTurn(
            claim=RunClaim(run=run.id, number=run.claim),
            prompt=run.prompt,
            origin=RunOrigin.model_validate(run.origin_scope, strict=False),
            abandoned=abandoned,
        )

    async def hold(
        self,
        turn: BackgroundTurn,
        lease: timedelta,
        clock: ClockContract,
    ) -> bool:
        """Renew the claim; False once it was cancelled or taken over."""
        return await self.runs.hold_local(turn.claim, lease, clock)

    async def hand_over(self, turn: BackgroundTurn, now: datetime) -> None:
        """Give the claim up, so that another worker need not wait for its lease."""
        await self.session.execute(
            update(AgentRunRecord)
            .where(
                AgentRunRecord.id == turn.id,
                AgentRunRecord.status == 'running',
                AgentRunRecord.claim == turn.claim.number,
            )
            .values(not_before_at=now, updated_at=now),
        )

    async def end(
        self,
        turn: BackgroundTurn,
        error: str | None,
        now: datetime,
    ) -> tuple[UUID, ...]:
        """Settle the claim: done, tried again later, or failed with a notice in the chat.

        Returns the runner runs the turn left behind, for the caller to cancel.
        """
        run = await self.runs._ending(turn.id, now)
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
        elif error is None or await events.completed_output([run.id]) is not None:
            await self.runs.finish_local(turn.claim, 'succeeded', None, now)
            return ()
        else:
            acted = await self._acted(run.id)
            # NOTE: finding a turn abandoned is no try of its own
            tries = run.attempt_count - turn.abandoned
            if not acted and tries < run.max_attempts:
                run.status = 'queued'
                run.attempt_count = tries
                run.error = error
                run.not_before_at = now + RETRY * tries
                run.updated_at = now
                await self.runs.wake('queued')
            else:
                await self.runs.finish_local(turn.claim, 'failed', error, now)
                await self._tell(run, acted=acted, events=events)
        return tuple(
            await self.session.scalars(
                select(AgentRunRecord.id).where(
                    AgentRunRecord.parent_run_id == run.id,
                    AgentRunRecord.kind == TURN,
                    AgentRunRecord.finished_at.is_(None),
                ),
            ),
        )

    async def _acted(self, run: UUID) -> bool:
        """Whether the turn used a tool, said something or reached a runner."""
        return bool(
            await self.session.scalar(
                select(
                    or_(
                        exists().where(
                            EventRecord.agent_run_id == run,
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
                            AgentRunRecord.parent_run_id == run,
                            AgentRunRecord.kind == TURN,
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
    ) -> None:
        if run.conversation_id is None:
            return
        line = run.prompt.strip().partition('\n')[0]
        job = line if len(line) <= _EXCERPT else f'{line[: _EXCERPT - 1]}…'
        notice = Notice(
            code='schedule_failed_midway' if acted else 'schedule_failed',
            params={'job': job},
        )
        await events.append(
            run.conversation_id,
            [
                EventDraft(
                    kind='notice',
                    author='system',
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
