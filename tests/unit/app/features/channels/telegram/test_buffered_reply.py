from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts.channels import InboundMessage
from app.features.channels.telegram.gateways import BufferedReply


async def test_bound_reply_queues_no_duplicate_and_stops_typing() -> None:
    outbox = AsyncMock()
    reply = BufferedReply(
        outbox,
        InboundMessage(
            channel='tg',
            chat='1',
            event='2',
            id='2',
            kind='message',
            text='hi',
        ),
    )
    await reply.start()
    outbox.typing.assert_not_awaited()
    await reply.on_routed('scout')
    await reply.on_text('answer')
    await reply.bind_events((uuid4(),))
    await reply.finish()
    outbox.service.assert_not_called()
    assert reply.typing is None


async def test_unbound_command_persists_notice_before_receipt() -> None:
    outbox = AsyncMock()
    service = AsyncMock()
    outbox.service = lambda: service
    event = uuid4()
    service.publish.return_value = event
    message = InboundMessage(
        channel='tg',
        chat='1',
        event='2',
        id='2',
        kind='message',
        text='/help',
    )
    reply = BufferedReply(outbox, message)
    await reply.on_text('Help')
    await reply.finish()
    service.publish.assert_awaited_once_with(
        'tg',
        '1',
        'Help',
        source=message,
        agent=None,
    )
    outbox.receipt.assert_not_called()


async def test_finish_does_not_wait_for_a_delayed_receipt() -> None:
    from app.contracts.channels import MessageDeliveryUncertainError

    outbox = AsyncMock()
    outbox.receipt.side_effect = MessageDeliveryUncertainError('later')
    reply = BufferedReply(
        outbox,
        InboundMessage(
            channel='tg',
            chat='1',
            event='2',
            id='2',
            kind='message',
            text='hi',
        ),
    )
    await reply.bind_events((uuid4(),))
    await reply.finish()
    outbox.receipt.assert_not_called()
    assert reply.finished


async def test_typing_pauses_for_input_and_resumes_on_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    outbox = AsyncMock()
    outbox.run_status.side_effect = ['waiting_for_input', 'running', 'succeeded']
    reply = BufferedReply(
        outbox,
        InboundMessage(
            channel='tg',
            chat='1',
            event='2',
            id='2',
            kind='message',
            text='hi',
        ),
    )
    await reply.on_run(uuid4())
    monkeypatch.setattr(
        'app.features.channels.telegram.gateways.asyncio.sleep',
        AsyncMock(),
    )
    await asyncio.wait_for(reply._typing(), 1)
    outbox.typing.assert_awaited_once_with('tg', '1', '')


async def test_extra_notice_failure_does_not_abandon_committed_answer() -> None:
    outbox = AsyncMock()
    service = AsyncMock()
    service.publish.side_effect = RuntimeError('notice failed')
    outbox.service = lambda: service
    reply = BufferedReply(
        outbox,
        InboundMessage(
            channel='tg',
            chat='1',
            event='2',
            id='2',
            kind='message',
            text='hi',
        ),
    )
    await reply.bind_events((uuid4(),))
    from app.contracts.notices import Notice

    await reply.on_notice(Notice(code='turn_cancelled'))
    await reply.finish()
    assert reply.finished


@pytest.mark.parametrize('interaction', [False, True])
@pytest.mark.parametrize('command', [None, '/cancel run'])
@pytest.mark.parametrize('fails', [False, True])
async def test_decision_acknowledgment_queues_actions_revision(
    command: str | None,
    fails: bool,
    interaction: bool,
) -> None:
    from app.contracts.channels import (
        DECISION_DONE,
        ActionButton,
        InboundCommand,
        MessageOptions,
    )
    from app.features.channels.telegram.gateways import OutboxGateway

    gateway = AsyncMock()
    outbox = AsyncMock()
    service = AsyncMock()
    if fails:
        service.mutate.side_effect = LookupError('Message mapping not found')
    outbox.service = lambda: service
    message = InboundMessage(
        channel='tg',
        chat='1',
        event='2',
        id='2',
        kind='callback',
        text='approve',
        decision_label='Approve',
        callback_query_id='cb',
        interaction_id=uuid4() if interaction else None,
        reply_to='7',
        command=InboundCommand(name='cancel', args='run') if command else None,
    )
    await OutboxGateway(gateway, outbox).acknowledge(message)
    gateway.answer_callback.assert_awaited_once_with('cb')
    if command is None and not interaction:
        service.mutate.assert_awaited_once_with(
            'tg',
            '1',
            '7',
            'revision',
            actions_only=True,
            options=MessageOptions(
                actions=(
                    ActionButton(
                        label='✓ Approve',
                        kind='decision',
                        value=DECISION_DONE,
                    ),
                ),
            ),
        )
    else:
        service.mutate.assert_not_awaited()


@pytest.mark.parametrize('bot', [None, 'secondary'])
async def test_unmapped_legacy_decision_uses_direct_marker(bot: str | None) -> None:
    from app.features.channels.telegram.gateways import OutboxGateway

    gateway = AsyncMock()
    outbox = AsyncMock()
    service = AsyncMock()
    service.mutate.side_effect = LookupError('Message mapping not found')
    outbox.service = lambda: service
    marker = AsyncMock()
    message = InboundMessage(
        channel='tg',
        chat='1',
        event='2',
        id='2',
        kind='callback',
        text='approve',
        decision_label='Approve',
        callback_query_id='cb',
        bot_channel=bot,
        reply_to='secondary:7' if bot else '7',
    )
    await OutboxGateway(gateway, outbox, legacy_decision=marker).acknowledge(message)
    marker.assert_awaited_once_with('1', '7', 'Approve')
    gateway.answer_callback.assert_awaited_once_with('cb')
    service.publish.assert_not_awaited()


@pytest.mark.parametrize(
    ('ending', 'text'),
    [
        ('timeout', 'I ran out of time before finishing this. Ask me to continue.'),
        ('exhausted', 'I used up every step I get for one reply. Ask me to continue.'),
        ('cancelled', 'Stopped as asked.'),
    ],
)
@pytest.mark.parametrize('answer', ['', 'Partial answer'])
async def test_unfinished_reply_leaves_the_notice_to_the_persistence_owner(
    ending: str,
    text: str,
    answer: str,
) -> None:
    from typing import cast

    from app.contracts.channels import TurnEnding

    outbox = AsyncMock()
    service = AsyncMock()
    service.publish.return_value = uuid4()
    outbox.service = lambda: service
    reply = BufferedReply(
        outbox,
        InboundMessage(
            channel='tg',
            chat='1',
            event='2',
            id='2',
            kind='message',
            text='hi',
        ),
    )
    await reply.on_text(answer)
    await reply.unfinished(cast(TurnEnding, ending))
    await reply.finish()
    assert [call.args[2] for call in service.publish.await_args_list] == (
        [answer] if answer else []
    )
    await reply.finish()
    assert service.publish.await_count == (1 if answer else 0)


async def test_completed_reply_has_no_interruption_notice() -> None:
    outbox = AsyncMock()
    service = AsyncMock()
    outbox.service = lambda: service
    reply = BufferedReply(
        outbox,
        InboundMessage(
            channel='tg',
            chat='1',
            event='2',
            id='2',
            kind='message',
            text='hi',
        ),
    )
    await reply.on_text('Done')
    await reply.unfinished('complete')
    await reply.finish()
    assert [call.args[2] for call in service.publish.await_args_list] == ['Done']
