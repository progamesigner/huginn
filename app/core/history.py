import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal
from unicodedata import category
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_WEEKDAYS = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
_GAP_THRESHOLD_SECONDS = 600
_NOW_DIFF_THRESHOLD_SECONDS = 60
_OPEN_TAG_RE = re.compile(r'^<([a-z][a-z0-9-]*)([^>]*?)(/?)>')
_AT_ATTR_RE = re.compile(r'\bat="([^"]+)"')

type ExternalSource = Literal[
    'trigger',
    'webhook',
    'callback',
    'service',
    'page',
    'step',
    'hook',
]


def resolve_time_zone(
    account_time_zone: str | None,
    default_time_zone: str | None = None,
) -> ZoneInfo:
    for value in (account_time_zone, default_time_zone):
        if value is not None:
            try:
                return ZoneInfo(value)
            except ZoneInfoNotFoundError, ValueError:
                pass
    return ZoneInfo('UTC')


def utc_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def iso_timestamp(
    value: datetime,
    time_zone: str | ZoneInfo | None = None,
) -> str:
    zone = (
        time_zone if isinstance(time_zone, ZoneInfo) else resolve_time_zone(time_zone)
    )
    local = value.astimezone(zone)
    formatted = local.isoformat(timespec='seconds')
    if zone.key == 'UTC':
        return formatted.replace('+00:00', 'Z')
    return formatted


def inline_label(text: str) -> str:
    escaped = json.dumps(text, ensure_ascii=False)[1:-1]
    return ''.join(
        json.dumps(character, ensure_ascii=True)[1:-1]
        if category(character) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp')
        else character
        for character in escaped
    )


def xml_attr(value: object) -> str:
    if isinstance(value, bool):
        raw = 'true' if value else 'false'
    else:
        raw = str(value)
    parts = list[str]()
    for character in raw:
        if character == '&':
            parts.append('&amp;')
        elif character == '"':
            parts.append('&quot;')
        elif character == '<':
            parts.append('&lt;')
        elif character == '>':
            parts.append('&gt;')
        elif category(character) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp'):
            parts.append(f'&#x{ord(character):x};')
        else:
            parts.append(character)
    return ''.join(parts)


def _attr_name(name: str) -> str:
    cleaned = ''.join(
        character
        if character.isalnum() or character in ('_', '-', '.')
        else f'_u{ord(character):x}_'
        for character in name
    )
    if not cleaned or not (cleaned[0].isalpha() or cleaned[0] == '_'):
        return f'_{cleaned}'
    return cleaned


def xml_body(tag: str, text: str) -> str:
    escaped = re.sub(
        rf'</(?={re.escape(tag)}(?:[\s>/]|$))',
        '&lt;/',
        text,
        flags=re.IGNORECASE,
    )
    return escaped.replace('\u2028', '&#x2028;').replace('\u2029', '&#x2029;')


def format_attrs(attrs: Mapping[str, object]) -> str:
    parts = list[str]()
    for key, value in attrs.items():
        if value is None or value == '':
            continue
        parts.append(f' {_attr_name(key)}="{xml_attr(value)}"')
    return ''.join(parts)


def open_tag(
    name: str,
    attrs: Mapping[str, object] | None = None,
    *,
    self_closing: bool = False,
) -> str:
    formatted = format_attrs(attrs) if attrs else ''
    return f'<{name}{formatted}/>' if self_closing else f'<{name}{formatted}>'


def xml_block(
    name: str,
    attrs: Mapping[str, object],
    body: str,
) -> str:
    if not body:
        return open_tag(name, attrs, self_closing=True)
    return f'{open_tag(name, attrs)}\n{xml_body(name, body)}\n</{name}>'


def message_tag(
    occurred_at: datetime,
    *,
    author: str | None = None,
    time_zone: str | ZoneInfo | None = None,
) -> str:
    attrs = dict[str, object](at=iso_timestamp(occurred_at, time_zone))
    if author:
        attrs['from'] = author
    return open_tag('message', attrs, self_closing=True)


def message_block(
    occurred_at: datetime,
    body: str,
    *,
    author: str | None = None,
    time_zone: str | ZoneInfo | None = None,
) -> str:
    tag = message_tag(occurred_at, author=author, time_zone=time_zone)
    return f'{tag}\n{body}' if body else tag


def external_content(
    source: ExternalSource,
    text: str,
    *,
    occurred_at: datetime | None = None,
    author: str | None = None,
    job: str | None = None,
    sensitive: bool = False,
    time_zone: str | ZoneInfo | None = None,
) -> str:
    """Wrap untrusted external content in an <external> tag with closing-tag escaping."""
    attrs = dict[str, object](source=source)
    if author:
        attrs['from'] = author
    if job:
        attrs['job'] = job
    if occurred_at is not None:
        attrs['at'] = iso_timestamp(occurred_at, time_zone)
    if sensitive:
        attrs['sensitive'] = True
    return xml_block('external', attrs, '' if sensitive else text)


def system_notice(
    code: str,
    params: Mapping[str, object] | None = None,
    *,
    occurred_at: datetime,
    time_zone: str | ZoneInfo | None = None,
) -> str:
    attrs = dict[str, object](
        code=code,
        at=iso_timestamp(occurred_at, time_zone),
    )
    if isinstance(params, Mapping):
        for key, value in sorted(params.items()):
            attrs[str(key)] = value
    return open_tag('system', attrs, self_closing=True)


def run_result_block(
    status: object,
    body: str,
    *,
    occurred_at: datetime,
    author: str | None = None,
    time_zone: str | ZoneInfo | None = None,
) -> str:
    attrs = dict[str, object](status=status)
    if author:
        attrs['from'] = author
    attrs['at'] = iso_timestamp(occurred_at, time_zone)
    return xml_block('run-result', attrs, body)


def summary_block(
    summary: str,
    *,
    start: str | None = None,
    end: str | None = None,
    key_facts: Sequence[object] = (),
    open_items: Sequence[object] = (),
    time_zone: str | ZoneInfo | None = None,
) -> str:
    def _normalize(raw: str | None) -> str | None:
        if not raw or raw == 'unknown':
            return None
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return raw
        return iso_timestamp(parsed, time_zone) if parsed.tzinfo is not None else raw

    attrs = dict[str, object]()
    if (norm_start := _normalize(start)) is not None:
        attrs['from'] = norm_start
    if (norm_end := _normalize(end)) is not None:
        attrs['to'] = norm_end
    parts = [xml_body('summary', summary)] if summary else []
    if key_facts:
        facts = '\n'.join(f'- {xml_body("facts", str(item))}' for item in key_facts)
        parts.append(f'<facts>\n{facts}\n</facts>')
    if open_items:
        items = '\n'.join(f'- {xml_body("open", str(item))}' for item in open_items)
        parts.append(f'<open>\n{items}\n</open>')
    body = '\n'.join(parts)
    if not body:
        return open_tag('summary', attrs, self_closing=True)
    return f'{open_tag("summary", attrs)}\n{body}\n</summary>'


def turn_attrs(
    now: datetime,
    previous: datetime | None,
    time_zone: str | ZoneInfo | None,
    *,
    occurred_at: datetime | None = None,
) -> dict[str, str]:
    zone = (
        time_zone if isinstance(time_zone, ZoneInfo) else resolve_time_zone(time_zone)
    )
    utc_now = now.astimezone(UTC)
    local_now = utc_now.astimezone(zone)
    attrs = dict[str, str]()
    if occurred_at is None or (
        abs((utc_now - occurred_at.astimezone(UTC)).total_seconds())
        >= _NOW_DIFF_THRESHOLD_SECONDS
    ):
        attrs['now'] = iso_timestamp(utc_now, zone)
    attrs['day'] = _WEEKDAYS[local_now.weekday()]
    attrs['tz'] = zone.key
    if previous is not None:
        seconds = max(0, int((utc_now - previous.astimezone(UTC)).total_seconds()))
        if seconds >= _GAP_THRESHOLD_SECONDS:
            for size, unit in ((86400, 'd'), (3600, 'h'), (60, 'm')):
                if seconds >= size:
                    attrs['gap'] = f'{seconds // size}{unit}'
                    break
    return attrs


def inject_turn_attrs(
    text: str,
    now: datetime,
    previous: datetime | None,
    time_zone: str | ZoneInfo | None,
    *,
    occurred_at: datetime | None = None,
) -> str:
    match = _OPEN_TAG_RE.match(text)
    if match is None:
        attrs = {'at': iso_timestamp(now, time_zone)}
        attrs.update(turn_attrs(now, previous, time_zone, occurred_at=now))
        return (
            f'{text}\n{open_tag("now", attrs, self_closing=True)}'
            if text
            else open_tag('now', attrs, self_closing=True)
        )
    resolved_occurred = occurred_at
    if resolved_occurred is None:
        at_match = _AT_ATTR_RE.search(match.group(2))
        if at_match is not None:
            try:
                parsed = datetime.fromisoformat(at_match.group(1))
                if parsed.tzinfo is not None:
                    resolved_occurred = parsed
            except ValueError:
                pass
    extra = format_attrs(
        turn_attrs(now, previous, time_zone, occurred_at=resolved_occurred),
    )
    return f'<{match.group(1)}{match.group(2)}{extra}{match.group(3)}>{text[match.end() :]}'
