from typing import Annotated, Literal
from uuid import UUID

from pydantic import JsonValue

from app.contracts.auth import ApiClient
from app.core.config.registry import HuginnConfig
from app.core.cursors import Cursor
from app.core.dependencies import Authenticated, Provide
from app.core.exceptions import ForbiddenAgentError, InvalidRequestError
from app.core.schema import Collection
from app.core.targets import Target, TargetRequest, TargetScope
from app.features.channels.config import CHANNELS
from app.features.runs.exceptions import ForbiddenRunsError
from lib.router import Depends, Query, Response, Router

from .contracts import TaskServiceContract
from .entities import Task, TaskStatus
from .exceptions import TaskNotFoundError
from .schemas import TaskView, WaitingView

router = Router()


def _scope(client: ApiClient, config: HuginnConfig) -> TargetScope:
    # NOTE: the same key may read tasks as may read the schedules and runs behind them
    if client.run_executors is None:
        raise ForbiddenRunsError('API key has no access to tasks')
    channels = config.section(CHANNELS).root if CHANNELS.key in config.sections else {}
    return TargetScope(client, frozenset(channels))


def _target(
    client: ApiClient,
    config: HuginnConfig,
    channel: str | None,
    chat: str | None,
) -> Target:
    target = _scope(client, config).target(channel, chat)
    if target.public_channel != 'http' and target.chat is None:
        raise InvalidRequestError('External target requires chat')
    return target


def _view(task: Task, target: Target) -> TaskView:
    return TaskView(
        target=TargetRequest(channel=target.public_channel, chat=task.chat),
        **{
            name: getattr(task, name)
            for name in TaskView.model_fields
            if name != 'target'
        },
    )


@router.get('/v1/tasks')
async def listing(
    client: Annotated[ApiClient, Depends(Authenticated())],
    tasks: Annotated[TaskServiceContract, Depends(Provide(TaskServiceContract))],
    config: Annotated[HuginnConfig, Depends(Provide(HuginnConfig))],
    response: Response,
    channel: str | None = None,
    chat: str | None = None,
    agent: str | None = None,
    status: Annotated[list[TaskStatus] | None, Query()] = None,
    view: Literal['tasks', 'waiting'] = 'tasks',
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Collection[TaskView] | Collection[WaitingView]:
    response.headers['Cache-Control'] = 'no-store'
    target = _target(client, config, channel, chat)
    if agent is not None and agent not in client.agents:
        raise ForbiddenAgentError('API key may not target this agent')
    agents = {agent} if agent is not None else client.agents
    if view == 'waiting':
        if target.chat is None:
            raise InvalidRequestError('view=waiting requires chat')
        if status is not None or cursor is not None:
            raise InvalidRequestError('view=waiting takes no status or cursor')
        return Collection[WaitingView](
            data=[
                WaitingView(
                    reason=item.reason,
                    text=item.text,
                    agent=item.agent,
                    expires_at=item.expires_at,
                    task_id=item.task.id if item.task is not None else None,
                    interaction_id=item.interaction_id,
                )
                for item in await tasks.waiting(target.channel, target.chat)
                if item.agent in agents or (item.agent is None and agent is None)
            ],
        )
    codec = Cursor(
        'tasks',
        dict[str, JsonValue](
            {
                'key': client.key,
                'user': client.asserted_user,
                'channel': target.channel,
                'chat': target.chat,
                'agents': list[JsonValue](sorted(agents)),
                'status': list[JsonValue](sorted(status or ())),
            },
        ),
    )
    found = await tasks.page(
        target.channel,
        target.chat,
        agents=agents,
        statuses=status or (),
        before=None if cursor is None else codec.decode_time_uuid(cursor),
        limit=limit + 1,
    )
    last = found[limit - 1] if len(found) > limit else None
    return Collection[TaskView](
        data=[_view(task, target) for task in found[:limit]],
        next_cursor=None
        if last is None
        else codec.encode([last.created_at.isoformat(), str(last.id)]),
    )


@router.put('/v1/tasks/{task}/cancellation')
async def cancel(
    task: UUID,
    client: Annotated[ApiClient, Depends(Authenticated())],
    tasks: Annotated[TaskServiceContract, Depends(Provide(TaskServiceContract))],
    config: Annotated[HuginnConfig, Depends(Provide(HuginnConfig))],
) -> TaskView:
    scope = _scope(client, config)
    found = await tasks.get(task)
    target = scope.resource(
        found.channel,
        found.chat,
        found.agent,
        not_found=TaskNotFoundError,
    )
    return _view(await tasks.close(task), target)
