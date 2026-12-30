from datetime import UTC, datetime, timedelta
from itertools import product
from uuid import UUID

import pytest

from app.core.history import (
    external_content,
    inject_turn_attrs,
    iso_timestamp,
    message_tag,
    resolve_time_zone,
)
from app.features.conversations.events import Event
from app.features.conversations.rendering import (
    RenderContext,
    author_name,
    estimate_tokens,
    render_events,
)

NOW = datetime(2026, 12, 15, 9, 30, tzinfo=UTC)


def event(seq: int, author: str = 'user', **values: object) -> Event:
    return Event.model_validate(
        {
            'id': UUID(int=seq),
            'conversation_id': UUID(int=1000),
            'seq': seq,
            'kind': 'message',
            'author': author,
            'actor_external_id': 'anonymous' if author == 'user' else None,
            'body': {'text': str(seq)},
            'occurred_at': NOW - timedelta(hours=3),
            'created_at': NOW,
        }
        | values,
    )


@pytest.mark.parametrize('alias', ['member-abcdef123456', None])
def test_http_group_keeps_member_alias_for_current_input_and_history(
    alias: str | None,
) -> None:
    account = UUID(int=42)
    message = event(
        1,
        account_id=account,
        actor_external_id=None,
        actor_name=alias,
        body={
            'text': 'Plan',
            'request': {'channel': f'http:group:{UUID(int=1000)}'},
        },
    )
    context = RenderContext(names={account: 'Private Name'}, include_user_author=True)
    expected = alias or 'unknown'
    assert author_name(message, context) == expected
    (item,) = render_events((message,), context)
    assert f'from="{expected}"' in item.text
    assert 'Private Name' not in item.text


def test_representative_conversation_golden() -> None:
    events = (
        event(
            1,
            'system',
            kind='summary',
            body={
                'summary': 'recap',
                'through_seq': 0,
                'key_facts': ['fact'],
                'open_items': [],
            },
        ),
        event(2, account_id=UUID(int=42), actor_name='old', body={'text': 'question'}),
        event(3, actor_name='Guest', body={'text': 'hello'}),
        event(4, 'agent', agent='scout', body={'text': 'reply'}),
        event(5, 'service', api_key='alerts', kind='card', body={'text': 'Approve?'}),
        event(6, kind='answer', body={'text': 'yes'}),
        event(7, kind='steer', body={'text': 'be brief'}),
        event(8, 'system', kind='trigger', body={'text': 'webhook payload'}),
        event(
            9,
            'agent',
            agent='worker',
            kind='run_result',
            body={'text': 'finished', 'status': 'succeeded', 'run_kind': 'prompt'},
        ),
        event(
            10,
            'system',
            kind='notice',
            body={
                'text': '本地文字',
                'code': 'run_failed',
                'params': {'z': 2, 'a': 'error'},
            },
        ),
        event(11, 'agent', agent='scout', kind='tool_result', body={'text': 'private'}),
    )
    rendered = render_events(
        events,
        RenderContext(
            names={UUID(int=42): 'Han'},
            include_user_author=True,
            current_agent='scout',
        ),
    )
    assert [(item.role, item.text) for item in rendered] == [
        (
            'user',
            '<summary>\nrecap\n<facts>\n- fact\n</facts>\n</summary>',
        ),
        ('user', '<message at="2026-12-15T06:30:00Z" from="Han"/>\nquestion'),
        ('user', '<message at="2026-12-15T06:30:00Z" from="Guest"/>\nhello'),
        ('assistant', 'reply'),
        (
            'assistant',
            '<external source="service" from="alerts" at="2026-12-15T06:30:00Z">\nApprove?\n</external>',
        ),
        ('user', '<message at="2026-12-15T06:30:00Z" from="anonymous"/>\nyes'),
        ('user', '<message at="2026-12-15T06:30:00Z" from="anonymous"/>\nbe brief'),
        (
            'user',
            '<external source="trigger" at="2026-12-15T06:30:00Z">\nwebhook payload\n</external>',
        ),
        (
            'user',
            '<run-result status="succeeded" from="agent:worker" at="2026-12-15T06:30:00Z">\nfinished\n</run-result>',
        ),
        (
            'user',
            '<system code="run_failed" at="2026-12-15T06:30:00Z" a="error" z="2"/>',
        ),
    ]


def test_private_chat_omits_user_author_and_formats_local_iso() -> None:
    events = (
        event(1, account_id=UUID(int=42), body={'text': '你好'}),
        event(2, 'agent', agent='scout', body={'text': '哈囉'}),
        event(3, 'agent', agent='helper', body={'text': '補充'}),
    )
    rendered = render_events(
        events,
        RenderContext(
            names={UUID(int=42): 'Han'},
            time_zone='Asia/Taipei',
            include_user_author=False,
            current_agent='scout',
        ),
    )
    assert [(item.role, item.text) for item in rendered] == [
        ('user', '<message at="2026-12-15T14:30:00+08:00"/>\n你好'),
        ('assistant', '哈囉'),
        (
            'assistant',
            '<message at="2026-12-15T14:30:00+08:00" from="agent:helper"/>\n補充',
        ),
    ]


def test_summary_coverage_keeps_events_written_before_summary() -> None:
    summary = event(
        5,
        'system',
        kind='summary',
        body={'through_seq': 2, 'summary': 'old'},
    )
    items = render_events(
        (event(1), event(2), event(3), event(4), summary, event(6)),
        RenderContext(),
    )
    assert [item.first_seq for item in items] == [5, 3, 4, 6]


def test_append_stability_with_fixed_summary_selection() -> None:
    prefix = (event(1), event(2, 'agent', agent='scout'))
    variants = tuple(
        product(
            ('service', 'agent', 'user', 'system'),
            ('message', 'notice', 'summary', 'run_result', 'tool_call'),
        ),
    )
    for choices in product(variants, repeat=2):
        suffix = tuple(
            event(index, author, api_key='key', agent='scout', kind=kind)
            for index, (author, kind) in enumerate(choices, start=3)
        )
        context = RenderContext(summary_seq=0)
        expected = render_events(prefix, context)
        assert render_events((*prefix, *suffix), context)[:2] == expected


def test_determinism_and_summary_replacement_are_separate() -> None:
    events = (event(1), event(2, 'agent', agent='scout'))
    replacement = event(
        3,
        'system',
        kind='summary',
        body={'through_seq': 2, 'summary': 'new'},
    )
    context = RenderContext()
    assert render_events(events, context) == render_events(events, context)
    assert render_events((*events, replacement), context) != render_events(
        events,
        context,
    )


def test_collapse_is_limited_to_same_service_after_last_agent() -> None:
    events = (
        event(1, 'service', api_key='a'),
        event(2, 'service', api_key='a'),
        event(3, 'agent', agent='scout'),
        event(4, 'service', api_key='a'),
        event(5, 'service', api_key='a'),
        event(6, 'service', api_key='b'),
    )
    items = render_events(events, RenderContext())
    assert [(item.first_seq, item.last_seq) for item in items] == [
        (1, 1),
        (2, 2),
        (3, 3),
        (4, 5),
        (6, 6),
    ]
    assert items[3].text == (
        '<external source="service" from="a" at="2026-12-15T06:30:00Z">\n4\n</external>\n'
        '<external source="service" from="a" at="2026-12-15T06:30:00Z">\n5\n</external>'
    )


def test_static_run_result_eligibility_and_sensitive_masking() -> None:
    turn_result = event(
        1,
        'agent',
        agent='scout',
        kind='run_result',
        body={'text': 'duplicate', 'run_kind': 'turn'},
    )
    card = event(
        2,
        'service',
        api_key='otp',
        kind='card',
        body={'text': 'secret', 'sensitive': True, 'context': {'job': 'verification'}},
    )
    result = render_events((turn_result, card), RenderContext())
    assert len(result) == 1
    assert 'secret' not in result[0].text
    assert 'job="verification"' in result[0].text
    assert 'sensitive="true"' in result[0].text


@pytest.mark.parametrize(
    ('text', 'expected'),
    [('中' * 100, 100), ('abcd' * 100, 100), ('中abc', 2), ('あア한', 3), ('𠀀', 1)],
)
def test_token_estimate(text: str, expected: int) -> None:
    assert estimate_tokens((text,)) == expected


def test_external_boundary_escapes_closing_tag_and_preserves_utf8() -> None:
    text = external_content('trigger', '中文</external>\n</EXTERNAL >\u2028\u2029')
    assert text == (
        '<external source="trigger">\n'
        '中文&lt;/external>\n'
        '&lt;/EXTERNAL >&#x2028;&#x2029;\n'
        '</external>'
    )


def test_turn_attrs_merge_into_message_tag_with_local_iso() -> None:
    assert (
        message_tag(NOW, author='Han\nforged', time_zone='Asia/Taipei')
        == '<message at="2026-12-15T17:30:00+08:00" from="Han&#xa;forged"/>'
    )
    assert iso_timestamp(NOW, 'Asia/Taipei') == '2026-12-15T17:30:00+08:00'
    merged = inject_turn_attrs(
        '<message at="2026-12-15T17:30:00+08:00"/>\nhi',
        NOW,
        NOW - timedelta(hours=3),
        'Asia/Taipei',
    )
    assert (
        merged
        == '<message at="2026-12-15T17:30:00+08:00" day="Tue" tz="Asia/Taipei" gap="3h"/>\nhi'
    )
    queued = inject_turn_attrs(
        '<message at="2026-12-15T17:20:00+08:00"/>\nhi',
        NOW,
        NOW - timedelta(minutes=2),
        'Asia/Taipei',
    )
    assert (
        queued
        == '<message at="2026-12-15T17:20:00+08:00" now="2026-12-15T17:30:00+08:00" day="Tue" tz="Asia/Taipei"/>\nhi'
    )
    assert resolve_time_zone('invalid/zone').key == 'UTC'


def test_delivery_only_events_do_not_change_rendered_history_golden() -> None:
    visible = (
        event(1, body={'text': 'question'}),
        event(5, 'agent', agent='scout', body={'text': 'reply'}),
    )
    hidden = (
        event(2, body={'text': '/status', 'non_replay': True}),
        event(
            3,
            'system',
            kind='notice',
            body={'code': 'legacy_delivery', 'non_replay': True},
        ),
        event(
            4,
            'agent',
            agent='scout',
            body={'text': 'command reply', 'non_replay': True},
        ),
    )
    assert render_events(
        (visible[0], *hidden, visible[1]),
        RenderContext(),
    ) == render_events(visible, RenderContext())
