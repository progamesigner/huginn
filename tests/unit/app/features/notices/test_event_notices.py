from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.contracts.channels import MessageOptions, TurnEnding
from app.contracts.notices import Notice
from app.exts.telegram.delivery import plan_text
from app.features.messages.event_reply import RunStreamReply
from app.features.notices.events import notice_body, read_notice
from app.features.triggers.reply import TriggerReply


def test_notice_payload_is_structured_and_validation_precedes_append() -> None:
    body = notice_body(Notice(code='runner_handover'))
    assert body == {'code': 'runner_handover', 'params': {}}
    assert 'text' not in body
    with pytest.raises(ValueError, match='Unknown'):
        notice_body(Notice(code='unknown'))
    with pytest.raises(ValueError, match='parameters'):
        notice_body(Notice(code='run_failed'))
    with pytest.raises(ValueError, match='text'):
        read_notice({'code': 'legacy_notice', 'params': {}, 'text': 'old'})


def test_plain_notice_planning_preserves_external_text_without_markdown_interpretation() -> (
    None
):
    text = '[System] **raw** <b>literal</b> ' + '😀' * 3000
    plans = plan_text(text, MessageOptions(urgency='silent'), plain=True)
    assert ''.join(str(plan['payload']['text']) for plan in plans) == text
    assert all(plan['payload']['entities'] == [] for plan in plans)
    assert all(plan['payload']['disable_notification'] is True for plan in plans)
    assert all(
        len(str(plan['payload']['text']).encode('utf-16-le')) // 2 <= 4096
        for plan in plans
    )


async def test_http_notice_stays_structured_without_concatenating_it_into_other_adapters() -> (
    None
):
    notice = Notice(code='runner_handover')
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    reply = RunStreamReply(stream, uuid4(), 'http:web')
    await reply.on_notice(notice)
    frame = stream.append.call_args.args[2][0]
    assert frame.event == 'notice'
    assert frame.data == {'code': 'runner_handover', 'params': {}}
    trigger = TriggerReply()
    await trigger.on_notice(notice)
    assert trigger.fragments == []


async def test_http_notice_and_answer_remain_separate_frames() -> None:
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    reply = RunStreamReply(stream, uuid4(), 'http:web')
    await reply.on_notice(Notice(code='runner_handover'))
    await reply.on_text('Partial answer')
    await reply.on_notice(Notice(code='turn_timeout'))
    frames = [call.args[2][0] for call in stream.append.call_args_list]
    assert [frame.event for frame in frames] == ['notice', 'delta', 'notice']
    assert frames[1].data == {'text': 'Partial answer'}
    assert frames[0].data['code'] == 'runner_handover'
    assert frames[2].data['code'] == 'turn_timeout'


@pytest.mark.parametrize('ending', ['timeout', 'exhausted', 'cancelled'])
async def test_unfinished_http_output_stays_structured_without_notice_text(
    ending: TurnEnding,
) -> None:
    from app.features.agents.services import TurnHandler

    handler = object.__new__(TurnHandler)
    handler.store = MagicMock()
    handler.store.notice = AsyncMock()
    stream = MagicMock()
    stream.append = AsyncMock(return_value=1)
    reply = RunStreamReply(stream, uuid4(), 'http:web')
    request = MagicMock()
    await handler._ending(request, reply, ending)
    handler.store.notice.assert_awaited_once()
    stream.append.assert_not_awaited()
    await reply.finish()
    frame = stream.append.call_args.args[2][0]
    assert frame.event == ('cancelled' if ending == 'cancelled' else 'error')
    assert frame.data == {}
