import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Annotated, Literal, override
from uuid import UUID

from pydantic import BaseModel, Field

from app.contracts.jobs import JobOrigin, RunFrame
from app.core.exceptions import AppError
from app.features.agents.contracts import ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.jobs.contracts import JobServiceContract
from app.features.jobs.entities import Job, JobDetail, JobNotify, JobScope, JobSpec
from app.features.jobs.exceptions import InvalidJobError
from app.features.tools.exceptions import ToolError

from .config import JobsToolConfig

_EVENT_CHARS = 300


class JobsParams(ToolParams):
    action: Annotated[
        Literal['create', 'list', 'get', 'cancel', 'steer'],
        Field(
            description=(
                'create: queue a job. list: jobs from this conversation.'
                ' get: one job with its attempts and output. cancel: stop a job.'
                ' steer: give a running job a new instruction.'
            ),
        ),
    ]
    kind: Annotated[
        str | None,
        Field(description='For create: a short name such as research or dream'),
    ] = None
    prompt: Annotated[
        str | None,
        Field(
            description=(
                'For create: the full instructions the remote agent follows.'
                ' For steer: the new instruction'
            ),
        ),
    ] = None
    executor: Annotated[
        str | None,
        Field(
            description='For create: one of the allowed executors; default the first',
        ),
    ] = None
    not_before: Annotated[
        datetime | None,
        Field(description='For create: do not start before this time (ISO 8601)'),
    ] = None
    notify: Annotated[
        JobNotify | None,
        Field(
            description='For create: tell this chat on finish, failure only, or none',
        ),
    ] = None
    id: Annotated[
        str | None,
        Field(description='For get, cancel and steer: the job id'),
    ] = None


def _line(job: Job) -> str:
    when = job.finished_at or job.created_at
    return (
        f'{job.id} {job.kind} {job.status} attempt {job.attempt}/{job.max_attempts}'
        f' ({when:%Y-%m-%d %H:%M} UTC)' + (f' error: {job.error}' if job.error else '')
    )


class JobsTool(TypedTool[JobsParams]):
    name = 'runs'
    description = (
        'Queue long work for an agent on another machine, then check on it or cancel'
        ' it. Use it for slow research, writing or chores that should not hold up'
        ' this chat. The remote agent can message this chat while it works.'
    )
    params = JobsParams

    service: JobServiceContract
    scope: JobScope
    config: JobsToolConfig
    origin: JobOrigin | None

    def __init__(
        self,
        service: JobServiceContract,
        scope: JobScope,
        config: JobsToolConfig,
        origin: JobOrigin | None = None,
    ) -> None:
        self.service = service
        self.scope = scope
        self.config = config
        self.origin = origin
        if config.executors:
            self.description = (
                f'{JobsTool.description} Executors: {", ".join(config.executors)}.'
            )

    @override
    async def run(self, params: JobsParams) -> str:
        try:
            match params.action:
                case 'create':
                    return await self._create(params)
                case 'list':
                    page = await self.service.list(self.scope, limit=20)
                    if not page.runs:
                        return 'No jobs from this conversation.'
                    return '\n'.join(_line(job) for job in page.runs)
                case 'get':
                    id = self._id(params)
                    return self._detail(
                        await self.service.get(self.scope, id),
                        await self.service.recent(self.scope, id),
                    )
                case 'cancel':
                    job = await self.service.cancel(self.scope, self._id(params))
                    if job.finished_at is None:
                        return f'Cancelled {job.id}; its remote agent is being stopped.'
                    return f'Cancelled {job.id}.'
                case 'steer':
                    if not params.prompt:
                        return 'steer needs the new instruction as prompt.'
                    await self.service.steer(
                        self.scope,
                        self._id(params),
                        params.prompt,
                        None if self.origin is None else _account(self.origin),
                    )
                    return 'The remote agent gets that before its next step.'
        except AppError as error:
            return f'The runs tool could not do that: {error.message}'

    async def _create(self, params: JobsParams) -> str:
        if not self.config.executors:
            return 'This agent may not queue jobs, only list, read and cancel them.'
        if not params.kind or not params.prompt:
            return 'create needs a kind and a prompt.'
        executor = params.executor or self.config.executors[0]
        job, _ = await self.service.create(
            self.scope,
            JobSpec(
                kind=params.kind,
                executors=(executor,),
                payload={'prompt': params.prompt},
                timeout_s=self.config.timeout_s,
                max_attempts=self.config.max_attempts,
                not_before=params.not_before,
                expires_after=timedelta(days=1),
                origin=(self.scope.channel or '', self.scope.chat),
                origin_scope=self.origin,
                notify=params.notify or self.config.notify,
            ),
        )
        return f'Queued job {job.id} ({job.kind}) for {executor}.'

    def _detail(self, detail: JobDetail, recent: Sequence[RunFrame]) -> str:
        lines = [_line(detail.run)]
        lines.extend(
            f'  attempt {attempt.number} on {attempt.executor}: {attempt.status}'
            + (f' ({attempt.error})' if attempt.error else '')
            for attempt in detail.attempts
        )
        if recent:
            lines.append('latest events:')
            lines.extend(f'  {_event(frame)}' for frame in recent)
        if detail.run.output is not None:
            output = json.dumps(detail.run.output, ensure_ascii=False, indent=2)
            if len(output) > self.config.max_chars:
                output = f'{output[: self.config.max_chars]}\n[truncated]'
            lines.extend(['output:', output])
        return '\n'.join(lines)

    @staticmethod
    def _id(params: JobsParams) -> UUID:
        try:
            return UUID(params.id or '')
        except ValueError as error:
            raise InvalidJobError(f'{params.id!r} is not a job id') from error


def _event(frame: RunFrame) -> str:
    # NOTE: the attempt lines above already say where each event ran
    data = {
        key: value
        for key, value in frame.data.items()
        if key not in {'executor', 'attempt'}
    }
    text = json.dumps(data, ensure_ascii=False) if data else ''
    return f'{frame.event} {text}'.rstrip()[:_EVENT_CHARS]


def _account(origin: JobOrigin) -> UUID | None:
    try:
        return None if origin.account is None else UUID(origin.account)
    except ValueError:
        return None


def build_jobs(
    service: JobServiceContract,
    config: BaseModel,
    scope: TurnScope,
) -> JobsTool:
    if not isinstance(config, JobsToolConfig):
        raise ToolError(f'runs requires JobsToolConfig, got {type(config).__name__}')
    return JobsTool(
        service,
        JobScope(
            creator=f'agent:{scope.agent}',
            executors=frozenset(config.executors),
            channel=scope.channel,
            chat=scope.chat,
        ),
        config,
        JobOrigin(
            agent=scope.agent,
            actor=scope.actor,
            channel=scope.channel,
            chat=scope.chat,
            account=scope.account,
            handle=scope.handle,
            memory_scope=scope.memory_scope,
        ),
    )
