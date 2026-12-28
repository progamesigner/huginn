from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.contracts.channels import (
    InboundAttachment,
    InboundCommand,
    InboundMessage,
    TurnInputsContract,
)
from app.contracts.runs import QueuedTurn, RunClaim
from app.core.config.registry import HuginnConfig
from app.features.channels.config import ChannelConfigList
from app.features.channels.telegram.actor import TelegramChatActor
from app.features.channels.telegram.config import TelegramChannelConfig
from lib.redis import RedisLock
from tests.helpers.logging import make_logger
from tests.helpers.redis import FakeClient, make_redis

_VOICE = InboundAttachment(kind='audio', mime='audio/ogg', reference='v', unique='v')


def channel() -> TelegramChannelConfig:
    return TelegramChannelConfig(
        kind='telegram',
        agent='fixture',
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


def actor() -> TelegramChatActor:
    config = HuginnConfig(
        sections={'channels': ChannelConfigList({'support_bot': channel()})},
    )
    processor = MagicMock()
    processor.process = AsyncMock()
    processor.control = AsyncMock(return_value=False)
    processor.commands.names.return_value = ('new', 'compact', 'help')
    inputs = AsyncMock(spec=TurnInputsContract)
    return TelegramChatActor(
        make_redis(FakeClient()),
        processor,
        inputs=lambda: inputs,
        runs=MagicMock(),
        config=lambda: config,
        logger=make_logger(),
    )


async def test_accepted_input_waits_for_a_worker() -> None:
    chat = actor()
    await chat.handle(channel(), inbound(1))
    enqueue = chat.inputs().enqueue
    assert isinstance(enqueue, AsyncMock)
    enqueue.assert_awaited_once_with(inbound(1), 'fixture')
    assert isinstance(chat.processor.process, AsyncMock)
    chat.processor.process.assert_not_awaited()


@pytest.mark.parametrize(
    ('name', 'queued'),
    [('new', True), ('compact', True), ('help', False)],
)
async def test_only_history_commands_wait(name: str, queued: bool) -> None:
    chat = actor()
    message = inbound(1).model_copy(
        update={'command': InboundCommand(name=name, args='')},
    )
    await chat.handle(channel(), message)
    enqueue = chat.inputs().enqueue
    assert isinstance(enqueue, AsyncMock)
    assert enqueue.await_count == int(queued)
    assert isinstance(chat.processor.process, AsyncMock)
    assert chat.processor.process.await_count == int(not queued)


async def test_control_skips_queue() -> None:
    chat = actor()
    assert isinstance(chat.processor.control, AsyncMock)
    chat.processor.control.return_value = True
    await chat.handle(channel(), inbound(1))
    enqueue = chat.inputs().enqueue
    assert isinstance(enqueue, AsyncMock)
    enqueue.assert_not_awaited()


async def test_busy_legacy_topic_never_runs_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('app.features.channels.telegram.actor._LOCK_WAIT_ATTEMPTS', 1)
    monkeypatch.setattr(RedisLock, 'acquire', AsyncMock(return_value=False))
    chat = actor()
    assert chat.accepts('support_bot')
    assert not chat.accepts('unconfigured')
    work = AsyncMock()
    assert not await chat.run('support_bot', '555', work)
    work.assert_not_awaited()


@pytest.mark.parametrize(
    ('agent', 'update', 'durable'),
    [
        ('fixture', {}, False),
        (None, {}, True),
        ('fixture', {'text': '/plan trip'}, True),
        ('fixture', {'command': InboundCommand(name='new', args='')}, True),
        (
            'fixture',
            {'attachments': (_VOICE,)},
            True,
        ),
    ],
    ids=['plain', 'router', 'slash', 'command', 'voice'],
)
async def test_claim_is_durable_before_the_turn_reaches_outside(
    agent: str | None,
    update: dict[str, object],
    durable: bool,
) -> None:
    configured = channel().model_copy(update={'agent': agent})
    config = HuginnConfig(
        sections={'channels': ChannelConfigList({'support_bot': configured})},
    )
    order = list[str]()
    chat = actor()
    chat.config = lambda: config
    inputs, runs = chat.inputs(), MagicMock()
    assert isinstance(inputs, AsyncMock)
    inputs.load.return_value = ((inbound(1).model_copy(update=update), None),)
    runs.hold = AsyncMock(side_effect=lambda *_, **__: order.append('hold') or True)
    chat.runs = lambda: runs
    assert isinstance(chat.processor.process, AsyncMock)
    chat.processor.process.side_effect = lambda *_, **__: order.append('process')
    claim = RunClaim(run=uuid4(), number=1)
    await chat.answer(
        QueuedTurn(claim, 'telegram:', '', None, abandoned=False, failures=0),
    )
    runs.hold.assert_awaited_once_with(claim, durable=durable)
    assert order == ['hold', 'process']
