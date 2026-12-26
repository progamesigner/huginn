import asyncio
import time
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from pydantic import SecretStr

from app.contracts.channels import InboundMessage
from app.features.channels.telegram.actor import TelegramChatActor
from app.features.channels.telegram.config import TelegramChannelConfig
from lib.redis import RedisManager
from tests.helpers.logging import make_logger

pytestmark = pytest.mark.integration

_CHANNEL = TelegramChannelConfig(
    kind='telegram',
    token=SecretStr('bot-token'),
    secret_token=SecretStr('sekret'),
)
_TTL = timedelta(seconds=5)


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[RedisManager]:
    manager = RedisManager({None: redis_url})
    try:
        async with manager.connect() as client:
            # NOTE: a bot never reuses an update id, so forget the ones earlier tests took
            await client.delete(*(f'telegram:support_bot:{id}' for id in range(1, 6)))
        yield manager
    finally:
        await manager.dispose()


def message(event: int, chat: int) -> InboundMessage:
    return InboundMessage(
        channel='support_bot',
        chat=str(chat),
        event=str(event),
        id=str(event),
        kind='telegram',
        text=f'message {event}',
    )


class SettlingProcessor:
    rounds: list[tuple[str, ...]]
    settle: float
    calls: int

    def __init__(self, *, settle: float) -> None:
        self.rounds = []
        self.settle = settle
        self.calls = 0

    async def __call__(
        self,
        channel: TelegramChannelConfig,
        messages: tuple[InboundMessage, ...],
    ) -> None:
        self.calls += 1
        if self.calls == 1:
            # NOTE: hold the first round open so the other concurrent claims queue
            await asyncio.sleep(self.settle)
        self.rounds.append(tuple(message.event for message in messages))


async def test_concurrent_messages_to_one_chat_all_process_within_two_rounds(
    redis: RedisManager,
) -> None:
    processor = SettlingProcessor(settle=0.2)
    actor = TelegramChatActor(redis, processor, ttl=_TTL, logger=make_logger())
    chat_id = 12345

    messages = [message(i, chat_id) for i in range(1, 6)]
    await asyncio.gather(*(actor.handle(_CHANNEL, item) for item in messages))

    assert len(processor.rounds) <= 2
    processed = sorted(event for round_ in processor.rounds for event in round_)
    assert processed == ['1', '2', '3', '4', '5']


async def test_two_chats_process_concurrently_without_blocking_each_other(
    redis: RedisManager,
) -> None:
    a = SettlingProcessor(settle=0.2)
    b = SettlingProcessor(settle=0.2)
    actor_a = TelegramChatActor(redis, a, ttl=_TTL, logger=make_logger())
    actor_b = TelegramChatActor(redis, b, ttl=_TTL, logger=make_logger())

    started = time.perf_counter()
    await asyncio.gather(
        actor_a.handle(_CHANNEL, message(1, chat=111)),
        actor_b.handle(_CHANNEL, message(2, chat=222)),
    )
    elapsed = time.perf_counter() - started

    # NOTE: serialized processing would take ~2x settle; concurrent stays near 1x
    assert elapsed < 0.35
    assert a.rounds == [('1',)]
    assert b.rounds == [('2',)]


async def test_exclusive_work_processes_messages_queued_while_it_runs(
    redis: RedisManager,
) -> None:
    from app.core.config.registry import HuginnConfig
    from app.features.channels.config import ChannelConfigList

    rounds = list[tuple[str, ...]]()
    started, release = asyncio.Event(), asyncio.Event()

    async def process(
        channel: TelegramChannelConfig,
        messages: tuple[InboundMessage, ...],
    ) -> None:
        rounds.append(tuple(item.event for item in messages))

    async def work() -> None:
        started.set()
        await release.wait()

    config = HuginnConfig(
        sections={'channels': ChannelConfigList({'support_bot': _CHANNEL})},
    )
    actor = TelegramChatActor(
        redis,
        process,
        ttl=_TTL,
        logger=make_logger(),
        config=lambda: config,
    )
    running = asyncio.create_task(actor.run('support_bot', '333', work))
    try:
        async with asyncio.timeout(2):
            await started.wait()
        await asyncio.gather(
            *(actor.handle(_CHANNEL, message(event, 333)) for event in (1, 2, 3)),
        )
        assert not rounds
        release.set()
        async with asyncio.timeout(2):
            assert await running is True
        assert sorted(event for round_ in rounds for event in round_) == ['1', '2', '3']
        async with redis.connect() as client:
            assert await client.get('huginn:conv:support_bot:333:lock') is None
            assert await client.llen('telegram:support_bot:mailbox:333') == 0
    finally:
        release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_cancel_bypasses_the_owner_and_preserves_waiting_messages(
    redis: RedisManager,
) -> None:
    held, release = asyncio.Event(), asyncio.Event()
    rounds = list[tuple[str, ...]]()
    controls = list[str]()

    async def process(
        channel: TelegramChannelConfig,
        messages: tuple[InboundMessage, ...],
    ) -> None:
        rounds.append(tuple(item.event for item in messages))
        if len(rounds) == 1:
            held.set()
            await release.wait()

    async def control(channel: TelegramChannelConfig, item: InboundMessage) -> bool:
        if item.text != '/cancel':
            return False
        controls.append(item.event)
        return True

    owner = TelegramChatActor(redis, process, logger=make_logger())
    replica = TelegramChatActor(redis, process, control=control, logger=make_logger())
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(owner.handle(_CHANNEL, message(1, 444)))
        await held.wait()
        for event in (2, 3):
            await replica.handle(_CHANNEL, message(event, 444))
        await replica.handle(
            _CHANNEL,
            message(4, 444).model_copy(update={'text': '/cancel'}),
        )
        assert controls == ['4']
        await replica.handle(_CHANNEL, message(5, 444))
        assert rounds == [('1',)]
        release.set()
    assert rounds == [('1',), ('2', '3', '5')]
