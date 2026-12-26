import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr

from app.contracts.channels import InboundMessage
from app.core.channels import conversation_lock_key
from app.core.config.registry import HuginnConfig
from app.features.channels.config import ChannelConfigList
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
        yield manager
    finally:
        await manager.dispose()


def actor(redis: RedisManager) -> TelegramChatActor:
    config = HuginnConfig(
        sections={'channels': ChannelConfigList({'support_bot': _CHANNEL})},
    )
    return TelegramChatActor(
        redis,
        MagicMock(),
        config=lambda: config,
        inputs=MagicMock(),
        runs=MagicMock(),
        logger=make_logger(),
        ttl=_TTL,
    )


async def test_old_worker_excludes_only_its_own_topic(redis: RedisManager) -> None:
    chat = actor(redis)
    work = AsyncMock()
    key = conversation_lock_key('support_bot', '555', '11')
    async with redis.connect() as client:
        await client.set(key, b'old', ex=20)
        assert not await chat.take_up(
            'support_bot',
            '555',
            frozenset({'1'}),
            work,
            thread_key='11',
        )
        work.assert_not_awaited()
        assert await chat.run('support_bot', '555', work, thread_key='12')
        assert await client.get(key) == b'old'
        await client.delete(key)
    work.assert_awaited_once()


async def test_cancellation_releases_legacy_lock(redis: RedisManager) -> None:
    chat = actor(redis)
    started = asyncio.Event()

    async def work() -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(chat.run('support_bot', '555', work))
    await asyncio.wait_for(started.wait(), 5)
    async with redis.connect() as client:
        key = conversation_lock_key('support_bot', '555')
        assert await client.exists(key)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not await client.exists(key)


async def test_expiry_between_legacy_lookup_and_orphan_check_keeps_retry(
    redis: RedisManager,
) -> None:
    inbox = actor(redis).inbox
    message = InboundMessage(
        channel='support_bot',
        chat='555',
        event='999',
        id='999',
        kind='telegram',
        text='retry',
    )
    key = 'telegram:support_bot:999'
    async with redis.connect() as client:
        await client.set(key, b'waiting', ex=60)

        with patch.object(client, 'get', client.getdel):
            assert not await inbox.duplicate(message)
