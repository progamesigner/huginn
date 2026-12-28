import hashlib
from abc import abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

from app.contracts.auth import ApiClient
from app.contracts.channels import DeliveredMessage
from app.contracts.notices import Notice


def user_channel_prefix(key: str) -> str:
    return f'http:{len(key)}:{key}:user:'


def conversation_channel(client: ApiClient) -> str:
    if client.asserted_user is None:
        return client.key
    digest = hashlib.sha256(client.asserted_user.encode()).hexdigest()
    return f'{user_channel_prefix(client.key)}{digest}'


def topic_key(chat: UUID, thread_key: str) -> str:
    """A topic keeps its place across conversation changes."""
    return f'{chat}:{thread_key}'


def conversation_lock_key(channel: str, chat: str, thread_key: str = '') -> str:
    # NOTE: a chat without topics keeps the key older versions lock during a rolling update
    thread = f':t:{thread_key}' if thread_key else ''
    return f'huginn:conv:{channel}:{chat}{thread}:lock'


class ReplyDelivery:
    @abstractmethod
    async def on_text(self, fragment: str) -> None: ...

    async def on_notice(self, notice: Notice) -> None:
        pass

    async def bind_events(self, events: tuple[UUID, ...]) -> bool:
        return False

    async def close(self) -> None:
        pass

    _delivery: Callable[[Sequence[DeliveredMessage]], Awaitable[None]] | None = None
    _messages: tuple[DeliveredMessage, ...] = ()

    def messages(self) -> tuple[str, ...]:
        return tuple(message.external_id for message in self._messages)

    async def bind_delivery(
        self,
        callback: Callable[[Sequence[DeliveredMessage]], Awaitable[None]],
    ) -> None:
        self._delivery = callback
        if self._messages:
            await callback(self._messages)

    async def sent(self, message: str) -> None:
        receipt = DeliveredMessage(external_id=message)
        self._messages = (*self._messages, receipt)
        if self._delivery is not None:
            await self._delivery((receipt,))
