from collections.abc import Callable
from typing import override
from uuid import UUID

from app.contracts.jobs import RunControlContract

from .contracts import JobServiceContract
from .entities import JobScope
from .exceptions import JobConflictError, JobNotFoundError


class ChatRuns(RunControlContract):
    service: Callable[[], JobServiceContract]

    def __init__(self, service: Callable[[], JobServiceContract]) -> None:
        self.service = service

    @override
    async def cancel(self, channel: str, chat: str) -> int:
        scope = _scope(channel, chat)
        service = self.service()
        cancelled, cursor = 0, None
        while True:
            page = await service.list(
                scope,
                statuses=('queued', 'running'),
                limit=100,
                cursor=cursor,
            )
            for run in page.runs:
                try:
                    await service.cancel(scope, run.id)
                except JobNotFoundError, JobConflictError:
                    continue
                cancelled += 1
            if page.next_cursor is None:
                return cancelled
            cursor = page.next_cursor

    @override
    async def steer(self, channel: str, chat: str, run: UUID, text: str) -> bool:
        try:
            await self.service().steer(_scope(channel, chat), run, text)
        except JobNotFoundError, JobConflictError:
            return False
        return True


def _scope(channel: str, chat: str) -> JobScope:
    # NOTE: no executors: the chat reads, cancels and steers but queues nothing here
    return JobScope(
        creator=f'chat:{channel}',
        executors=frozenset(),
        channel=channel,
        chat=chat,
    )
