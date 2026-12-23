from uuid import UUID

from sqlalchemy import Text, column, func, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.providers import lock_chats
from app.features.runs.exceptions import InvalidRunError
from app.features.runs.sources.sqlalchemy import AgentRunRecord, TriggerScheduleRecord
from lib.database import GUID

_TASK = table(
    'task',
    column('id', GUID()),
    column('chat_id', GUID()),
    column('status', Text()),
    schema='public',
)
_INTERACTION = table(
    'interaction',
    column('id', GUID()),
    column('task_id', GUID()),
    schema='public',
)


async def check_task(session: AsyncSession, task: UUID, chat_id: UUID) -> None:
    """Refuse new work for a task of another chat, or one that is not under way."""
    # NOTE: a task closes under the lock of its chat, so it stays open until this commits
    await lock_chats(session, [chat_id])
    status = await session.scalar(
        select(_TASK.c.status).where(_TASK.c.id == task, _TASK.c.chat_id == chat_id),
    )
    if status is None:
        raise InvalidRunError(f'Task {task} does not exist in this chat.')
    if status != 'active':
        raise InvalidRunError(
            f'Task {task} is {status}; only an active task gets work.',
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
