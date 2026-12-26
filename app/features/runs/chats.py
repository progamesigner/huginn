from collections.abc import Callable
from contextlib import suppress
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
        run: UUID,
    ) -> None:
        with suppress(RunNotFoundError, RunConflictError):
            await self.service().cancel(_scope(channel, chat), run)

    @override
    async def steer(
        self,
        channel: str,
        chat: str,
        run: UUID,
        text: str,
        account: UUID | None = None,
        *,
        steer_id: UUID | None = None,
    ) -> bool:
        try:
            await self.service().steer(
                _scope(channel, chat),
                run,
                text,
                account,
                steer_id=steer_id,
            )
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


def _scope(channel: str, chat: str) -> RunScope:
    # NOTE: no executors: the chat reads, cancels and steers but queues nothing here
    return RunScope(
        creator=f'chat:{channel}',
        executors=frozenset(),
        channel=channel,
        chat=chat,
    )
