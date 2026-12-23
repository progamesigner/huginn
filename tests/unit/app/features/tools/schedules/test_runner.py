import asyncio
from collections.abc import Awaitable, Callable
from typing import override
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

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
        *,
        event_id: UUID | None = None,
        thread_key: str = '',
    ) -> SentMessage | None:
        assert options is not None
        assert options.urgency == 'normal'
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
        *,
        thread_key: str = '',
    ) -> bool:
        return True

    @override
    async def edit(
        self,
        channel: str,
        chat: str,
        message_id: str,
        text: str,
        options: MessageOptions,
        *,
        event_id: UUID | None = None,
    ) -> None:
        raise NotImplementedError

    @override
    async def delete(
        self,
        channel: str,
        chat: str,
        message_id: str,
        *,
        event_id: UUID | None = None,
    ) -> None:
        raise NotImplementedError

    @override
    async def set_actions(
        self,
        channel: str,
        chat: str,
        message_id: str,
        actions: tuple[ActionButton, ...],
        *,
        event_id: UUID | None = None,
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


@pytest.mark.parametrize('failure', [RuntimeError('failed'), asyncio.CancelledError()])
async def test_completed_turn_stays_completed_when_final_delivery_fails(
    failure: BaseException,
) -> None:
    turns = AsyncMock(spec=TurnServiceContract)

    async def answer(request: TurnRequest, reply: ChannelReplyContract) -> None:
        await reply.on_text('completed')

    turns.handle.side_effect = answer
    notes = AsyncMock(spec=ChannelNotifierContract)
    notes.notify.side_effect = failure
    logger = MagicMock()
    runner = ScheduledTurnRunner(
        MagicMock(),
        lambda: turns,
        lambda: notes,
        logger=logger,
    )
    assert await runner.run('scout', 'support_bot', '42', 'answer', None) is True
    turns.handle.assert_awaited_once()
    logger.exception.assert_called_once()


@pytest.mark.parametrize('accepted', [False, True])
async def test_runner_uses_chat_exclusive_only_for_supported_channel(
    accepted: bool,
) -> None:
    from app.contracts.channels import ChatExclusiveContract

    exclusive = MagicMock(spec=ChatExclusiveContract)
    exclusive.accepts.return_value = accepted

    async def work(
        channel: str,
        chat: str,
        callback: Callable[[], Awaitable[None]],
        *,
        thread_key: str = '',
    ) -> bool:
        await callback()
        return True

    exclusive.run = AsyncMock(side_effect=work)
    turns = AsyncMock(spec=TurnServiceContract)
    runner = ScheduledTurnRunner(
        MagicMock(),
        lambda: turns,
        lambda: None,
        exclusive=lambda: exclusive,
    )
    assert await runner.run('scout', 'support_bot', '42', 'answer', None) is True
    turns.handle.assert_awaited_once()
    if accepted:
        exclusive.run.assert_awaited_once()
    else:
        exclusive.run.assert_not_called()


async def test_busy_mailbox_owner_does_not_fall_back_to_bare_lock() -> None:
    from app.contracts.channels import ChatExclusiveContract

    exclusive = MagicMock(spec=ChatExclusiveContract)
    exclusive.accepts.return_value = True
    exclusive.run = AsyncMock(return_value=False)
    turns = AsyncMock(spec=TurnServiceContract)
    runner = ScheduledTurnRunner(
        MagicMock(),
        lambda: turns,
        lambda: None,
        exclusive=lambda: exclusive,
    )
    assert await runner.run('scout', 'support_bot', '42', 'answer', None) is False
    turns.handle.assert_not_awaited()


async def test_a_scheduled_turn_keeps_the_denials_it_was_created_under() -> None:
    from app.contracts.runs import RunOrigin
    from app.features.agents.services import _turn_scope

    turns = MagicMock(spec=TurnServiceContract)
    turns.handle = AsyncMock()
    runner = ScheduledTurnRunner(MagicMock(), lambda: turns, lambda: None)
    origin = RunOrigin(
        agent='scout',
        actor='u',
        channel='tg',
        chat='42',
        denied_tools=('mcp__mail__send',),
    )

    await runner.run('scout', 'tg', '42', 'digest', origin)

    request = turns.handle.call_args.args[0]
    assert request.denied_tools == {'mcp__mail__send'}
    scope = _turn_scope(request, 'scout', logger=MagicMock())
    assert scope.run_origin().denied_tools == ('mcp__mail__send',)


async def test_a_continued_answer_is_not_typed_by_the_person() -> None:
    from uuid import uuid4

    from app.contracts.runs import RunOrigin

    turns = MagicMock(spec=TurnServiceContract)
    turns.handle = AsyncMock()
    runner = ScheduledTurnRunner(MagicMock(), lambda: turns, lambda: None)
    origin = RunOrigin(
        agent='scout',
        actor='u',
        channel='tg',
        chat='42',
        interaction_id=uuid4(),
    )

    await runner.run('scout', 'tg', '42', '[Answer to "Q": OK]', origin)

    assert turns.handle.call_args.args[0].prompts[0].origin == 'interaction'


@pytest.mark.parametrize('interaction', [False, True])
async def test_a_later_turn_keeps_everyone_who_took_part(interaction: bool) -> None:
    from uuid import uuid4

    from app.contracts.runs import RunOrigin
    from app.features.agents.services import _turn_scope

    turns = MagicMock(spec=TurnServiceContract)
    turns.handle = AsyncMock()
    runner = ScheduledTurnRunner(MagicMock(), lambda: turns, lambda: None)
    first, second = str(uuid4()), str(uuid4())
    origin = RunOrigin(
        agent='scout',
        actor='u',
        channel='tg',
        chat='42',
        participants=(first, second),
        interaction_id=uuid4() if interaction else None,
    )

    await runner.run('scout', 'tg', '42', 'digest', origin)

    scope = _turn_scope(turns.handle.call_args.args[0], 'scout', logger=MagicMock())
    assert set(scope.participants) == {first, second}
