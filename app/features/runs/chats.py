from collections.abc import Callable
from typing import override
from uuid import UUID

from app.contracts.runs import RunControlContract

from .contracts import RunServiceContract
from .entities import RunScope
from .exceptions import InvalidRunError, RunConflictError, RunNotFoundError


class ChatRuns(RunControlContract):
    service: Callable[[], RunServiceContract]

    def __init__(self, service: Callable[[], RunServiceContract]) -> None:
        self.service = service

    @override
    async def cancel(
        self,
        channel: str,
        chat: str,
        run: UUID | None = None,
        *,
        thread_key: str = '',
    ) -> int:
        scope = _scope(channel, chat)
        service = self.service()
        if run is not None:
            try:
                live = (await service.get(scope, run)).run.status in {
                    'queued',
                    'running',
                    'waiting_for_input',
                }
            except RunNotFoundError:
                return 0
            return await _cancel(service, scope, run) if live else 0
        scope = scope.model_copy(update={'thread_key': thread_key})
        cancelled, cursor = 0, None
        while True:
            page = await service.list(
                scope,
                statuses=('queued', 'running', 'waiting_for_input'),
                limit=100,
                cursor=cursor,
            )
            for found in page.runs:
                cancelled += await _cancel(service, scope, found.id)
            if page.next_cursor is None:
                return cancelled
            cursor = page.next_cursor

    @override
    async def steer(
        self,
        channel: str,
        chat: str,
        run: UUID,
        text: str,
        account: UUID | None = None,
    ) -> bool:
        try:
            await self.service().steer(_scope(channel, chat), run, text, account)
        except RunNotFoundError, RunConflictError:
            return False
        return True

    @override
    async def follow_up(
        self,
        channel: str,
        chat: str,
        run: UUID,
        text: str,
        *,
        account: UUID,
        message_id: str,
    ) -> bool:
        try:
            await self.service().follow_up(
                _scope(channel, chat),
                run,
                text,
                account,
                message_id,
            )
        except InvalidRunError, RunNotFoundError, RunConflictError:
            return False
        return True


async def _cancel(service: RunServiceContract, scope: RunScope, run: UUID) -> int:
    try:
        await service.cancel(scope, run)
    except RunNotFoundError, RunConflictError:
        return 0
    return 1


def _scope(channel: str, chat: str) -> RunScope:
    # NOTE: no executors: the chat reads, cancels and steers but queues nothing here
    return RunScope(
        creator=f'chat:{channel}',
        executors=frozenset(),
        channel=channel,
        chat=chat,
    )
