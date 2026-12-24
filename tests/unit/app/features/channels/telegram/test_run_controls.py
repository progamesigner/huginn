from collections.abc import Mapping
from typing import override
from uuid import UUID

from pydantic import JsonValue

from app.contracts.channels import InboundAttachment, InboundCommand, InboundMessage
from app.contracts.runs import ANCHOR, RunControlContract
from app.features.channels.telegram.turns import TelegramTurnProcessor
from app.features.conversations.contracts import ConversationAnchorServiceContract
from app.features.conversations.entities import ConversationAnchor
from tests.helpers.logging import make_logger
from tests.unit.app.features.channels.telegram.test_turn_processor import (
    _LINKED,
    FakeGateway,
    FakeIdentities,
    FakeTranscription,
    FakeTurns,
    channel,
    commanded,
    inbound,
    registry,
)

_RUN = UUID('00000000-0000-7000-8000-0000000000aa')


class Runs(RunControlContract):
    def __init__(self, *, running: bool = True, task: bool = False) -> None:
        self.running = running
        self.task = task
        self.continued = list[tuple[str, str, UUID, str, UUID, str]]()
        self.cancelled = list[tuple[str, str, str, UUID | None]]()
        self.steered = list[tuple[str, str, UUID, str]]()
        self.accounts = list[UUID | None]()

    @override
    async def cancel(
        self,
        channel: str,
        chat: str,
        run: UUID | None = None,
        *,
        thread_key: str = '',
    ) -> int:
        self.cancelled.append((channel, chat, thread_key, run))
        return 1 if self.running else 0

    @override
    async def steer(
        self,
        channel: str,
        chat: str,
        run: UUID,
        text: str,
        account: UUID | None = None,
    ) -> bool:
        self.steered.append((channel, chat, run, text))
        self.accounts.append(account)
        return self.running

    @override
    async def follow_up(
        self,
        channel: str,
        chat: str,
        run: UUID,
        text: str,
        *,
        account: UUID,
        message_id: str,
    ) -> bool:
        self.continued.append((channel, chat, run, text, account, message_id))
        return self.task


class Anchors(ConversationAnchorServiceContract):
    def __init__(self, anchors: Mapping[str, ConversationAnchor]) -> None:
        self.anchors = dict(anchors)

    @override
    async def record(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
        kind: str,
        *,
        event_id: UUID | None = None,
        agent: str | None = None,
        context: Mapping[str, JsonValue] | None = None,
    ) -> UUID:
        raise NotImplementedError

    @override
    async def messages(
        self,
        channel: str,
        chat: str,
        kind: str,
        context: Mapping[str, JsonValue],
    ) -> tuple[str, ...]:
        return tuple(key for key, anchor in self.anchors.items() if anchor.kind == kind)

    @override
    async def lookup(
        self,
        channel: str,
        chat: str,
        external_message_id: str,
    ) -> ConversationAnchor | None:
        return self.anchors.get(external_message_id)


def _processor(
    gateway: FakeGateway,
    runs: Runs | None,
    identities: FakeIdentities | None = None,
) -> TelegramTurnProcessor:
    anchors = Anchors(
        {
            'p1': ConversationAnchor(id=_RUN, kind=ANCHOR, context={'run': str(_RUN)}),
            'r1': ConversationAnchor(id=_RUN, kind='run_result', context={'run': 'x'}),
        },
    )
    return TelegramTurnProcessor(
        turns=FakeTurns(),
        identities=identities or FakeIdentities(),
        gateway=lambda _: gateway,
        transcription=FakeTranscription(),
        commands=registry(),
        logger=make_logger(),
        anchors=lambda: anchors,
        runs=lambda: runs,
    )


def _reply(to: str, text: str = 'use the v2 API') -> InboundMessage:
    return inbound(9, text=text).model_copy(update={'reply_to': to})


async def test_cancel_stops_the_chats_runs_and_says_so() -> None:
    gateway, runs = FakeGateway(), Runs()

    assert await _processor(gateway, runs).control(channel(), commanded(1, 'cancel'))
    assert runs.cancelled == [('support_bot', '4242', '', None)]
    assert [item.code for item in gateway.replies[0].notices] == [
        'command.run_cancelled',
    ]

    idle = Runs(running=False)
    assert await _processor(gateway, idle).control(channel(), commanded(2, 'cancel'))
    assert [item.code for item in gateway.replies[1].notices] == [
        'command.nothing_running',
    ]


async def test_the_cancel_button_stops_only_the_run_it_was_posted_for() -> None:
    gateway, runs = FakeGateway(), Runs()
    pressed = commanded(1, 'cancel').model_copy(
        update={'command': InboundCommand(name='cancel', args=str(_RUN))},
    )

    assert await _processor(gateway, runs).control(channel(), pressed)
    assert runs.cancelled == [('support_bot', '4242', '', _RUN)]
    assert [item.code for item in gateway.replies[0].notices] == [
        'command.run_cancelled',
    ]


async def test_a_cancel_naming_no_run_stops_nothing() -> None:
    gateway, runs = FakeGateway(), Runs()
    typo = commanded(1, 'cancel').model_copy(
        update={'command': InboundCommand(name='cancel', args='the research')},
    )

    assert await _processor(gateway, runs).control(channel(), typo)
    assert runs.cancelled == []
    assert gateway.replies[0].notices[0].code == 'command.invalid_run_id'


async def test_a_reply_to_the_progress_message_steers_its_run() -> None:
    gateway, runs = FakeGateway(), Runs()
    identities = FakeIdentities(linked=frozenset({'77'}))

    assert await _processor(gateway, runs, identities).control(channel(), _reply('p1'))
    assert runs.steered == [('support_bot', '4242', _RUN, 'use the v2 API')]
    # NOTE: the steer remembers who in the chat gave it
    assert runs.accounts == [_LINKED]
    assert [item.code for item in gateway.replies[0].notices] == ['command.steered']


async def test_a_reply_to_an_ended_run_carries_its_task_on() -> None:
    gateway, runs = FakeGateway(), Runs(running=False, task=True)
    identities = FakeIdentities(linked=frozenset({'77'}))
    processor = _processor(gateway, runs, identities)

    assert await processor.control(channel(), _reply('p1'))
    assert runs.continued == [
        ('support_bot', '4242', _RUN, 'use the v2 API', _LINKED, _reply('p1').id),
    ]
    assert [item.code for item in gateway.replies[0].notices] == ['command.continued']


async def test_a_reply_that_no_run_can_take_starts_an_ordinary_turn() -> None:
    gateway, runs = FakeGateway(), Runs(running=False, task=True)
    identities = FakeIdentities(linked=frozenset({'77'}))
    photo = InboundAttachment(
        kind='image',
        mime='image/jpeg',
        reference='f',
        unique='u',
    )

    # NOTE: a run started from the chat takes no files, so the turn has to
    assert not await _processor(gateway, runs, identities).control(
        channel(),
        _reply('p1').model_copy(update={'attachments': (photo,)}),
    )
    assert not await _processor(gateway, runs).control(channel(), _reply('p1'))
    assert runs.continued == []
    assert not await _processor(gateway, Runs(running=False), identities).control(
        channel(),
        _reply('p1'),
    )
    assert gateway.replies == []


async def test_other_messages_wait_their_turn() -> None:
    gateway, runs = FakeGateway(), Runs()
    processor = _processor(gateway, runs)
    stray = inbound(3).model_copy(update={'command': InboundCommand(name='new')})

    for message in (inbound(1), _reply('r1'), _reply('unknown'), stray):
        assert not await processor.control(channel(), message)
    assert not await _processor(gateway, None).control(
        channel(),
        commanded(4, 'cancel'),
    )
    # NOTE: a run that has ended leaves the reply to start an ordinary turn
    assert not await _processor(gateway, Runs(running=False)).control(
        channel(),
        _reply('p1'),
    )
    assert runs.cancelled == runs.steered == []
    assert gateway.replies == []


async def test_a_reply_to_a_pushed_card_carries_its_text_and_context() -> None:
    gateway = FakeGateway()
    processor = _processor(gateway, None)
    anchors = Anchors(
        {
            'd1': ConversationAnchor(
                id=_RUN,
                kind='external_push',
                context={'job': 'journal'},
            ),
        },
    )
    processor.anchors = lambda: anchors
    replied = _reply('d1', '你覺得該怎麼處理').model_copy(
        update={'reply_text': '今晚的日記'},
    )

    request = await processor._request(channel(), gateway, (replied,))

    assert request.prompts[0].text == (
        '[Replied anchor (external_push): {"job": "journal"}]\n'
        '[Replied message: 今晚的日記]\n'
        '你覺得該怎麼處理'
    )
