from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from app.contracts.channels import ActionButton, MessageOptions
from app.contracts.notices import Notice
from app.features.runs.entities import TURN, Run, job_title

from .entities import Digest, Task, WaitingItem

DIGEST = 'waiting.digest'
_LINES = 20
_TEXT = 160
_LABEL = 40


def _clip(text: str) -> str:
    line = ' '.join(text.split()) or '…'
    return line if len(line) <= _TEXT else f'{line[: _TEXT - 1]}…'


def _lines(rows: Sequence[tuple[str, str, datetime]]) -> tuple[Notice, ...]:
    """One line for each code, text and time, up to a number a person still reads."""
    lines = [
        Notice(
            code=code,
            params={'text': _clip(text), 'expires_at': expires_at.isoformat()},
        )
        for code, text, expires_at in rows[:_LINES]
    ]
    if len(rows) > _LINES:
        lines.append(Notice(code='waiting.more', params={'count': len(rows) - _LINES}))
    return tuple(lines)


def waiting_notice(code: str, items: Sequence[WaitingItem]) -> Notice:
    """The items under a heading, each on one line in the reader's language."""
    rows = [(f'waiting.{item.reason}', item.text, item.expires_at) for item in items]
    return Notice(code=code, lines=_lines(rows))


@dataclass(frozen=True)
class Stop:
    """What a stop ended."""

    runs: tuple[Run, ...] = ()
    tasks: tuple[str, ...] = ()
    paused: tuple[tuple[UUID, str], ...] = ()
    others: bool = False
    dropped: dict[UUID, int] = field(default_factory=dict)


def _button(sign: str, text: str, value: str) -> ActionButton:
    label = f'{sign} {_clip(text)}'
    return ActionButton(
        label=label if len(label) <= _LABEL else f'{label[: _LABEL - 1]}…',
        kind='decision',
        value=value,
    )


def stop_notice(
    stop: Stop,
    active: Sequence[Task],
) -> tuple[Notice, MessageOptions]:
    """What ended, what may be done already, and a button for each way on."""
    # NOTE: the turn that waits for a runner and the runner's run are one job to a person
    started = [run for run in stop.runs if run.id not in stop.dropped]
    jobs = [run for run in started if run.kind != TURN or run.runtime != 'runner']
    count = len(jobs) or min(len(started), 1)
    lines = [
        *(
            [
                Notice(code='command.run_cancelled')
                if count == 1
                else Notice(code='command.runs_cancelled', params={'count': count}),
            ]
            if count
            else []
        ),
        *(
            Notice(code='stop.task', params={'title': _clip(title)})
            for title in stop.tasks[:_LINES]
        ),
        *(
            Notice(code='stop.paused', params={'job': job_title(prompt)})
            for _, prompt in stop.paused[:_LINES]
        ),
    ]
    if any(run.runtime == 'runner' and run.finished_at is None for run in stop.runs):
        lines.append(Notice(code='stop.remote'))
    if stop.dropped:
        lines.append(
            Notice(code='stop.dropped', params={'count': sum(stop.dropped.values())}),
        )
    if stop.others:
        lines.append(Notice(code='stop.others'))
    if not lines and not active:
        lines.append(Notice(code='command.nothing_running'))
    if active:
        lines.append(Notice(code='stop.active'))
        lines.extend(
            _lines([('waiting.task', task.title, task.until_at) for task in active]),
        )
    head, *rest = lines
    return head.model_copy(update={'lines': tuple(rest)}), MessageOptions(
        urgency='silent',
        actions=(
            *(
                _button('▶', job_title(prompt), f'/resume {id}')
                for id, prompt in stop.paused[:_LINES]
            ),
            *(_button('✕', task.title, f'/cancel {task.id}') for task in active),
        ),
    )


def digest_notice(digest: Digest) -> Notice:
    if digest.at is None:
        return Notice(code='command.digest_off')
    return Notice(
        code='command.digest_on',
        params={'at': digest.at, 'time_zone': digest.time_zone},
    )


def overview_notice(items: Sequence[WaitingItem], tasks: Sequence[Task]) -> Notice:
    """What waits for the person, and then the tasks that go on without them."""
    notice = waiting_notice('waiting.heading' if items else 'waiting.empty', items)
    listed = {item.task.id for item in items if item.task is not None}
    rows = [
        ('waiting.task', f'{task.title} · {task.summary}'.rstrip(' ·'), task.until_at)
        for task in tasks
        if task.id not in listed
    ]
    if not rows:
        return notice
    under_way = Notice(code='waiting.underway')
    return notice.model_copy(
        update={'lines': (*notice.lines, under_way, *_lines(rows))},
    )
