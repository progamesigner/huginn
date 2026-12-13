import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import override

from pydantic import ValidationError

from app.contracts.channels import ChatExclusiveContract, InboundMessage
from app.core.channels import conversation_lock_key
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.features.channels.config import CHANNELS
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock, RedisMailbox

from .config import TelegramChannelConfig

_LOCK_TTL = timedelta(seconds=30)
_LOCK_WAIT_ATTEMPTS = 60
_LOCK_WAIT_INTERVAL = 1.0

TurnProcessor = Callable[
    [TelegramChannelConfig, tuple[InboundMessage, ...]],
    Awaitable[None],
]
# NOTE: answers True when it handled the message, which then never waits for the chat
Control = Callable[[TelegramChannelConfig, InboundMessage], Awaitable[bool]]


class TelegramChatActor(ChatExclusiveContract):
    logger: Logger
    redis: RedisContract
    process: TurnProcessor
    control: Control | None
    ttl: timedelta

    def __init__(
        self,
        redis: RedisContract,
        process: TurnProcessor,
        *,
        control: Control | None = None,
        ttl: timedelta = _LOCK_TTL,
        logger: Logger,
        config: Callable[[], HuginnConfig] | None = None,
    ) -> None:
        self.config = config
        self.logger = logger.bind(component='telegram')
        self.redis = redis
        self.process = process
        self.control = control
        self.ttl = ttl

    async def handle(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> None:
        if self.control is not None and await self.control(channel, message):
            return
        lock = RedisLock(
            self.redis,
            conversation_lock_key(message.channel, message.chat),
            ttl=self.ttl,
            logger=self.logger,
        )
        mailbox = RedisMailbox(
            lock,
            self._key(message.channel, message.chat, 'mailbox'),
        )

        # NOTE: the queue carries the contract's own serialization, so a drained round is
        # read back as our vocabulary and the vendor's payload never reaches the feature
        if not await mailbox.claim(message.model_dump_json().encode()):
            return

        async with lock.renew():
            await self.process(channel, (message,))
            await self._drain(message.channel, channel, mailbox)

    def _channel(self, name: str) -> TelegramChannelConfig | None:
        if self.config is None:
            return None
        try:
            channel = self.config().section(CHANNELS).root.get(name)
        except ConfigError:
            return None
        return channel if isinstance(channel, TelegramChannelConfig) else None

    @override
    def accepts(self, channel: str) -> bool:
        return self._channel(channel) is not None

    @override
    async def run(
        self,
        channel: str,
        chat: str,
        work: Callable[[], Awaitable[None]],
    ) -> bool:
        configured = self._channel(channel)
        if configured is None:
            return False
        lock = RedisLock(
            self.redis,
            conversation_lock_key(channel, chat),
            ttl=self.ttl,
            logger=self.logger,
        )
        mailbox = RedisMailbox[bytes](lock, self._key(channel, chat, 'mailbox'))
        for _ in range(_LOCK_WAIT_ATTEMPTS):
            if await lock.acquire():
                break
            await asyncio.sleep(_LOCK_WAIT_INTERVAL)
        else:
            return False
        try:
            async with lock.renew():
                # NOTE: a cancelled run is shutting down; queued messages wait for the next one
                try:
                    await work()
                except Exception:
                    await self._drain(channel, configured, mailbox)
                    raise
                await self._drain(channel, configured, mailbox)
        finally:
            await lock.release()
        return True

    async def _drain(
        self,
        name: str,
        channel: TelegramChannelConfig,
        mailbox: RedisMailbox[bytes],
    ) -> None:
        while batch := await mailbox.drain():
            await self.process(channel, _parse(name, batch, logger=self.logger))

    def _key(self, channel: str, chat: str, kind: str) -> str:
        return f'telegram:{channel}:{kind}:{chat}'


def _parse(
    name: str,
    batch: tuple[bytes, ...],
    *,
    logger: Logger,
) -> tuple[InboundMessage, ...]:
    messages = []
    for raw in batch:
        try:
            messages.append(InboundMessage.model_validate_json(raw))
        except ValidationError:
            logger.warning('Discarding unreadable queued message for %s', name)
    return tuple(messages)
