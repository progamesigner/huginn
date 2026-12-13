from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from pydantic import SecretStr

from app.contracts.channels import InboundMessage
from app.features.channels.telegram.actor import TelegramChatActor
from app.features.channels.telegram.config import TelegramChannelConfig
from tests.helpers.logging import make_logger
from tests.helpers.redis import FakeClient, make_redis

_TTL = timedelta(seconds=60)

type Rounds = list[tuple[str, ...]]
type Processor = Callable[
    [TelegramChannelConfig, tuple[InboundMessage, ...]],
    Awaitable[None],
]


def channel() -> TelegramChannelConfig:
    return TelegramChannelConfig(
        kind='telegram',
        token=SecretStr('bot-token'),
        secret_token=SecretStr('sekret'),
    )


def inbound(event: int, chat: int = 555) -> InboundMessage:
    return InboundMessage(
        channel='support_bot',
        chat=str(chat),
        event=str(event),
        id=str(event),
        kind='telegram',
        text=f'message {event}',
    )


def queued(event: int, chat: int = 555) -> bytes:
    return inbound(event, chat).model_dump_json().encode()


def collector() -> tuple[Rounds, Processor]:
    rounds = []

    async def process(
        ch: TelegramChannelConfig,
        messages: tuple[InboundMessage, ...],
    ) -> None:
        rounds.append(tuple(message.event for message in messages))

    return rounds, process


async def test_a_refused_claim_leaves_processing_to_the_owner() -> None:
    rounds, process = collector()
    actor = TelegramChatActor(
        make_redis(FakeClient(outcomes=[0])),
        process,
        ttl=_TTL,
        logger=make_logger(),
    )

    await actor.handle(channel(), inbound(1))

    assert rounds == []


async def test_the_owner_processes_its_own_message_then_stops_on_an_empty_drain() -> (
    None
):
    rounds, process = collector()
    client = FakeClient(outcomes=[1, []])
    actor = TelegramChatActor(
        make_redis(client),
        process,
        ttl=_TTL,
        logger=make_logger(),
    )

    await actor.handle(channel(), inbound(1))

    assert rounds == [('1',)]


async def test_a_non_empty_drain_coalesces_into_a_second_round() -> None:
    rounds, process = collector()
    client = FakeClient(outcomes=[1, [queued(2), queued(3)], []])
    actor = TelegramChatActor(
        make_redis(client),
        process,
        ttl=_TTL,
        logger=make_logger(),
    )

    await actor.handle(channel(), inbound(1))

    assert rounds == [('1',), ('2', '3')]


async def test_unreadable_queued_bytes_are_dropped_from_the_round() -> None:
    rounds, process = collector()
    client = FakeClient(outcomes=[1, [b'not json', queued(2)], []])
    actor = TelegramChatActor(
        make_redis(client),
        process,
        ttl=_TTL,
        logger=make_logger(),
    )

    await actor.handle(channel(), inbound(1))

    assert rounds == [('1',), ('2',)]


async def test_the_claim_queues_the_port_message_itself() -> None:
    _, process = collector()
    client = FakeClient(outcomes=[1, []])
    actor = TelegramChatActor(
        make_redis(client),
        process,
        ttl=_TTL,
        logger=make_logger(),
    )
    message = inbound(1)

    await actor.handle(channel(), message)

    # NOTE: the queue has to round-trip the contract, not the vendor payload it came from
    _, keys, args = client.evaluated[0]
    payload = args[-1]

    assert keys == (
        'huginn:conv:support_bot:555:lock',
        'telegram:support_bot:mailbox:555',
    )
    assert isinstance(payload, bytes)
    assert InboundMessage.model_validate_json(payload) == message


async def test_a_controlled_message_never_waits_for_the_busy_chat() -> None:
    rounds, process = collector()
    client = FakeClient(outcomes=[0])
    seen = list[str]()

    async def control(ch: TelegramChannelConfig, message: InboundMessage) -> bool:
        seen.append(message.event)
        return message.event == '1'

    actor = TelegramChatActor(
        make_redis(client),
        process,
        control=control,
        ttl=_TTL,
        logger=make_logger(),
    )

    await actor.handle(channel(), inbound(1))
    assert (seen, rounds, client.evaluated) == (['1'], [], [])
    await actor.handle(channel(), inbound(2))
    assert seen == ['1', '2']
    assert client.evaluated


async def test_exclusive_work_drains_the_same_mailbox_before_releasing() -> None:
    from app.core.config.registry import HuginnConfig
    from app.features.channels.config import ChannelConfigList

    rounds, process = collector()
    client = FakeClient(outcomes=[[queued(2), queued(3)], []])
    config = HuginnConfig(
        sections={'channels': ChannelConfigList({'support_bot': channel()})},
    )
    actor = TelegramChatActor(
        make_redis(client),
        process,
        logger=make_logger(),
        config=lambda: config,
    )
    seen = list[str]()

    async def work() -> None:
        seen.append('work')
        assert not rounds

    assert actor.accepts('support_bot')
    assert not actor.accepts('http:web')
    assert await actor.run('support_bot', '555', work) is True
    assert seen == ['work']
    assert rounds == [('2', '3')]
    assert client.evaluated[0][1] == (
        'huginn:conv:support_bot:555:lock',
        'telegram:support_bot:mailbox:555',
    )


async def test_exclusive_work_timeout_never_runs_or_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    import app.features.channels.telegram.actor as module
    from app.core.config.registry import HuginnConfig
    from app.features.channels.config import ChannelConfigList
    from lib.redis import RedisLock

    monkeypatch.setattr(module, '_LOCK_WAIT_ATTEMPTS', 1, raising=False)
    monkeypatch.setattr(module, '_LOCK_WAIT_INTERVAL', 0, raising=False)
    monkeypatch.setattr(RedisLock, 'acquire', AsyncMock(return_value=False))
    rounds, process = collector()
    client = FakeClient()
    config = HuginnConfig(
        sections={'channels': ChannelConfigList({'support_bot': channel()})},
    )
    actor = TelegramChatActor(
        make_redis(client),
        process,
        logger=make_logger(),
        config=lambda: config,
    )
    work = AsyncMock()
    assert await actor.run('support_bot', '555', work) is False
    work.assert_not_awaited()
    assert not rounds
    assert not client.evaluated


async def test_cancelled_exclusive_work_leaves_the_mailbox_for_the_next_turn() -> None:
    import asyncio

    from app.core.config.registry import HuginnConfig
    from app.features.channels.config import ChannelConfigList

    rounds, process = collector()
    client = FakeClient(outcomes=[[queued(2)], []])
    config = HuginnConfig(
        sections={'channels': ChannelConfigList({'support_bot': channel()})},
    )
    actor = TelegramChatActor(
        make_redis(client),
        process,
        logger=make_logger(),
        config=lambda: config,
    )

    async def work() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await actor.run('support_bot', '555', work)
    assert not rounds
