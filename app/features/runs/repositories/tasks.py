from uuid import UUID

from sqlalchemy import Text, column, exists, func, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.runs import RunOrigin
from app.features.conversations.providers import lock_chats
from app.features.runs.exceptions import InvalidRunError
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TriggerScheduleRecord
from lib.database import GUID
from lib.guid import parse_guid

_TASK = table(
    'task',
    column('id', GUID()),
    column('account_id', GUID()),
    column('chat_id', GUID()),
    column('status', Text()),
    column('thread_key', Text()),
    schema='public',
)
_INTERACTION = table(
    'interaction',
    column('id', GUID()),
    column('task_id', GUID()),
    schema='public',
)


async def check_task(
    session: AsyncSession,
    task: UUID,
    chat_id: UUID,
    *,
    job: RunOrigin | None = None,
) -> None:
    """Refuse new work for a task of another chat, or one that is not under way."""
    # NOTE: a task closes under the lock of its chat, so it stays open until this commits
    await lock_chats(session, [chat_id])
    query = select(_TASK.c.status).where(_TASK.c.id == task, _TASK.c.chat_id == chat_id)
    if job is not None:
        query = query.where(
            _TASK.c.thread_key == job.thread_key,
            _TASK.c.account_id.is_not_distinct_from(parse_guid(job.account)),
        )
    status = await session.scalar(query)
    if status is None:
        raise InvalidRunError(f'Task {task} does not exist in this chat.')
    if status != 'active':
        raise InvalidRunError(
            f'Task {task} is {status}; only an active task gets work.',
        )


def task_workspace(task: UUID) -> str:
    return f'task:{task}'


async def carries_task(
    session: AsyncSession,
    task: UUID,
    origin: RunOrigin | None,
) -> bool:
    """Whether a run may take up the files and session that the task's runs share."""
    if origin is None or (account := parse_guid(origin.account)) is None:
        return False
    owner = await session.scalar(select(_TASK.c.account_id).where(_TASK.c.id == task))
    if owner != account:
        return False
    # NOTE: a run cannot wait for the workspace that the run asking for it holds
    return origin.run_id is None or not await session.scalar(
        select(
            exists().where(
                AgentRunRecord.id == origin.run_id,
                AgentRunRecord.workspace_key == task_workspace(task),
            ),
        ),
    )


async def inherited_task(
    session: AsyncSession,
    *,
    schedule: UUID | None = None,
    interaction: UUID | None = None,
    parent: UUID | None = None,
) -> UUID | None:
    """The task a run works on, taken from whatever started it."""
    if schedule is None and interaction is None and parent is None:
        return None
    task = await session.scalar(
        select(
            func.coalesce(
                select(TriggerScheduleRecord.task_id)
                .where(TriggerScheduleRecord.id == schedule)
                .scalar_subquery(),
                select(_INTERACTION.c.task_id)
                .where(_INTERACTION.c.id == interaction)
                .scalar_subquery(),
                select(AgentRunRecord.task_id)
                .where(AgentRunRecord.id == parent)
                .scalar_subquery(),
            ),
        ),
    )
    return task if isinstance(task, UUID) else None
