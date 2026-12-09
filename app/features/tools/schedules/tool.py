from typing import Annotated, Literal, override
from uuid import UUID

from pydantic import BaseModel, Field

from app.contracts.jobs import Executor, JobOrigin
from app.core.exceptions import AppError
from app.core.recurrence import resolve_rrule
from app.features.agents.contracts import ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.jobs.contracts import ScheduleServiceContract
from app.features.jobs.entities import JobScope, ScheduleSpec
from app.features.tools.config import ToolConfig
from app.features.tools.exceptions import ToolError


class SchedulesToolConfig(ToolConfig):
    kind: Annotated[Literal['schedules'], Field()]
    # NOTE: empty allows native agent turn schedules without any runner executor
    executors: Annotated[tuple[Executor, ...], Field()] = ()
    timeout_s: Annotated[int, Field(ge=1, le=86400)] = 1800
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 2


class ScheduleParams(ToolParams):
    action: Literal['create', 'list', 'update', 'delete']
    id: Annotated[UUID | None, Field(description='Required for update or delete.')] = (
        None
    )
    rrule: Annotated[
        str | None,
        Field(
            description=(
                'RFC 5545 RRULE without DTSTART, e.g. '
                'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO;BYHOUR=9;BYMINUTE=0.'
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
            description='Job kind for runner schedules; defaults to "turn" for native schedules.',
        ),
    ] = None
    prompt: str | None = None
    executor: Annotated[
        str | None,
        Field(
            description='Runner executor name, or omit to run as a native agent turn.',
        ),
    ] = None


class SchedulesTool(TypedTool[ScheduleParams]):
    name = 'schedules'
    params = ScheduleParams
    description = (
        'Manage recurring schedules in this conversation. Create and update take '
        'rrule (or a five-field cron shorthand converted to rrule), timezone and prompt. '
        'Omit executor to schedule a native agent turn, '
        'or pass an allowed executor and kind to schedule a runner job. '
        'Finished runs report back here.'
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
        self.origin = JobOrigin(
            agent=turn.agent,
            actor=turn.actor,
            channel=turn.channel,
            chat=turn.chat,
            account=turn.account,
            handle=turn.handle,
            memory_scope=turn.memory_scope,
        )
        self.scope = JobScope(
            creator=f'agent:{turn.agent}',
            channel=turn.channel,
            chat=turn.chat,
            executors=frozenset(config.executors),
        )
        if config.executors:
            self.description += f' Allowed executors: {", ".join(config.executors)}.'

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
                return f'{params.action} needs rrule (or cron), timezone and prompt.'
            resolved = resolve_rrule(rrule=params.rrule, cron=params.cron)
            executor = params.executor or None
            kind = params.kind or ('prompt' if executor is not None else 'turn')
            schedule = await self.service.save(
                self.scope,
                ScheduleSpec(
                    rrule=resolved,
                    timezone=params.timezone,
                    kind=kind,
                    prompt=params.prompt,
                    executor=executor,
                    origin_scope=self.origin,
                    timeout_s=self.config.timeout_s,
                    max_attempts=self.config.max_attempts,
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
