from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.contracts.channels import InboundMessage
from app.contracts.notices import Notice
from app.contracts.runs import Interruption, LocalRunsContract, RunControlContract
from app.core.config.registry import HuginnConfig
from app.features.channels.telegram.actor import TelegramChatActor
from app.features.channels.telegram.inbox import TelegramInbox
from app.features.channels.telegram.outbox import TelegramOutbox
from app.features.channels.telegram.recovery import TelegramRecovery
from app.features.conversations.providers import OutboxService
from app.features.interactions.contracts import InteractionServiceContract
from lib.concurrency import TaskSupervisor
from tests.helpers.logging import make_logger
from tests.unit.app.features.channels.telegram.test_actor import inbound


class Left:
    """A recovery over the messages a stopped process left, and what it did with them."""

    def __init__(self, *messages: InboundMessage) -> None:
        self.actor = MagicMock(spec=TelegramChatActor)
        self.actor.inbox = AsyncMock(spec=TelegramInbox)
        self.actor.inbox.unfinished.return_value = messages
        self.actor.take_up = AsyncMock(return_value=True)
        self.outbox = MagicMock(spec=TelegramOutbox)
        service = AsyncMock(spec=OutboxService)
        self.outbox.service = lambda: service
        self.publish = service.publish
        self.local = AsyncMock(spec=LocalRunsContract)
        self.runs = AsyncMock(spec=RunControlContract)
        self.interactions = AsyncMock(spec=InteractionServiceContract)
        self.supervisor = TaskSupervisor(
            grace=timedelta(seconds=5),
            logger=make_logger(),
        )
        self.recovery = TelegramRecovery(
            lambda: MagicMock(spec=HuginnConfig),
            lambda: self.actor,
            self.outbox,
            self.supervisor,
            logger=make_logger(),
            local=lambda: self.local,
            runs=lambda: self.runs,
            interactions=lambda: self.interactions,
        )

    async def told(self, message: InboundMessage) -> list[str]:
        await self.recovery._interrupted(message)
        codes = []
        for call in self.publish.await_args_list:
            notice = call.args[2]
            assert isinstance(notice, Notice)
            assert call.kwargs['source'] is message
            codes.append(notice.code)
        return codes


async def test_only_a_message_seen_twice_is_taken_up() -> None:
    left = Left(inbound(1))

    await left.recovery.recover()
    await left.supervisor.drain()
    left.actor.take_up.assert_not_awaited()

    left.actor.inbox.unfinished.return_value = (inbound(1), inbound(2))
    await left.recovery.recover()
    await left.supervisor.drain()
    left.actor.take_up.assert_awaited_once()
    assert left.actor.take_up.await_args.args[:3] == (
        'support_bot',
        '555',
        frozenset({'1'}),
    )


@pytest.mark.parametrize(
    ('progress', 'codes'),
    [
        ('untouched', ['message_interrupted']),
        ('acted', ['message_interrupted_midway']),
        ('answered', []),
    ],
)
async def test_the_notice_says_how_far_the_turn_got(
    progress: str,
    codes: list[str],
) -> None:
    left, delegated = Left(), uuid4()
    left.local.interrupted.return_value = Interruption.model_validate(
        {'progress': progress, 'delegated': (delegated,)},
    )

    assert await left.told(inbound(1)) == codes
    left.runs.cancel.assert_awaited_once_with('support_bot', '555', delegated)


@pytest.mark.parametrize(
    ('retries', 'codes'),
    [(True, []), (False, ['message_interrupted'])],
)
async def test_an_answer_the_sweep_retries_needs_no_notice(
    retries: bool,
    codes: list[str],
) -> None:
    left, interaction = Left(), uuid4()
    left.local.interrupted.return_value = Interruption(progress='untouched')
    left.interactions.retries.return_value = retries
    press = inbound(1).model_copy(update={'interaction_id': interaction})

    assert await left.told(press) == codes
    left.interactions.retries.assert_awaited_once_with(interaction)
