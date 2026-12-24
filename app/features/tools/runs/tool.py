import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Annotated, Literal, override
from uuid import UUID

from pydantic import BaseModel, Field

from app.contracts.runs import ExecutorTarget, RunFrame, RunOrigin
from app.core.exceptions import AppError
from app.core.executors import executor_selection
from app.features.agents.contracts import ToolParams, TypedTool
from app.features.agents.entities import TurnScope
from app.features.runs.contracts import RunServiceContract
from app.features.runs.entities import (
    TURN,
    Run,
    RunDetail,
    RunNotify,
    RunScope,
    RunSpec,
    check_kind,
)
from app.features.runs.exceptions import InvalidRunError
from app.features.tools.exceptions import ToolError
from lib.guid import parse_guid

from .config import RunsToolConfig

_EVENT_CHARS = 300


class RunsParams(ToolParams):
    action: Annotated[
        Literal['create', 'list', 'get', 'cancel', 'steer'],
        Field(
            description=(
                'create: queue a run. list: runs from this conversation.'
                ' get: one run with its attempts and output. cancel: stop a run.'
                ' steer: give a running run a new instruction.'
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
        ExecutorTarget | None,
        Field(
            description='For create: executor name or {executor, model}; default the first configured',
        ),
    ] = None
    not_before: Annotated[
        datetime | None,
        Field(description='For create: do not start before this time (ISO 8601)'),
    ] = None
    task: Annotated[
        UUID | None,
        Field(
            description=(
                'For create: id of the active task this run works on. The run continues'
                ' in the files and session of the last one, once that has ended'
            ),
        ),
    ] = None
    fresh: Annotated[
        bool,
        Field(
            description=(
                'For create with a task: true starts in an empty workspace with no'
                ' session, so the run can work beside the other runs of the task'
            ),
        ),
    ] = False
    notify: Annotated[
        RunNotify | None,
        Field(
            description='For create: tell this chat on finish, failure only, or none',
        ),
    ] = None
    id: Annotated[
        str | None,
        Field(description='For get, cancel and steer: the run id'),
    ] = None


def _line(run: Run) -> str:
    when = run.finished_at or run.created_at
    return (
        f'{run.id} {run.kind} {run.status} attempt {run.attempt}/{run.max_attempts}'
        f' ({when:%Y-%m-%d %H:%M} UTC)' + (f' error: {run.error}' if run.error else '')
    )


class RunsTool(TypedTool[RunsParams]):
    name = 'runs'
    description = (
        'Queue long work for an agent on another machine, then check on it or cancel'
        ' it. Use it for slow research, writing or chores that should not hold up'
        ' this chat. The remote agent can message this chat while it works.'
    )
    params = RunsParams

    service: RunServiceContract
    scope: RunScope
    config: RunsToolConfig
    origin: RunOrigin | None

    def __init__(
        self,
        service: RunServiceContract,
        scope: RunScope,
        config: RunsToolConfig,
        origin: RunOrigin | None = None,
    ) -> None:
        self.service = service
        self.scope = scope
        self.config = config
        self.origin = origin
        if config.executors:
            self.description = f'{RunsTool.description} Executors: {", ".join(executor_selection(value).executor for value in config.executors)}.'

    @override
    async def run(self, params: RunsParams) -> str:
        try:
            match params.action:
                case 'create':
                    return await self._create(params)
                case 'list':
                    # NOTE: every chat turn is a run too; this tool is for the work beside them
                    page = await self.service.list(
                        self.scope,
                        limit=20,
                        skip_kinds=(TURN,),
                    )
                    if not page.runs:
                        return 'No runs from this conversation.'
                    return '\n'.join(_line(run) for run in page.runs)
                case 'get':
                    id = await self._background(params)
                    return self._detail(
                        await self.service.get(self.scope, id),
                        await self.service.recent(self.scope, id),
                    )
                case 'cancel':
                    run = await self.service.cancel(
                        self.scope,
                        await self._background(params),
                    )
                    if run.finished_at is None:
                        return f'Cancelled {run.id}; its remote agent is being stopped.'
                    return f'Cancelled {run.id}.'
                case 'steer':
                    if not params.prompt:
                        return 'steer needs the new instruction as prompt.'
                    await self.service.steer(
                        self.scope,
                        await self._background(params),
                        params.prompt,
                        None
                        if self.origin is None
                        else parse_guid(self.origin.account),
                    )
                    return 'The remote agent gets that before its next step.'
        except AppError as error:
            return f'The runs tool could not do that: {error.message}'

    async def _create(self, params: RunsParams) -> str:
        if self.config.executors == ():
            return 'This agent may not queue runs, only list, read and cancel them.'
        if not params.kind or not params.prompt:
            return 'create needs a kind and a prompt.'
        check_kind(params.kind)
        executor = params.executor or (
            self.config.executors[0] if self.config.executors else None
        )
        if executor is None:
            return 'create needs an executor when no default is configured.'
        executor = self.scope.select(executor)
        run, _ = await self.service.create(
            self.scope,
            RunSpec(
                kind=params.kind,
                executors=(executor,),
                payload={'prompt': params.prompt},
                timeout_s=self.config.timeout_s,
                max_attempts=self.config.max_attempts,
                not_before=params.not_before,
                expires_after=timedelta(days=1),
                origin=(self.scope.channel or '', self.scope.chat),
                origin_scope=self.origin,
                task_id=params.task,
                notify=params.notify or self.config.notify,
                # NOTE: work beside the chat gets its own workspace, so the chat's turns go on
                session_mode='isolated',
                continues=not params.fresh,
            ),
        )
        queued = f'Queued run {run.id} ({run.kind}) for {executor_selection(executor).executor}.'
        if run.session_mode == 'shared':
            queued += ' It continues the earlier work on its task, one run at a time.'
        return queued

    def _detail(self, detail: RunDetail, recent: Sequence[RunFrame]) -> str:
        lines = [_line(detail.run)]
        lines.extend(
            f'  attempt {attempt.number} on {attempt.executor}: {attempt.status}'
            + (f' ({attempt.error})' if attempt.error else '')
            for attempt in detail.attempts
        )
        if detail.unapplied:
            lines.append('steers it ended before taking:')
            lines.extend(f'  {steer.text}' for steer in detail.unapplied)
        if recent:
            lines.append('latest events:')
            lines.extend(f'  {_event(frame)}' for frame in recent)
        if detail.run.output is not None:
            output = json.dumps(detail.run.output, ensure_ascii=False, indent=2)
            if len(output) > self.config.max_chars:
                output = f'{output[: self.config.max_chars]}\n[truncated]'
            lines.extend(['output:', output])
        return '\n'.join(lines)

    async def _background(self, params: RunsParams) -> UUID:
        """The id of a run beside the chat; a chat turn, even this one, is not the tool's."""
        id = self._id(params)
        if (await self.service.get(self.scope, id)).run.kind == TURN:
            raise InvalidRunError(f'{id} is a chat turn, not a run this tool manages')
        return id

    @staticmethod
    def _id(params: RunsParams) -> UUID:
        try:
            return UUID(params.id or '')
        except ValueError as error:
            raise InvalidRunError(f'{params.id!r} is not a run id') from error


def _event(frame: RunFrame) -> str:
    # NOTE: the attempt lines above already say where each event ran
    data = {
        key: value
        for key, value in frame.data.items()
        if key not in {'executor', 'attempt'}
    }
    text = json.dumps(data, ensure_ascii=False) if data else ''
    return f'{frame.event} {text}'.rstrip()[:_EVENT_CHARS]


def build_runs(
    service: RunServiceContract,
    config: BaseModel,
    scope: TurnScope,
) -> RunsTool:
    if not isinstance(config, RunsToolConfig):
        raise ToolError(f'runs requires RunsToolConfig, got {type(config).__name__}')
    return RunsTool(
        service,
        RunScope(
            creator=f'agent:{scope.agent}',
            executors=None
            if config.executors is None
            else frozenset(
                executor_selection(value).executor for value in config.executors
            ),
            executor_models={
                executor_selection(value).executor: executor_selection(value).model
                for value in reversed(config.executors or ())
            },
            channel=scope.channel,
            chat=scope.chat,
        ),
        config,
        scope.run_origin(),
    )
