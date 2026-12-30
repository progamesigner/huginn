import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from itertools import count
from typing import override

from app.contracts.channels import (
    ChatExclusiveContract,
    InboundMessage,
    TurnInputsContract,
)
from app.contracts.runs import LocalRunsContract, QueuedTurn
from app.core.channels import conversation_lock_key
from app.core.config.exceptions import ConfigError
from app.core.config.registry import HuginnConfig
from app.features.agents.contracts import RunGuidance, guided
from app.features.channels.config import CHANNELS
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock

from .config import TelegramChannelConfig
from .inbox import TelegramInbox
from .turns import TelegramTurnProcessor

_LOCK_TTL = timedelta(seconds=30)
_LOCK_WAIT_ATTEMPTS = 60
_LOCK_WAIT_INTERVAL = 1.0


def _reaches_outside(
    channel: TelegramChannelConfig,
    messages: tuple[InboundMessage, ...],
) -> bool:
    """Whether the turn calls a model, Telegram or a command library before it starts."""
    return channel.agent is None or any(
        message.attachments
        or message.command is not None
        or message.text.startswith('/')
        for message in messages
    )


class TelegramChatActor(ChatExclusiveContract):
    """Serialize claimed turns with older workers while Redis still holds legacy input."""

    def __init__(
        self,
        redis: RedisContract,
        processor: TelegramTurnProcessor,
        *,
        inputs: Callable[[], TurnInputsContract],
        runs: Callable[[], LocalRunsContract],
        logger: Logger,
        config: Callable[[], HuginnConfig],
        ttl: timedelta = _LOCK_TTL,
    ) -> None:
        self.config = config
        self.logger = logger.bind(component='telegram')
        self.inbox = TelegramInbox(redis, logger=self.logger)
        self.redis = redis
        self.processor = processor
        self.inputs = inputs
        self.runs = runs
        self.ttl = ttl

    async def handle(
        self,
        channel: TelegramChannelConfig,
        message: InboundMessage,
    ) -> None:
        if await self.processor.control(channel, message):
            return
        if (
            message.command is not None
            and message.command.name not in {'new', 'compact'}
            and message.command.name in self.processor.commands.names()
        ):
            await self.processor.process(channel, (message,))
            return
        agent = channel.agent or (channel.router.fallback if channel.router else None)
        if not agent:
            raise ValueError('Missing channel agent')
        await self.inputs().enqueue(message, agent)

    async def answer(self, turn: QueuedTurn) -> None:
        if isinstance(turn.payload, dict) and turn.payload.get('command') == 'started':
            raise RuntimeError('Interrupted command')
        items = await self.inputs().load(turn.claim.run)
        if not items:
            raise LookupError('Missing turn input')
        first = items[0][0]
        configured = self._channel(first.bot_channel or first.channel)
        if configured is None:
            raise LookupError('Missing channel')

        processing = list[asyncio.Task[None]]()

        async def work(_: RedisLock) -> None:
            if not await self.runs().hold(
                turn.claim,
                durable=_reaches_outside(configured, tuple(item for item, _ in items)),
            ):
                return
            with guided(RunGuidance(self.runs(), turn.claim)):
                processing.append(
                    asyncio.create_task(
                        self.processor.process(
                            configured,
                            tuple(item for item, _ in items),
                            claim=turn.claim,
                            events={
                                item.event: event
                                for item, event in items
                                if event is not None
                            },
                        ),
                    ),
                )
                try:
                    await asyncio.shield(processing[0])
                except asyncio.CancelledError:
                    processing[0].cancel()
                    raise

        try:
            await self._hold(first.channel, first.chat, work, None, first.thread_key)
        finally:
            # A tool that ignores cancellation must not keep renewing the Redis lock.
            if processing:
                await asyncio.gather(*processing, return_exceptions=True)

    def _channel(self, name: str) -> TelegramChannelConfig | None:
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
        *,
        thread_key: str = '',
    ) -> bool:
        configured = self._channel(channel)
        if configured is None:
            return False
        return await self._hold(
            channel,
            chat,
            lambda _: work(),
            _LOCK_WAIT_ATTEMPTS,
            thread_key,
        )

    async def take_up(
        self,
        channel: str,
        chat: str,
        events: frozenset[str],
        interrupted: Callable[[InboundMessage], Awaitable[None]],
        *,
        thread_key: str = '',
    ) -> bool:
        """Finish what a stopped owner left; False while the topic still has an owner."""
        configured = self._channel(channel)
        if configured is None:
            return False

        async def work(lock: RedisLock) -> None:
            for message in await self.inbox.unfinished():
                if (message.channel, message.chat, message.thread_key) != (
                    channel,
                    chat,
                    thread_key,
                ) or message.event not in events:
                    continue
                before = await self.inbox.transfer(message, lock)
                if before == 'unknown':
                    continue
                if before == 'waiting' and message.interaction_id is None:
                    await self.handle(configured, message)
                else:
                    await interrupted(message)
                await self.inbox.settle((message,))

        return await self._hold(channel, chat, work, 1, thread_key)

    async def _hold(
        self,
        channel: str,
        chat: str,
        work: Callable[[RedisLock], Awaitable[None]],
        attempts: int | None,
        thread_key: str,
    ) -> bool:
        lock = RedisLock(
            self.redis,
            conversation_lock_key(channel, chat, thread_key),
            ttl=self.ttl,
            logger=self.logger,
        )
        for attempt in count() if attempts is None else range(attempts):
            if attempt:
                await asyncio.sleep(_LOCK_WAIT_INTERVAL)
            try:
                if await lock.acquire():
                    break
            except Exception as failure:
                if attempts is not None:
                    raise
                self.logger.warning(
                    'Waiting for topic lock (%s)',
                    type(failure).__name__,
                )
        else:
            return False
        try:
            async with lock.renew():
                await work(lock)
        finally:
            try:
                await lock.release()
            except Exception as failure:
                self.logger.warning(
                    'Topic lock will expire',
                    exc_info=(RuntimeError, RuntimeError(type(failure).__name__), None),
                )
        return True
