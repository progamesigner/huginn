from typing import override
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.contracts.channels import (
    ActionButton,
    ChannelNotifierContract,
    ChannelReplyContract,
    MessageOptions,
    ReplyArtifact,
    SentMessage,
    TurnEnding,
)
from app.features.agents.contracts import TurnServiceContract
from app.features.agents.entities import TurnRequest
from app.features.tools.schedules.runner import ScheduledTurnRunner


class Turns(TurnServiceContract):
    def __init__(self, ending: TurnEnding | None) -> None:
        self.ending = ending

    @override
    async def handle(self, request: TurnRequest, reply: ChannelReplyContract) -> None:
        await reply.on_text('half an ans')
        if self.ending is not None:
            await reply.unfinished(self.ending)
        await reply.finish()


class Notes(ChannelNotifierContract):
    def __init__(self) -> None:
        self.sent = list[str]()
        self.edits = list[tuple[str, str, str, tuple[ActionButton, ...]]]()

    @override
    async def notify(
        self,
        channel: str,
        chat: str,
        text: str,
        options: MessageOptions | None = None,
    ) -> SentMessage | None:
        self.sent.append(text)
        return None

    @override
    async def react(self, channel: str, chat: str, message_id: str, emoji: str) -> None:
        pass

    @override
    async def send_artifact(
        self,
        channel: str,
        chat: str,
        artifact: ReplyArtifact,
    ) -> bool:
        return True

    @override
    async def set_actions(
        self,
        channel: str,
        chat: str,
        message_id: str,
        actions: tuple[ActionButton, ...],
    ) -> None:
        self.edits.append((channel, chat, message_id, actions))


async def test_a_scheduled_turn_the_chat_stopped_posts_nothing() -> None:
    for ending, posted in (
        (None, ['half an ans']),
        ('timeout', ['half an ans']),
        ('cancelled', []),
    ):
        notes = Notes()
        runner = ScheduledTurnRunner(
            MagicMock(),
            lambda e=ending: Turns(e),
            lambda n=notes: n,
        )

        await runner.run('scout', 'support_bot', '4242', 'digest', None)

        assert notes.sent == posted


async def test_background_depth_reaches_the_tools_of_the_woken_turn() -> None:
    from app.contracts.runs import RunOrigin
    from app.features.agents.services import _turn_scope

    turns = MagicMock(spec=TurnServiceContract)
    turns.handle = AsyncMock()
    runner = ScheduledTurnRunner(MagicMock(), lambda: turns, lambda: None)
    origin = RunOrigin(agent='scout', actor='u', channel='tg', chat='42', depth=4)
    await runner.run('scout', 'tg', '42', 'background result', origin)
    request = turns.handle.call_args.args[0]
    scope = _turn_scope(request, 'scout', logger=MagicMock())
    assert scope.run_origin().depth == 4


async def test_runner_reports_whether_it_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.features.tools.schedules.runner as module
    from lib.redis import RedisContract, RedisLock
    from tests.helpers.logging import make_logger

    turns = AsyncMock(spec=TurnServiceContract)
    runner = ScheduledTurnRunner(MagicMock(), lambda: turns, lambda: None)
    assert await runner.run('scout', 'tg', '42', 'answer', None) is True
    unavailable = ScheduledTurnRunner(MagicMock(), lambda: None, lambda: None)
    assert await unavailable.run('scout', 'tg', '42', 'answer', None) is False
    monkeypatch.setattr(module, '_LOCK_WAIT_ATTEMPTS', 1)
    monkeypatch.setattr(module, '_LOCK_WAIT_INTERVAL', 0)
    monkeypatch.setattr(RedisLock, 'acquire', AsyncMock(return_value=False))
    runner.redis = lambda: MagicMock(spec=RedisContract)
    runner.logger = make_logger()
    turns.handle.reset_mock()
    assert await runner.run('scout', 'tg', '42', 'answer', None) is False
    turns.handle.assert_not_awaited()
