from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import override
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.contracts.runs import ExecutorSelection, RunOrigin, ScheduledTurnContract
from app.core.config.registry import HuginnConfig
from app.core.recurrence import coerce_rrule, next_occurrence
from app.features.conversations.contracts import ConversationServiceContract
from app.features.conversations.providers import (
    bind_conversation,
    lock_chats,
)
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .config import RUNNERS
from .contracts import ScheduleServiceContract
from .entities import RunScope, RunSpec, Schedule, ScheduleSpec, check_kind
from .exceptions import InvalidRunError
from .repositories import RunRepository
from .repositories.background import BackgroundTurnRepository
from .repositories.schedules import ScheduleRepository, schedule_thread, to_schedule
from .services import check_run
from .sources.sqlalchemy import TriggerScheduleRecord

# NOTE: schedules overdue past this window are skipped so downtime never triggers catch-up runs
MISSED_GRACE = timedelta(minutes=5)


def next_run(
    expr: str,
    timezone: str,
    after: datetime,
    *,
    dtstart: datetime | None = None,
) -> datetime:
    try:
        candidate = next_occurrence(expr, timezone, after, dtstart=dtstart)
    except ValueError as error:
        raise InvalidRunError(str(error)) from error
    if candidate is None:
        raise InvalidRunError(
            f'Schedule has no upcoming occurrences: {expr!r} in {timezone!r}',
        )
    return candidate


def resume_schedule(record: TriggerScheduleRecord, now: datetime) -> None:
    """Run it again from its next occurrence on, not from the ones it missed."""
    following = next_occurrence(
        record.rrule,
        record.time_zone,
        now,
        dtstart=record.dtstart_at,
    )
    record.next_run_at = following
    record.status = 'completed' if following is None else 'active'
    record.updated_at = now


def _agent_name(creator: str, origin: RunOrigin | None) -> str | None:
    if origin is not None:
        return origin.agent
    if creator.startswith('agent:'):
        return creator.removeprefix('agent:') or None
    return None


class ScheduleService(ScheduleServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        *,
        turns: Callable[[], ScheduledTurnContract | None] = lambda: None,
        compaction: Callable[[], ConversationServiceContract | None] = lambda: None,
        logger: Logger | None = None,
        grace: timedelta = MISSED_GRACE,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock
        self.config = config
        self.turns = turns
        self.compaction = compaction
        self.logger = logger
        self.grace = grace

    @override
    async def for_conversation(self, scope: RunScope) -> list[Schedule]:
        async with self.database.session() as session:
            return await ScheduleRepository(session, self.guid).for_conversation(scope)

    @override
    async def save(
        self,
        scope: RunScope,
        spec: ScheduleSpec,
        id: UUID | None = None,
    ) -> Schedule:
        canonical, due = self.prepare(scope, spec)
        if due is None:
            raise InvalidRunError('Schedule has no upcoming occurrence')
        now = self.clock.now()
        async with self.database.transaction() as session:
            return await ScheduleRepository(session, self.guid).save(
                scope,
                canonical,
                due,
                id,
                now,
            )

    @override
    def prepare(
        self,
        scope: RunScope,
        spec: ScheduleSpec,
        *,
        timing: tuple[datetime, datetime | None] | None = None,
    ) -> tuple[ScheduleSpec, datetime | None]:
        if not scope.channel or not scope.chat or not spec.prompt.strip():
            raise InvalidRunError('A schedule needs a conversation and a prompt.')
        if spec.executor is not None:
            check_kind(spec.kind)
            selected = scope.select(spec.executor)
            spec = spec.model_copy(update={'executor': selected})
            check_run(self.config, scope, spec.kind, (selected,))
        else:
            agent = _agent_name(scope.creator, spec.origin_scope)
            runner = self.turns()
            if agent is None or (runner is not None and not runner.accepts(agent)):
                raise InvalidRunError('A native schedule needs a configured agent.')
        try:
            normalized = coerce_rrule(spec.rrule)
        except ValueError as error:
            raise InvalidRunError(str(error)) from error
        now = self.clock.now()
        try:
            timezone = ZoneInfo(spec.timezone)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise InvalidRunError(f'Invalid timezone: {spec.timezone!r}') from error
        start = spec.start or (timing[0] if timing is not None else now)
        if start.tzinfo is None:
            local = start.replace(tzinfo=timezone)
            if local.astimezone(UTC).astimezone(timezone).replace(tzinfo=None) != start:
                raise InvalidRunError(
                    f'Local time {start} does not exist in {spec.timezone}.',
                )
            start = local
        start = start.astimezone(UTC).replace(second=0, microsecond=0)
        if timing is not None:
            return spec.model_copy(
                update={'rrule': normalized, 'start': start},
            ), timing[1]
        if spec.start is not None:
            if start <= now:
                raise InvalidRunError(
                    'A one-time schedule must be in the future at minute precision.',
                )
            normalized = 'FREQ=DAILY;COUNT=1'
            due = start
        else:
            due = next_run(normalized, spec.timezone, now, dtstart=start)
        return spec.model_copy(update={'rrule': normalized, 'start': start}), due

    @override
    async def delete(self, scope: RunScope, id: UUID) -> None:
        async with self.database.transaction() as session:
            await ScheduleRepository(session, self.guid).delete(scope, id)

    @override
    async def resume(
        self,
        scope: RunScope,
        account: UUID | None,
        id: UUID | None = None,
    ) -> tuple[Schedule, ...]:
        now = self.clock.now()
        async with self.database.transaction() as session:
            rows = await ScheduleRepository(session, self.guid).paused(
                scope,
                account,
                id,
            )
            for record, _, _ in rows:
                resume_schedule(record, now)
            return tuple([to_schedule(*row) for row in rows])

    @override
    async def dispatch(self) -> None:
        now = self.clock.now()
        runners = list(self.config.section(RUNNERS).root)
        compactor = self.compaction()
        prepared = set[tuple[str, str, str, str]]()
        if compactor is not None:
            async with self.database.session() as session:
                targets = await ScheduleRepository(
                    session,
                    self.guid,
                ).compaction_targets(now, runners, self.grace)
            for channel, chat, agent, thread_key in targets:
                await compactor.prepare(channel, chat, agent, thread_key)
                prepared.add((channel, chat, agent, thread_key))
        async with self.database.transaction() as session:
            due = await ScheduleRepository(session, self.guid).due(now, runners)
            due = [
                (record, channel, chat)
                for record, channel, chat in due
                if record.executor is None
                or compactor is None
                or now - (record.next_run_at or now) > self.grace
                or (channel, chat, record.agent, schedule_thread(record.origin_scope))
                in prepared
            ]
            targets = {
                (record.chat_id, schedule_thread(record.origin_scope))
                for record, _, _ in due
                if record.executor is not None
                and now - (record.next_run_at or now) <= self.grace
            }
            if targets:
                await lock_chats(session, {chat_id for chat_id, _ in targets})
            for chat_id, thread_key in sorted(targets):
                await bind_conversation(
                    session,
                    self.guid,
                    chat_id,
                    now,
                    thread_key=thread_key,
                )
            runs = RunRepository(session, self.guid)
            background = BackgroundTurnRepository(session, self.guid)
            for record, channel, chat in due:
                due_at = record.next_run_at or now
                try:
                    following = next_occurrence(
                        record.rrule,
                        record.time_zone,
                        now,
                        dtstart=record.dtstart_at,
                    )
                except ValueError as error:
                    # NOTE: one stored rule that is now refused must not stop the others
                    following = None
                    if self.logger is not None:
                        self.logger.warning('Ending schedule %s: %s', record.id, error)
                if following is None:
                    record.next_run_at = None
                    record.status = 'completed'
                else:
                    record.next_run_at = following
                if now - due_at > self.grace:
                    if self.logger is not None:
                        self.logger.info(
                            'Skipping missed schedule %s (was due at %s)',
                            record.id,
                            due_at.isoformat(),
                        )
                    continue
                if record.executor is None and await background.under_way(record.id):
                    if self.logger is not None:
                        self.logger.info(
                            'Skipping schedule %s: its last turn is still under way',
                            record.id,
                        )
                    continue
                record.run_count += 1
                if record.max_runs is not None and record.run_count >= record.max_runs:
                    record.next_run_at = None
                    record.status = 'completed'
                origin = (
                    None
                    if record.origin_scope is None
                    else RunOrigin.model_validate(record.origin_scope, strict=False)
                )
                if origin is not None:
                    origin = origin.model_copy(
                        update={
                            'conversation_id': None,
                            'run_id': None,
                            'interaction_id': None,
                            'trigger_schedule_id': record.id,
                        },
                    )
                if record.executor is not None:
                    spec = RunSpec(
                        schedule_id=record.id,
                        kind=record.kind,
                        executors=(
                            record.executor
                            if record.model is None
                            else ExecutorSelection(
                                executor=record.executor,
                                model=record.model,
                            ),
                        ),
                        payload={'prompt': record.prompt},
                        timeout_s=record.timeout_s,
                        max_attempts=record.max_attempts,
                        origin=(channel, chat),
                        origin_scope=origin,
                        # NOTE: a check of a task tells the person itself when it matters
                        notify='finish' if record.task_id is None else 'failure',
                        session_mode='isolated',
                        idempotency_key=f'schedule:{record.id}:{due_at.isoformat()}',
                    )
                    await runs.create(
                        spec,
                        f'agent:{record.agent}',
                        now + timedelta(days=1),
                        now,
                    )
                else:
                    await background.queue(
                        record,
                        origin
                        or RunOrigin(
                            agent=record.agent,
                            actor='schedule',
                            channel=channel,
                            chat=chat,
                            trigger_schedule_id=record.id,
                        ),
                        due_at,
                        now,
                    )
