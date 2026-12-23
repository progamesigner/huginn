from collections.abc import Awaitable, Callable

from app.contracts.channels import InboundCommand, InboundMessage
from app.contracts.notices import Notice

from .contracts import TaskServiceContract
from .notices import overview_notice


def waiting_handler(
    tasks: Callable[[], TaskServiceContract],
) -> Callable[[InboundCommand, InboundMessage], Awaitable[Notice]]:
    async def waiting(command: InboundCommand, message: InboundMessage) -> Notice:
        service, chat = tasks(), (message.channel, message.chat)
        return overview_notice(
            await service.waiting(*chat),
            await service.page(*chat, statuses=('active',), limit=100),
        )

    return waiting
