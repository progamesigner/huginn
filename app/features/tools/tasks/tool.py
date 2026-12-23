import json
from typing import Annotated, Literal, override
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field

from app.core.exceptions import AppError
from app.features.agents.contracts import ToolParams
from app.features.agents.entities import TurnScope
from app.features.tasks.contracts import TaskServiceContract
from app.features.tasks.entities import (
    DoneWhen,
    Goal,
    Summary,
    Task,
    TaskChanges,
    TaskCompletion,
    TaskDraft,
    Title,
)
from app.features.tools.config import ToolConfig
from app.features.tools.exceptions import ToolError
from app.features.tools.interactions.tool import ModelAuthoredTool

_NEXT = {
    'suggested': (
        'The person now has a card to accept or reject this. Do no work for it and do not'
        ' schedule anything until they accept; their answer starts a new turn. If they'
        ' agree in words instead, call accept.'
    ),
    'review': (
        'The person now has a card to confirm that this is done. Do not repeat the summary'
        ' in your reply. Their answer starts a new turn; if they answer in words instead,'
        ' call accept or reject.'
    ),
    'waiting': (
        'The task is active. If something has to be checked again later, give it a schedule'
        ' (schedules tool, task set to this id). Without one, nothing wakes you for it.'
    ),
}


class TasksToolConfig(ToolConfig):
    kind: Annotated[Literal['tasks'], Field()]


class TasksParams(ToolParams):
    action: Annotated[
        Literal[
            'create',
            'list',
            'get',
            'update',
            'complete',
            'accept',
            'reject',
            'cancel',
        ],
        Field(
            description=(
                'create: keep a goal that outlasts this turn. list: the open tasks of this'
                ' chat. get: one task and what happened to it. update: change it, or note'
                ' progress in summary. complete: done_when holds; give the result as'
                ' summary. accept, reject: the person answered in words what a card asks'
                ' about the task. cancel: stop it, with its schedules and running work.'
            ),
        ),
    ]
    id: Annotated[
        UUID | None,
        Field(description='The task id; every action but create and list needs it.'),
    ] = None
    title: Annotated[
        Title | None,
        Field(description='For create and update: a short name the person recognizes.'),
    ] = None
    goal: Annotated[
        Goal | None,
        Field(description='For create and update: what the person wants to achieve.'),
    ] = None
    done_when: Annotated[
        DoneWhen | None,
        Field(
            description=(
                'For create and update: a condition a later run can check without asking,'
                ' such as "the parcel is marked delivered".'
            ),
        ),
    ] = None
    until_at: Annotated[
        AwareDatetime | None,
        Field(
            description=(
                'For create and update: when to stop even if it is not done, in ISO 8601'
                ' with an offset. Default 30 days, at most 180 days after creation.'
            ),
        ),
    ] = None
    completion: Annotated[
        TaskCompletion | None,
        Field(
            description=(
                'For create and update: auto closes the task when you complete it (the'
                ' default); review asks the person to confirm first. Choose review when'
                ' only they can judge the result.'
            ),
        ),
    ] = None
    suggested: Annotated[
        bool,
        Field(
            description=(
                'For create: true when the task is your own idea and the person did not'
                ' ask for it. They have to accept it before any work starts.'
            ),
        ),
    ] = False
    summary: Annotated[
        Summary | None,
        Field(
            description=(
                'For complete and update: what is known so far. It replaces the old'
                ' summary, and the next run reads it.'
            ),
        ),
    ] = None
    reason: Annotated[
        str,
        Field(max_length=500, description='For cancel: why the task stops.'),
    ] = ''


class TasksTool(ModelAuthoredTool[TasksParams]):
    name = 'tasks'
    params = TasksParams
    description = (
        'Keep track of goals that outlast this turn, such as watching for a change or'
        ' following up until something is settled. A task ends when it is done, cancelled'
        ' or out of time, and stops its schedules then. Do not create one for work you'
        ' can finish now or for a plain reminder. Before you set up a regular check that'
        ' the person did not ask for in their own words, get their consent with'
        ' present_options.'
    )
    inherits_to_child = False

    def __init__(self, service: TaskServiceContract, turn: TurnScope) -> None:
        self.service = service
        self.turn = turn
        self.origin = turn.run_origin()

    @override
    async def run(self, params: TasksParams) -> str:
        try:
            if params.action == 'list':
                return await self._list()
            if params.action == 'create':
                return await self._create(params)
            if params.id is None:
                return f'{params.action} needs the id of the task.'
            match params.action:
                case 'get':
                    detail = await self.service.detail(
                        self.turn.channel,
                        self.turn.chat,
                        params.id,
                    )
                    return detail.model_dump_json()
                case 'update':
                    changes = TaskChanges.model_validate(
                        params.model_dump(include={*TaskChanges.model_fields}),
                    )
                    if not changes.model_dump(exclude_none=True):
                        return 'update needs at least one field to change.'
                    return _reply(
                        await self.service.update(self.origin, params.id, changes),
                    )
                case 'complete':
                    if not params.summary:
                        return 'complete needs the result as summary.'
                    return _reply(
                        await self.service.complete(
                            self.origin,
                            params.id,
                            params.summary,
                        ),
                    )
                case 'accept' | 'reject':
                    return _reply(
                        await self.service.answer(
                            self.origin,
                            params.id,
                            approved=params.action == 'accept',
                        ),
                    )
                case 'cancel':
                    return _reply(
                        await self.service.cancel(
                            self.origin,
                            params.id,
                            params.reason,
                        ),
                    )
        except AppError as error:
            return f'The tasks tool could not do that: {error.message}'

    async def _list(self) -> str:
        tasks = await self.service.page(
            self.turn.channel,
            self.turn.chat,
            statuses=('active', 'suggested'),
            limit=50,
        )
        return (
            '\n'.join(
                task.model_dump_json(exclude={'channel', 'chat'}) for task in tasks
            )
            or 'No open tasks in this chat.'
        )

    async def _create(self, params: TasksParams) -> str:
        if not (params.title and params.goal and params.done_when):
            return 'create needs title, goal and done_when.'
        return _reply(
            await self.service.create(
                self.origin,
                TaskDraft(
                    title=params.title,
                    goal=params.goal,
                    done_when=params.done_when,
                    until_at=params.until_at,
                    completion=params.completion or 'auto',
                ),
                suggested=params.suggested,
            ),
        )


def _reply(task: Task) -> str:
    result = {'task': task.model_dump(mode='json', exclude={'channel', 'chat'})}
    if (instruction := _NEXT.get(task.state)) is not None and not (
        task.state == 'waiting' and task.next_check_at is not None
    ):
        result['instruction'] = instruction
    return json.dumps(result, ensure_ascii=False)


def build_tasks(
    service: TaskServiceContract,
    config: BaseModel,
    scope: TurnScope,
) -> TasksTool:
    if not isinstance(config, TasksToolConfig):
        raise ToolError(f'tasks requires TasksToolConfig, got {type(config).__name__}')
    return TasksTool(service, scope)
