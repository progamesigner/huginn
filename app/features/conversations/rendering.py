import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from typing import Literal
from unicodedata import name as unicode_name
from uuid import UUID

from app.core.history import external_content, header, inline_label, utc_timestamp
from lib.llm import Message, TextSegment

from .events import Event
from .projection import service_text


@dataclass(frozen=True)
class RenderContext:
    names: Mapping[UUID, str] = field(default_factory=dict)
    # None selects the latest effective summary; zero fixes selection to no summary.
    summary_seq: int | None = None
    time_zones: Mapping[UUID, str | None] = field(default_factory=dict)
    after_seq: int = 0
    apply_summary: bool = True
    resume: ResumeIdentity | None = None


@dataclass(frozen=True)
class RenderedItem:
    first_seq: int
    last_seq: int
    occurred_at: datetime
    role: Literal['user', 'assistant']
    text: str

    def message(self) -> Message:
        return Message(role=self.role, segments=(TextSegment(text=self.text),))


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def author_name(event: Event, context: RenderContext) -> str:
    if event.author == 'user':
        return (
            (
                context.names.get(event.account_id, '')
                if event.account_id is not None
                else ''
            )
            or event.actor_name
            or event.actor_external_id
            or 'unknown'
        )
    if event.author == 'agent':
        return f'agent:{event.agent}'
    if event.author == 'service':
        return f'service:{event.api_key}'
    return 'system'


def _body(event: Event) -> tuple[Literal['user', 'assistant'], str] | None:
    body = event.body if isinstance(event.body, dict) else {}
    raw = body.get('text', '')
    text = raw if isinstance(raw, str) else ''
    if event.kind == 'summary':
        covered = body.get('covered')
        coverage = (
            f'{inline_label(str(covered["start"]))} to {inline_label(str(covered["end"]))}'
            if isinstance(covered, dict)
            and covered.get('start') not in (None, '', 'unknown')
            and covered.get('end') not in (None, '', 'unknown')
            else 'unknown'
        )
        return 'user', (
            f'Summary of the conversation so far:\nCovered: {coverage}\n'
            f'{body.get("summary", "")}\nKey facts: {_json(body.get("key_facts", []))}\n'
            f'Open items: {_json(body.get("open_items", []))}'
        )
    if event.kind == 'notice':
        code = body.get('code', 'legacy_notice')
        params = body.get('params', {})
        pairs = (
            ''.join(
                f' {inline_label(key)}={_json(value)}'
                for key, value in sorted(params.items())
            )
            if isinstance(params, dict)
            else ''
        )
        return 'user', f'[system: {inline_label(str(code))}{pairs}]'
    if event.kind == 'run_result':
        if body.get('run_kind') == 'turn':
            return None
        return 'user', f'[run_result status={_json(body.get("status"))}]\n{text}'
    if event.kind == 'trigger':
        value = body.get('source')
        source = value if isinstance(value, str) else ''
        match source:
            case 'trigger' | 'webhook' | 'callback' | 'service' | 'page':
                return 'user', external_content(source, text)
            case _:
                return 'user', external_content('trigger', text)
    if event.kind in ('message', 'answer', 'steer') and event.author == 'user':
        if body.get('media_kind', 'text') not in ('text', 'audio', 'image'):
            return None
        return ('user', text) if text else None
    if event.author == 'service' and event.kind in ('message', 'card'):
        return 'assistant', external_content(
            'service',
            service_text(event.api_key, body),
        )
    if event.author == 'agent' and event.kind == 'message':
        return ('assistant', text) if text else None
    return None


@dataclass(frozen=True)
class ResumeIdentity:
    agent: str
    executor: str
    external_session_id: str


def _own_output(event: Event, identity: ResumeIdentity) -> bool:
    if (
        event.author != 'agent'
        or event.agent != identity.agent
        or event.kind not in ('message', 'tool_call', 'tool_result')
        or not isinstance(event.body, dict)
    ):
        return False
    provenance = event.body.get('answering')
    if not isinstance(provenance, dict):
        return False
    return (
        provenance.get('executor') == identity.executor
        and provenance.get('external_session_id') == identity.external_session_id
        and isinstance(provenance.get('run_id'), str)
        and bool(provenance.get('run_id'))
        and isinstance(attempt := provenance.get('attempt'), int)
        and attempt > 0
    )


def select_summary(
    events: Sequence[Event],
    summary_seq: int | None = None,
) -> Event | None:
    summaries = [
        event
        for event in events
        if event.kind == 'summary'
        and isinstance(event.body, dict)
        and isinstance(through := event.body.get('through_seq'), int)
        and 0 <= through < event.seq
        and (summary_seq is None or event.seq == summary_seq)
    ]
    return max(summaries, key=lambda event: event.seq, default=None)


def render_events(
    events: Sequence[Event],
    context: RenderContext,
) -> tuple[RenderedItem, ...]:
    events = tuple(
        event
        for event in events
        if not (isinstance(event.body, dict) and event.body.get('non_replay') is True)
    )
    ordered = sorted(events, key=lambda event: event.seq)
    summary = (
        select_summary(ordered, context.summary_seq) if context.apply_summary else None
    )
    coverage = (
        summary.body.get('through_seq')
        if summary and isinstance(summary.body, dict)
        else 0
    )
    through = coverage if isinstance(coverage, int) else 0
    selected = [
        event
        for event in ordered
        if not context.apply_summary
        or (event.seq > through and event.kind != 'summary')
    ]
    if (summary is not None and through > context.after_seq) or (
        summary is not None and context.after_seq == 0
    ):
        selected.insert(0, summary)
    last_agent = max(
        (
            event.seq
            for event in ordered
            if event.author == 'agent' and event.kind == 'message'
        ),
        default=0,
    )
    result = list[RenderedItem]()
    group = list[Event]()

    def flush() -> None:
        if not group:
            return
        first = group[0]
        body = _body(first)
        if body is None:
            group.clear()
            return
        role, text = body
        if len(group) > 1:
            text = '\n'.join(
                f'- [{utc_timestamp(item.occurred_at)}] {_json(item_body[1])}'
                for item in group
                if (item_body := _body(item)) is not None
            )
        result.append(
            RenderedItem(
                first.seq,
                group[-1].seq,
                group[-1].occurred_at,
                role,
                f'{header(first.occurred_at, author_name(first, context))}\n{text}',
            ),
        )
        group.clear()

    for event in selected:
        if event.kind != 'summary' and (
            event.seq <= context.after_seq
            or (context.resume is not None and _own_output(event, context.resume))
        ):
            flush()
            continue
        merge = (
            event.seq > last_agent
            and event.author == 'service'
            and event.kind == 'message'
            and isinstance(event.body, dict)
            and event.body.get('media_kind', 'text') == 'text'
            and not event.body.get('attachments')
            and not event.body.get('sensitive')
        )
        previous = group[-1] if group else None
        if not merge or (
            previous is not None
            and (
                previous.author != 'service'
                or previous.kind != 'message'
                or previous.api_key != event.api_key
                or previous.seq <= last_agent
                or event.seq != previous.seq + 1
            )
        ):
            flush()
        if _body(event) is None:
            flush()
            continue
        group.append(event)
        if not merge:
            flush()
    flush()
    return tuple(result)


_CJK_PREFIXES = (
    'CJK ',
    'IDEOGRAPHIC ',
    'KANGXI ',
    'HANGUL ',
    'HIRAGANA ',
    'KATAKANA ',
    'HENTAIGANA ',
    'KATAKANA-HIRAGANA ',
    'HALFWIDTH KATAKANA ',
    'HALFWIDTH HANGUL ',
    'COMBINING KATAKANA-HIRAGANA ',
)


@cache
def _is_cjk(character: str) -> bool:
    return unicode_name(character, '').startswith(_CJK_PREFIXES)


def estimate_tokens(texts: Sequence[str]) -> int:
    quarters = 0
    for text in texts:
        if text.isascii():
            quarters += len(text)
            continue
        quarters += len(text)
        for character, count in Counter(text).items():
            if not character.isascii() and _is_cjk(character):
                quarters += 3 * count
    return (quarters + 3) // 4
