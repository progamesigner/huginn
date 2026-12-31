from app.contracts.channels import InboundMessage
from lib.observability import Logger
from lib.redis import RedisContract

_DEDUPE_TTL = 6 * 60 * 60


class TelegramInbox:
    """Remember which updates were accepted, so a repeated webhook is skipped."""

    logger: Logger
    redis: RedisContract

    def __init__(self, redis: RedisContract, *, logger: Logger) -> None:
        self.logger = logger
        self.redis = redis

    async def duplicate(self, message: InboundMessage) -> bool:
        async with self.redis.connect() as client:
            return await client.get(_key(message)) is not None

    async def settle(self, message: InboundMessage) -> None:
        """Mark a message that was accepted."""
        try:
            async with self.redis.connect() as client:
                await client.set(_key(message), 'started', ex=_DEDUPE_TTL)
        except Exception:
            self.logger.warning('Could not mark an accepted message', exc_info=True)


def _key(message: InboundMessage) -> str:
    return f'telegram:{message.bot_channel or message.channel}:{message.event}'
