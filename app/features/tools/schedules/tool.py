from datetime import datetime
from typing import Annotated, Literal, override
from uuid import UUID

from pydantic import BaseModel, Field

from app.contracts.runs import ExecutorTarget
from app.core.exceptions import AppError
from app.core.executors import ExecutorChoices, executor_selection
from app.core.recurrence import resolve_rrule
from app.features.agents.contracts import ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.runs.contracts import ScheduleServiceContract
from app.features.runs.entities import RunScope, ScheduleSpec
from app.features.tools.config import ToolConfig
from app.features.tools.exceptions import ToolError


class SchedulesToolConfig(ToolConfig):
    kind: Annotated[Literal['schedules'], Field()]
    # None permits all configured runners; an empty list permits native schedules only.
    executors: Annotated[ExecutorChoices | None, Field()] = None
    timeout_s: Annotated[int, Field(ge=1, le=86400)] = 1800
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 2


class ScheduleParams(ToolParams):
    action: Literal['create', 'list', 'update', 'delete']
    id: Annotated[
        UUID | None,
        Field(description='Required when updating or deleting a schedule.'),
    ] = None
    rrule: Annotated[
        str | None,
        Field(
            description=(
                'RFC 5545 RRULE without DTSTART, e.g. '
                'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO;BYHOUR=9;BYMINUTE=0.'
            ),
        ),
    ] = None
    at: Annotated[
        datetime | None,
        Field(
            description=(
                'One-time reminder in ISO 8601; naive means local time in timezone. '
                'Seconds are rounded down to minute precision.'
            ),
        ),
    ] = None
    cron: Annotated[
        str | None,
        Field(
            description=(
                'Five-field cron shorthand (minute hour day-of-month month weekday), '
                'converted into an RRULE.'
            ),
        ),
    ] = None
    timezone: Annotated[
        str | None,
        Field(description='IANA timezone, for example Asia/Taipei.'),
    ] = None
    kind: Annotated[
        str | None,
        Field(
            description='Run kind for runner schedules; defaults to "turn" for native schedules.',
        ),
    ] = None
    prompt: str | None = None
    executor: Annotated[
        ExecutorTarget | None,
        Field(
            description='Runner executor name or {executor, model}; omit for a native agent turn.',
        ),
    ] = None
    task: Annotated[
        UUID | None,
        Field(
            description=(
                'For create and update: id of the active task this schedule checks on. '
                'It stops when the task closes, and its runs stay quiet unless they fail '
                'or message the person themselves.'
            ),
        ),
    ] = None


class SchedulesTool(TypedTool[ScheduleParams]):
    name = 'schedules'
    params = ScheduleParams
    description = (
        'Manage schedules in this conversation. Prefer at (ISO 8601 datetime) for one-time reminders. '
        'Create and update take exactly one of at, '
        'rrule (or a five-field cron shorthand converted to rrule), timezone and prompt. '
        'Omit executor to schedule a native agent turn, '
        'or pass an allowed executor and kind to schedule a runner run. '
        'Finished runs report back here. '
        'A schedule with status "paused" was stopped by the person. Updating keeps it paused; '
        'tell them that sending /resume makes it run again.'
    )
    inherits_to_child = False

    def __init__(
        self,
        service: ScheduleServiceContract,
        config: SchedulesToolConfig,
        turn: TurnScope,
    ) -> None:
        self.service = service
        self.config = config
        self.origin = turn.run_origin()
        self.scope = RunScope(
            creator=f'agent:{turn.agent}',
            channel=turn.channel,
            chat=turn.chat,
            executors=None
            if config.executors is None
            else frozenset(
                executor_selection(value).executor for value in config.executors
            ),
            executor_models={
                executor_selection(value).executor: executor_selection(value).model
                for value in reversed(config.executors or ())
            },
        )
        if config.executors:
            self.description += f' Allowed executors: {", ".join(executor_selection(value).executor for value in config.executors)}.'

    @override
    async def run(self, params: ScheduleParams) -> str:
        try:
            if params.action == 'list':
                rows = await self.service.for_conversation(self.scope)
                return (
                    '\n'.join(row.model_dump_json() for row in rows)
                    or 'No schedules in this conversation.'
                )
            if params.action == 'update' and params.id is None:
                return f'{params.action} needs a schedule id.'
            if params.action == 'delete':
                if params.id is None:
                    return 'delete needs a schedule id.'
                await self.service.delete(self.scope, params.id)
                return f'Deleted schedule {params.id}.'
            if params.action == 'create' and params.id is not None:
                return 'Omit the schedule id when creating a schedule.'
            if not (params.timezone and params.prompt):
                return f'{params.action} needs at, rrule or cron, plus timezone and prompt.'
            if (
                sum(
                    value is not None
                    for value in (params.at, params.rrule, params.cron)
                )
                != 1
            ):
                return 'Specify exactly one of at, rrule or cron.'
            resolved = (
                'FREQ=DAILY;COUNT=1'
                if params.at is not None
                else resolve_rrule(rrule=params.rrule, cron=params.cron)
            )
            executor = self.scope.select(params.executor) if params.executor else None
            kind = params.kind or ('prompt' if executor is not None else 'turn')
            schedule = await self.service.save(
                self.scope,
                ScheduleSpec(
                    start=params.at,
                    rrule=resolved,
                    timezone=params.timezone,
                    kind=kind,
                    prompt=params.prompt,
                    executor=executor,
                    origin_scope=self.origin,
                    timeout_s=self.config.timeout_s,
                    max_attempts=self.config.max_attempts,
                    task_id=params.task,
                ),
                id=params.id,
            )
            return schedule.model_dump_json()
        except AppError as error:
            return f'The schedules tool could not do that: {error.message}'
        except ValueError as error:
            return f'The schedules tool could not do that: {error}'


def build_schedules(
    service: ScheduleServiceContract,
    config: BaseModel,
    scope: TurnScope,
) -> SchedulesTool:
    if not isinstance(config, SchedulesToolConfig):
        raise ToolError(
            f'schedules requires SchedulesToolConfig, got {type(config).__name__}',
        )
    return SchedulesTool(service, config, scope)
