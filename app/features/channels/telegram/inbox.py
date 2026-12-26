from typing import Literal

from app.contracts.channels import InboundMessage
from lib.observability import Logger
from lib.redis import RedisContract, RedisLock

type Progress = Literal['waiting', 'started', 'unknown']

_DEDUPE_TTL = 6 * 60 * 60
_OPEN = 'telegram:open'
_IMPORTING = 'telegram:importing'
_WAITING = b'waiting'

_SETTLE = """
redis.call('set', KEYS[1], 'started', 'EX', ARGV[1])
redis.call('hdel', KEYS[2], ARGV[2])
redis.call('hdel', KEYS[3], ARGV[2])
"""

_ORPHAN = """
local marker = redis.call('get', KEYS[1])
if (marker and marker ~= 'waiting') or redis.call('hexists', KEYS[2], ARGV[1]) == 1 then
    return 0
end
return 1
"""

_TRANSFER = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
local staged = redis.call('hget', KEYS[3], ARGV[2])
local raw = redis.call('hget', KEYS[2], ARGV[2])
if (staged or raw) ~= ARGV[3] then return 0 end
if raw and raw ~= ARGV[3] then return 0 end
redis.call('lrem', KEYS[5], 0, ARGV[3])
if not staged and redis.call('get', KEYS[4]) ~= 'waiting' then return 2 end
redis.call('hset', KEYS[3], ARGV[2], ARGV[3])
redis.call('hdel', KEYS[2], ARGV[2])
redis.call('set', KEYS[4], 'started', 'EX', ARGV[4])
return 1
"""


class TelegramInbox:
    """Read v0.18 input and leave its duplicate marker during a rolling upgrade."""

    logger: Logger
    redis: RedisContract

    def __init__(self, redis: RedisContract, *, logger: Logger) -> None:
        self.logger = logger
        self.redis = redis

    async def duplicate(self, message: InboundMessage) -> bool:
        key = _key(message)
        async with self.redis.connect() as client:
            before = await client.get(key)
            if before == _WAITING:
                orphan = client.register_script(_ORPHAN)
                return not await orphan(
                    keys=[key, _OPEN],
                    args=[_field(message)],
                )
            return before is not None

    async def transfer(self, message: InboundMessage, lock: RedisLock) -> Progress:
        field = _field(message)
        suffix = f':t:{message.thread_key}' if message.thread_key else ''
        mailbox = f'telegram:{message.channel}:mailbox:{message.chat}{suffix}'
        async with self.redis.connect() as client:
            raw = await client.hget(_IMPORTING, field) or await client.hget(
                _OPEN,
                field,
            )
            if not raw or InboundMessage.model_validate_json(raw) != message:
                return 'unknown'
            transfer = client.register_script(_TRANSFER)
            result = await transfer(
                keys=[lock.key, _OPEN, _IMPORTING, _key(message), mailbox],
                args=[lock.token, field, raw, _DEDUPE_TTL],
            )
            if result == 1:
                return 'waiting'
            return 'started' if result == 2 else 'unknown'

    async def settle(self, messages: tuple[InboundMessage, ...]) -> None:
        """Let go of messages that were answered, or whose sender was told."""
        try:
            async with self.redis.connect() as client:
                for message in messages:
                    # A failed SET must leave both recovery hashes intact.
                    await client.eval(
                        _SETTLE,
                        3,
                        _key(message),
                        _OPEN,
                        _IMPORTING,
                        _DEDUPE_TTL,
                        _field(message),
                    )
        except Exception:
            self.logger.warning('Could not settle handled messages', exc_info=True)

    async def unfinished(self) -> tuple[InboundMessage, ...]:
        """Every message no turn is done with yet, oldest first."""
        async with self.redis.connect() as client:
            kept = await client.hgetall(_OPEN)
            kept.update(await client.hgetall(_IMPORTING))
        messages = []
        for raw in kept.values():
            try:
                message = InboundMessage.model_validate_json(raw)
                int(message.event)
                messages.append(message)
            except ValueError:
                self.logger.warning('Skipping an unreadable open message')
        return tuple(sorted(messages, key=lambda message: int(message.event)))


def _key(message: InboundMessage) -> str:
    return f'telegram:{message.channel}:{message.event}'


def _field(message: InboundMessage) -> str:
    return f'{message.channel}:{message.event}'
