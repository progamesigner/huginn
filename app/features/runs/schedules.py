import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import override
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.contracts.runs import RunOrigin, ScheduledTurnContract
from app.core.config.registry import HuginnConfig
from app.core.recurrence import coerce_rrule, next_occurrence
from lib.database import DatabaseContract
from lib.guid import GUIDContract
from lib.observability import Logger
from lib.temporal import ClockContract

from .config import RUNNERS
from .contracts import ScheduleServiceContract
from .entities import RunScope, RunSpec, Schedule, ScheduleSpec, check_kind
from .exceptions import InvalidRunError
from .repositories import RunRepository
from .repositories.schedules import ScheduleRepository
from .services import check_run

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


def _agent_name(creator: str, origin: RunOrigin | None) -> str | None:
    if origin is not None:
        return origin.agent
    if creator.startswith('agent:'):
        return creator.removeprefix('agent:') or None
    return None


@dataclass(frozen=True)
class _PendingTurn:
    schedule_id: UUID
    agent: str
    channel: str
    chat: str
    prompt: str
    origin: RunOrigin | None


class ScheduleService(ScheduleServiceContract):
    def __init__(
        self,
        database: DatabaseContract,
        guid: GUIDContract,
        clock: ClockContract,
        config: HuginnConfig,
        *,
        turns: Callable[[], ScheduledTurnContract | None] = lambda: None,
        logger: Logger | None = None,
        grace: timedelta = MISSED_GRACE,
    ) -> None:
        self.database = database
        self.guid = guid
        self.clock = clock
        self.config = config
        self.turns = turns
        self.logger = logger
        self.grace = grace
        self._tasks = set[asyncio.Task[None]]()

    async def dispose(self) -> None:
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _run_native_turn(
        self,
        runner: ScheduledTurnContract,
        item: _PendingTurn,
    ) -> None:
        try:
            await runner.run(
                item.agent,
                item.channel,
                item.chat,
                item.prompt,
                item.origin,
            )
        except Exception:
            if self.logger is not None:
                self.logger.exception(
                    'Scheduled native turn %s failed',
                    item.schedule_id,
                )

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
        if not scope.channel or not scope.chat or not spec.prompt.strip():
            raise InvalidRunError('A schedule needs a conversation and a prompt.')
        if spec.executor is not None:
            check_kind(spec.kind)
            check_run(self.config, scope, spec.kind, (spec.executor,))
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
        start = spec.start or now
        if start.tzinfo is None:
            local = start.replace(tzinfo=timezone)
            if local.astimezone(UTC).astimezone(timezone).replace(tzinfo=None) != start:
                raise InvalidRunError(
                    f'Local time {start} does not exist in {spec.timezone}.',
                )
            start = local
        start = start.astimezone(UTC).replace(second=0, microsecond=0)
        if spec.start is not None:
            if start <= now:
                raise InvalidRunError(
                    'A one-time schedule must be in the future at minute precision.',
                )
            normalized = 'FREQ=DAILY;COUNT=1'
            due = start
        else:
            due = next_run(normalized, spec.timezone, now, dtstart=start)
        canonical = spec.model_copy(update={'rrule': normalized, 'start': start})
        async with self.database.transaction() as session:
            return await ScheduleRepository(session, self.guid).save(
                scope,
                canonical,
                due,
                id,
                now,
            )

    @override
    async def delete(self, scope: RunScope, id: UUID) -> None:
        async with self.database.transaction() as session:
            await ScheduleRepository(session, self.guid).delete(scope, id)

    @override
    async def dispatch(self) -> None:
        now = self.clock.now()
        executors = [
            executor
            for runner in self.config.section(RUNNERS).root.values()
            for executor in runner.executors
        ]
        pending_turns = list[_PendingTurn]()
        async with self.database.transaction() as session:
            due = await ScheduleRepository(session, self.guid).due(now, executors)
            runs = RunRepository(session, self.guid)
            for record, channel, chat in due:
                due_at = record.next_run_at or now
                following = next_occurrence(
                    record.rrule,
                    record.time_zone,
                    now,
                    dtstart=record.dtstart_at,
                )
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
                record.run_count += 1
                if record.max_runs is not None and record.run_count >= record.max_runs:
                    record.next_run_at = None
                    record.status = 'completed'
                origin = (
                    None
                    if record.origin_scope is None
                    else RunOrigin.model_validate(record.origin_scope, strict=False)
                )
                if record.executor is not None:
                    spec = RunSpec(
                        kind=record.kind,
                        executors=(record.executor,),
                        payload={'prompt': record.prompt},
                        timeout_s=record.timeout_s,
                        max_attempts=record.max_attempts,
                        origin=(channel, chat),
                        origin_scope=origin,
                        notify='finish',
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
                    agent = _agent_name(f'agent:{record.agent}', origin)
                    if agent is None:
                        continue
                    pending_turns.append(
                        _PendingTurn(
                            schedule_id=record.id,
                            agent=agent,
                            channel=channel,
                            chat=chat,
                            prompt=record.prompt,
                            origin=origin,
                        ),
                    )
        # NOTE: native turns run detached after commit so dispatch releases its global lock
        runner = self.turns()
        for item in pending_turns:
            if runner is None:
                if self.logger is not None:
                    self.logger.warning(
                        'Skipping native schedule %s: turn runner is unavailable',
                        item.schedule_id,
                    )
                continue
            task = asyncio.create_task(self._run_native_turn(runner, item))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
