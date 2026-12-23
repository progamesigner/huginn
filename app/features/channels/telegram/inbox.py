from typing import Literal

from pydantic import ValidationError

from app.contracts.channels import InboundMessage
from lib.observability import Logger
from lib.redis import RedisContract

type Progress = Literal['waiting', 'started', 'unknown']

_DEDUPE_TTL = 6 * 60 * 60
_OPEN = 'telegram:open'
_WAITING, _STARTED = b'waiting', b'started'


class TelegramInbox:
    """The messages Telegram handed over, each kept until its turn is done with it."""

    logger: Logger
    redis: RedisContract

    def __init__(self, redis: RedisContract, *, logger: Logger) -> None:
        self.logger = logger
        self.redis = redis

    async def accept(self, message: InboundMessage) -> bool:
        """Keep a new message; False for one Telegram delivered before."""
        key = _key(message)
        async with self.redis.connect() as client:
            new = await client.set(key, _WAITING, nx=True, ex=_DEDUPE_TTL)
            # NOTE: a crash between the two writes acknowledged nothing, so it comes again
            if new or await client.get(key) == _WAITING:
                await client.hsetnx(_OPEN, _field(message), message.model_dump_json())
            return bool(new)

    async def begin(self, message: InboundMessage) -> Progress:
        """Take the message for a turn, and say whether another took it before."""
        try:
            async with self.redis.connect() as client:
                before = await client.set(
                    _key(message),
                    _STARTED,
                    ex=_DEDUPE_TTL,
                    get=True,
                )
        except Exception:
            # NOTE: like dedupe, answering beats exactly-once while Redis is away
            self.logger.warning(
                'Could not mark %s started',
                message.event,
                exc_info=True,
            )
            return 'unknown'
        if before == _STARTED:
            return 'started'
        return 'waiting' if before == _WAITING else 'unknown'

    async def settle(self, messages: tuple[InboundMessage, ...]) -> None:
        """Let go of messages that were answered, or whose sender was told."""
        try:
            async with self.redis.connect() as client:
                for message in messages:
                    # NOTE: a late copy in the mailbox must not start a second turn
                    await client.set(_key(message), _STARTED, ex=_DEDUPE_TTL)
                    await client.hdel(_OPEN, _field(message))
        except Exception:
            self.logger.warning('Could not settle handled messages', exc_info=True)

    async def unfinished(self) -> tuple[InboundMessage, ...]:
        """Every message no turn is done with yet, oldest first."""
        async with self.redis.connect() as client:
            kept = await client.hgetall(_OPEN)
        messages = []
        for raw in kept.values():
            try:
                messages.append(InboundMessage.model_validate_json(raw))
            except ValidationError:
                self.logger.warning('Skipping an unreadable open message')
        return tuple(sorted(messages, key=lambda message: int(message.event)))


def _key(message: InboundMessage) -> str:
    return f'telegram:{message.channel}:{message.event}'


def _field(message: InboundMessage) -> str:
    return f'{message.channel}:{message.event}'
