"""What a person and a model read about tasks."""

import json
from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.features.notices.events import (
    notice_body,
    public_notice_body,
    read_notice,
    render_notice_body,
)
from app.features.tasks.briefs import task_brief
from app.features.tasks.config import TasksConfig
from app.features.tasks.entities import Task, WaitingItem
from app.features.tasks.notices import overview_notice, waiting_notice

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def make_task(number: int = 1, **fields: object) -> Task:
    return Task.model_validate(
        {
            'id': UUID(int=number),
            'channel': 'tg',
            'chat': '42',
            'thread_key': '',
            'account_id': None,
            'agent': 'scout',
            'title': f'Parcel {number}',
            'goal': 'Know when it arrives',
            'done_when': 'Delivered',
            'status': 'active',
            'completion': 'auto',
            'summary': '',
            'until_at': NOW,
            'closed_at': None,
            'created_at': NOW,
            'updated_at': NOW,
            'state': 'waiting',
            'next_check_at': None,
            **fields,
        },
    )


def _item(text: str) -> WaitingItem:
    return WaitingItem(reason='question', text=text, expires_at=NOW, agent='scout')


@pytest.mark.parametrize(
    ('locale', 'line'),
    [
        ('en', '• Question, until '),
        ('ja', '• 回答待ち'),
        ('ko', '• 답변 대기'),
        ('zh-CN', '• 待回答'),
        ('zh-TW', '• 待回答'),
    ],
)
def test_each_waiting_thing_is_one_line_in_the_readers_language(
    locale: str,
    line: str,
) -> None:
    notice = waiting_notice('waiting.heading', [_item('Which\n\ndoor? ' + 'x' * 500)])
    body = notice_body(notice)
    assert read_notice(json.loads(json.dumps(body))) == notice
    assert public_notice_body(body) == body
    _, shown = render_notice_body(body, locale, 'Asia/Taipei').split('\n')
    assert shown.startswith(line)
    assert '08:00' in shown
    assert 'Which door? x' in shown
    assert len(shown) < 250


def test_a_long_list_says_how_much_it_leaves_out() -> None:
    notice = waiting_notice('waiting.heading', [_item(str(n)) for n in range(23)])
    assert len(notice.lines) == 21
    assert render_notice_body(notice_body(notice), 'en').endswith('And 3 more.')


def test_tasks_under_way_follow_what_waits_and_none_is_listed_twice() -> None:
    ending, going = make_task(1), make_task(2, summary='In customs')
    item = WaitingItem(
        reason='expiring',
        text=ending.title,
        expires_at=NOW,
        agent='scout',
        task=ending,
    )
    notice = overview_notice([item], [going, ending])
    assert [line.code for line in notice.lines] == [
        'waiting.expiring',
        'waiting.underway',
        'waiting.task',
    ]
    assert notice.lines[-1].params['text'] == 'Parcel 2 · In customs'
    assert overview_notice([], []).code == 'waiting.empty'


def test_a_notice_of_one_line_keeps_its_public_shape() -> None:
    body = notice_body(waiting_notice('waiting.empty', []))
    assert body == {'code': 'waiting.empty', 'params': {}}
    assert public_notice_body(body) == body


def test_a_brief_tells_a_check_from_work_and_from_a_closed_task() -> None:
    assert task_brief(None, [], check=False) is None
    check = task_brief(make_task(), [], check=True)
    work = task_brief(make_task(), [], check=False)
    closed = make_task(status='done', closed_at=NOW, state='done')
    late = task_brief(closed, [], check=True)
    assert check is not None
    assert 'end without any text' in check
    assert work is not None
    assert 'end without any text' not in work
    assert late is not None
    assert 'already closed' in late
    assert 'end without any text' not in late


def test_a_brief_lists_the_other_open_tasks_up_to_a_limit() -> None:
    brief = task_brief(None, [make_task(n) for n in range(1, 31)], check=False)
    assert brief is not None
    assert brief.count('"title"') == 20
    assert 'goal' not in brief


@pytest.mark.parametrize('digest', ['8:00', '24:00', '08:60', 800, '08:00:00'])
def test_a_digest_time_that_is_no_time_of_day_is_refused(digest: object) -> None:
    with pytest.raises(ValidationError):
        TasksConfig.model_validate({'digest': digest})


def test_no_digest_is_sent_unless_it_is_configured() -> None:
    assert TasksConfig().digest is None
    assert TasksConfig.model_validate({'digest': '08:00'}).digest == '08:00'
