from collections.abc import Sequence
from datetime import datetime

from app.contracts.notices import Notice

from .entities import Digest, Task, WaitingItem

DIGEST = 'waiting.digest'
_LINES = 20
_TEXT = 160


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
