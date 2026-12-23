import json
from typing import override
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from app.contracts.channels import (
    ActionButton,
    ChannelNotifierContract,
    ContentBlock,
    MessageOptions,
    ReplyArtifact,
    SentMessage,
)
from app.core.rendering import (
    build_telegram_reply_markup,
    pack_buttons,
    render_block_markdown,
    render_block_telegram_html,
)
from app.exts.telegram.endpoints import _inbound
from app.features.agents.entities import TurnScope
from app.features.tools.interactions.tool import (
    ReactTool,
    ReplySegmentTool,
)
from lib.observability import Logger


class _StubNotifier(ChannelNotifierContract):
    def __init__(self) -> None:
        self.sent = list[tuple[str, str, str, MessageOptions | None]]()
        self.reactions = list[tuple[str, str, str, str]]()
        self.files = list[tuple[str, str, ReplyArtifact]]()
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
        self.sent.append((channel, chat, text, options))
        return SentMessage(external_id='999')

    @override
    async def react(
        self,
        channel: str,
        chat: str,
        message_id: str,
        emoji: str,
    ) -> None:
        self.reactions.append((channel, chat, message_id, emoji))

    @override
    async def send_artifact(
        self,
        channel: str,
        chat: str,
        artifact: ReplyArtifact,
        *,
        thread_key: str = '',
    ) -> bool:
        self.files.append((channel, chat, artifact))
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


def test_pack_buttons_puts_decisions_first_and_wraps_long_labels() -> None:
    actions = (
        ActionButton(label='Open PR', kind='link', value='https://example.com/pr/1'),
        ActionButton(label='Approve', kind='decision', value='approve:1'),
        ActionButton(label='Reject', kind='decision', value='reject:1'),
        ActionButton(
            label='Request changes with detailed feedback',
            kind='decision',
            value='changes:1',
        ),
        ActionButton(label='Copy SHA', kind='copy', value='abc123'),
    )
    rows = pack_buttons(actions, max_per_row=3)
    assert [[b.label for b in row] for row in rows] == [
        ['Approve', 'Reject'],
        ['Request changes with detailed feedback'],
        ['Open PR', 'Copy SHA'],
    ]


def test_telegram_html_renders_blocks_and_markup() -> None:
    blocks = (
        ContentBlock(kind='collapsible', title='Logs', body='line <1>\nline 2'),
        ContentBlock(kind='spoiler', body='secret-token'),
        ContentBlock(kind='callout', tone='warning', title='Heads up', body='Check CI'),
        ContentBlock(kind='kv_list', items=(('Branch', 'main'), ('Status', 'green'))),
    )
    html = '\n\n'.join(render_block_telegram_html(block) for block in blocks)
    assert (
        '<blockquote expandable><b>Logs</b>\nline &lt;1&gt;\nline 2</blockquote>'
        in html
    )
    assert '<tg-spoiler>secret-token</tg-spoiler>' in html
    assert '⚠️ <b>Heads up</b>\nCheck CI' in html
    assert '<b>Branch:</b> main' in html

    markup = build_telegram_reply_markup(
        (
            ActionButton(label='Approve', kind='decision', value='ok:1'),
            ActionButton(label='Diff', kind='link', value='https://example.com/diff'),
            ActionButton(label='Copy', kind='copy', value='git pull'),
        ),
    )
    assert markup == {
        'inline_keyboard': [
            [{'text': 'Approve', 'callback_data': 'ok:1'}],
            [
                {'text': 'Diff', 'url': 'https://example.com/diff'},
                {'text': 'Copy', 'copy_text': {'text': 'git pull'}},
            ],
        ],
    }


def test_block_markdown_uses_fallback_when_present() -> None:
    block = ContentBlock(
        kind='custom',
        title='Widget',
        body='raw',
        fallback_markdown='Custom fallback text',
    )
    assert render_block_markdown(block) == 'Custom fallback text'


def test_telegram_inbound_parses_reply_to_message() -> None:
    payload = json.dumps(
        {
            'update_id': 10,
            'message': {
                'message_id': 55,
                'date': 1700000000,
                'chat': {'id': 42, 'type': 'private'},
                'from': {'id': 7, 'is_bot': False, 'first_name': 'Han'},
                'text': 'Merge it',
                'reply_to_message': {
                    'message_id': 50,
                    'date': 1699999900,
                    'chat': {'id': 42, 'type': 'private'},
                    'text': 'PR #12 ready for review',
                },
            },
        },
    ).encode()
    inbound = _inbound('primary', payload, logger=MagicMock(spec=Logger))
    assert inbound is not None
    assert inbound.reply_to == '50'
    assert inbound.reply_text == 'PR #12 ready for review'


async def test_reply_segment_and_react_tools_forward_to_notifier() -> None:
    notifier = _StubNotifier()
    scope = TurnScope(
        actor='u',
        agent='assistant',
        channel='primary',
        chat='42',
        message_id='77',
    )
    segment_tool = ReplySegmentTool(notifier, scope)
    react_tool = ReactTool(notifier, scope)

    raw = await segment_tool.invoke(
        json.dumps(
            {
                'text': 'Deploying now',
                'urgency': 'silent',
                'blocks': [{'kind': 'spoiler', 'body': 'otp'}],
                'actions': [
                    {'label': 'Logs', 'kind': 'link', 'value': 'https://example.com'},
                ],
            },
        ),
    )
    assert isinstance(raw, str)
    assert json.loads(raw)['sent']
    assert json.loads(raw)['external_message_id'] == '999'
    assert 'Do not repeat' in json.loads(raw)['instruction']
    assert len(notifier.sent) == 1
    assert notifier.sent[0][3] is not None
    assert notifier.sent[0][3].urgency == 'silent'
    assert len(notifier.sent[0][3].blocks) == 1

    assert await react_tool.invoke(json.dumps({'emoji': '👍'})) == 'reacted'
    assert notifier.reactions == [('primary', '42', '77', '👍')]

    reacted = await react_tool.invoke(json.dumps({'emoji': '👍', 'message_id': '55'}))
    assert reacted == 'reacted'
    assert notifier.reactions[-1] == ('primary', '42', '55', '👍')


async def test_react_without_a_target_does_not_send_a_reaction() -> None:
    notifier = _StubNotifier()
    scope = TurnScope(actor='u', agent='assistant', channel='primary', chat='42')
    tool = ReactTool(notifier, scope)

    result = await tool.invoke(json.dumps({'emoji': '👍'}))

    assert isinstance(result, str)
    assert 'Could not add reaction' in result
    assert not notifier.reactions


@pytest.mark.parametrize('value', ['', 'a' * 65, '好' * 22, 'yes'])
async def test_reply_segment_rejects_decision_buttons(value: str) -> None:
    from pydantic import ValidationError

    notifier = _StubNotifier()
    tool = ReplySegmentTool(
        notifier,
        TurnScope(actor='u', agent='assistant', channel='primary', chat='42'),
    )
    with pytest.raises(ValidationError, match='present_options'):
        await tool.invoke(
            json.dumps(
                {
                    'text': 'Choose',
                    'actions': [{'label': 'Yes', 'kind': 'decision', 'value': value}],
                },
            ),
        )
    assert notifier.sent == []
