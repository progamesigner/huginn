import re
from collections.abc import Iterator
from datetime import MAXYEAR, UTC, date, datetime, time
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cronsim import CronSim, CronSimError
from dateutil.parser import parse
from dateutil.rrule import rrule, rrulestr

_PROBE_DTSTART = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

_STEPS_PER_DAY = {'DAILY': 1, 'HOURLY': 24, 'MINUTELY': 1440}

_DAY_FILTERS = ('BYMONTH', 'BYMONTHDAY', 'BYYEARDAY', 'BYWEEKNO', 'BYEASTER', 'WKST')

_SEARCH_YEARS = 100

_MONTH_NAMES = {
    'JAN': 1,
    'FEB': 2,
    'MAR': 3,
    'APR': 4,
    'MAY': 5,
    'JUN': 6,
    'JUL': 7,
    'AUG': 8,
    'SEP': 9,
    'OCT': 10,
    'NOV': 11,
    'DEC': 12,
}

_DOW_NAMES = {
    'SUN': 0,
    'MON': 1,
    'TUE': 2,
    'WED': 3,
    'THU': 4,
    'FRI': 5,
    'SAT': 6,
}

_DOW_TOKENS = ('SU', 'MO', 'TU', 'WE', 'TH', 'FR', 'SA')


def _parse_atom(token: str, minimum: int, maximum: int, names: dict[str, int]) -> int:
    upper = token.upper()
    if upper in names:
        return names[upper]
    value = int(token)
    if value < minimum or value > maximum:
        raise ValueError(
            f'Cron value {token!r} is out of range {minimum}..{maximum}.',
        )
    return value


def _expand_field(
    field: str,
    minimum: int,
    maximum: int,
    *,
    names: dict[str, int] | None = None,
    wrap_max_to_min: bool = False,
) -> list[int]:
    lookup = names or {}
    values = set[int]()
    for part in field.split(','):
        base, sep, raw_step = part.partition('/')
        step = int(raw_step) if sep else 1
        if step <= 0:
            raise ValueError(f'Cron step must be positive: {field!r}.')
        if base == '*':
            start, end = minimum, maximum
        elif '-' in base:
            raw_start, raw_end = base.split('-', 1)
            start = _parse_atom(raw_start, minimum, maximum, lookup)
            end = _parse_atom(raw_end, minimum, maximum, lookup)
            if start > end:
                raise ValueError(f'Cron range start exceeds end: {field!r}.')
        else:
            start = _parse_atom(base, minimum, maximum, lookup)
            end = maximum if sep else start
        for current in range(start, end + 1, step):
            values.add(minimum if wrap_max_to_min and current == maximum else current)
    return sorted(values)


def _join_ints(values: list[int]) -> str:
    return ','.join(str(value) for value in values)


def _parse_single_rrule(rule: str, dtstart: datetime) -> rrule:
    parsed = rrulestr(rule, dtstart=dtstart)
    if isinstance(parsed, rrule):
        return parsed
    raise ValueError(f'Expected a single RRULE, got ruleset: {rule!r}.')


def _parts(rule: str) -> dict[str, str]:
    return {
        key: value
        for part in rule.split(';')
        if '=' in part
        for key, value in [part.split('=', 1)]
    }


def normalize_rrule(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.upper().startswith('RRULE:'):
        cleaned = cleaned[6:].strip()
    if not cleaned or '\n' in cleaned or '\r' in cleaned:
        raise ValueError(f'Invalid RRULE: {raw!r}.')
    upper = cleaned.upper()
    if 'DTSTART' in upper or 'EXDATE' in upper or 'RDATE' in upper:
        raise ValueError('Pass a single RRULE without DTSTART, EXDATE or RDATE.')
    parts = _parts(upper)
    if parts.get('FREQ') == 'SECONDLY':
        raise ValueError(
            'FREQ=SECONDLY is not allowed; minimum granularity is MINUTELY.',
        )
    if int(parts.get('INTERVAL', '1')) < 1:
        raise ValueError('INTERVAL must be at least 1.')
    _parse_single_rrule(upper, _PROBE_DTSTART)
    return upper


def cron_to_rrule(cron: str) -> str:
    fields = cron.strip().split()
    if len(fields) != 5:
        raise ValueError('Use five cron fields: minute hour day month weekday.')
    try:
        CronSim(cron, _PROBE_DTSTART)
    except (CronSimError, ValueError) as error:
        raise ValueError(f'Invalid cron expression {cron!r}: {error}') from error

    minute_f, hour_f, dom_f, month_f, dow_f = fields
    if dom_f != '*' and dow_f != '*':
        raise ValueError(
            'Cron with both day-of-month and weekday uses OR semantics; '
            'pass an explicit rrule or split into two schedules.',
        )

    if (
        minute_f == '*'
        and hour_f == '*'
        and dom_f == '*'
        and month_f == '*'
        and dow_f == '*'
    ):
        return normalize_rrule('FREQ=MINUTELY;BYSECOND=0')

    minutes = _expand_field(minute_f, 0, 59)

    if hour_f == '*' and dom_f == '*' and month_f == '*' and dow_f == '*':
        return normalize_rrule(f'FREQ=HOURLY;BYMINUTE={_join_ints(minutes)};BYSECOND=0')

    hours = _expand_field(hour_f, 0, 23)
    parts = list[str]()

    if month_f != '*':
        months = _expand_field(month_f, 1, 12, names=_MONTH_NAMES)
        parts.append('FREQ=YEARLY')
        parts.append(f'BYMONTH={_join_ints(months)}')
        if dom_f != '*':
            days = _expand_field(dom_f, 1, 31)
            parts.append(f'BYMONTHDAY={_join_ints(days)}')
        elif dow_f != '*':
            dows = _expand_field(dow_f, 0, 7, names=_DOW_NAMES, wrap_max_to_min=True)
            parts.append(f'BYDAY={",".join(_DOW_TOKENS[day] for day in dows)}')
    elif dom_f != '*':
        days = _expand_field(dom_f, 1, 31)
        parts.append('FREQ=MONTHLY')
        parts.append(f'BYMONTHDAY={_join_ints(days)}')
    elif dow_f != '*':
        dows = _expand_field(dow_f, 0, 7, names=_DOW_NAMES, wrap_max_to_min=True)
        parts.append('FREQ=WEEKLY')
        parts.append(f'BYDAY={",".join(_DOW_TOKENS[day] for day in dows)}')
    else:
        parts.append('FREQ=DAILY')

    parts.append(f'BYHOUR={_join_ints(hours)}')
    parts.append(f'BYMINUTE={_join_ints(minutes)}')
    parts.append('BYSECOND=0')
    return normalize_rrule(';'.join(parts))


def resolve_rrule(*, rrule: str | None = None, cron: str | None = None) -> str:
    if rrule and cron:
        raise ValueError('Specify either rrule or cron, not both.')
    if rrule:
        return normalize_rrule(rrule)
    if cron:
        return cron_to_rrule(cron)
    raise ValueError('Specify either rrule or cron.')


def coerce_rrule(expr: str) -> str:
    stripped = expr.strip()
    upper = stripped.upper()
    if upper.startswith(('FREQ=', 'RRULE:')):
        return normalize_rrule(stripped)
    return cron_to_rrule(stripped)


def _days(parts: dict[str, str], start: date) -> Iterator[date]:
    """The days from `start` on that the rule's day filters allow, for a century."""
    # NOTE: a rule finer than a month ignores the number in BYDAY=2MO
    weekdays = re.findall(
        '[A-Z]{2}',
        parts.get('BYDAY') or parts.get('BYWEEKDAY') or ','.join(_DOW_TOKENS),
    )
    filters = [f'{name}={parts[name]}' for name in _DAY_FILTERS if name in parts]
    # NOTE: with this interval dateutil stops after one year, however few days match
    rule = ';'.join(
        [f'FREQ=YEARLY;INTERVAL={MAXYEAR}', f'BYDAY={",".join(weekdays)}', *filters],
    )
    for year in range(start.year, min(start.year + _SEARCH_YEARS, MAXYEAR) + 1):
        for day in rrulestr(rule, dtstart=datetime(year, 1, 1, tzinfo=UTC)):
            if day.date() >= start:
                yield day.date()


def _by_day(
    parts: dict[str, str],
    anchor: datetime,
    after: datetime,
) -> Iterator[datetime]:
    """Occurrences after `after` of a rule finer than a week, read a day at a time."""
    steps = _STEPS_PER_DAY[parts['FREQ']]
    interval = int(parts.get('INTERVAL', '1'))
    until = parse(parts['UNTIL']) if 'UNTIL' in parts else None
    left = int(parts['COUNT']) if 'COUNT' in parts else None
    given = {
        name: sorted({int(value) for value in parts[name].split(',')})
        for name in ('BYHOUR', 'BYMINUTE', 'BYSECOND', 'BYSETPOS')
        if name in parts
    }

    @cache
    def times(first: int) -> list[time]:
        """The times of day when the day's first step is number `first`."""
        found = list[time]()
        for step in range(first, steps, interval):
            hour, minute = divmod(step * 1440 // steps, 60)
            hours = given.get('BYHOUR', [anchor.hour if steps == 1 else hour])
            minutes = given.get('BYMINUTE', [anchor.minute if steps < 1440 else minute])
            if steps > 1:
                hours = [value for value in hours if value == hour]
            if steps == 1440:
                minutes = [value for value in minutes if value == minute]
            block = [
                time(hour, minute, second)
                for hour in hours
                for minute in minutes
                for second in given.get('BYSECOND', [anchor.second])
            ]
            if 'BYSETPOS' in given:
                block = sorted(
                    {
                        block[place - 1 if place > 0 else place]
                        for place in given['BYSETPOS']
                        if abs(place) <= len(block)
                    },
                )
            found.extend(block)
        return found

    origin = (anchor.hour * 60 + anchor.minute) * steps // 1440
    start = max(anchor, after) if left is None else anchor
    for day in _days(parts, start.date()):
        first = (origin - (day - anchor.date()).days * steps) % interval
        if first >= steps:
            continue
        if left is not None and anchor.date() < day < after.date():
            left -= len(times(first))
            continue
        for moment in times(first):
            occurrence = datetime.combine(day, moment, anchor.tzinfo)
            if occurrence < anchor:
                continue
            if (until and occurrence > until) or (left is not None and left <= 0):
                return
            if left is not None:
                left -= 1
            if occurrence > after:
                yield occurrence


def _recurs(parts: dict[str, str], anchor: datetime) -> bool:
    """Whether a weekly or coarser rule ever matches, ignoring COUNT and UNTIL."""
    # NOTE: dateutil searches until year 9999; the calendar repeats every 400 years
    late = anchor.replace(year=9600 + anchor.year % 400, tzinfo=None)
    rule = ';'.join(
        f'{name}={value}'
        for name, value in parts.items()
        if name not in ('COUNT', 'UNTIL')
    )
    return next(iter(_parse_single_rrule(rule, late)), None) is not None


def next_occurrence(
    expr: str,
    timezone: str,
    after: datetime,
    *,
    dtstart: datetime | None = None,
) -> datetime | None:
    """Return the next UTC occurrence strictly after `after`, or None when exhausted."""
    normalized = coerce_rrule(expr)
    try:
        tz = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f'Invalid timezone: {timezone!r}') from error

    after_utc = after.astimezone(UTC)
    after_local = after_utc.astimezone(tz)
    anchor = (dtstart or after_utc).astimezone(tz).replace(microsecond=0)
    parsed = _parse_single_rrule(normalized, anchor)

    parts = _parts(normalized)
    if parts['FREQ'] in _STEPS_PER_DAY:
        occurrences = _by_day(parts, anchor, after_local)
    elif _recurs(parts, anchor):
        occurrences = parsed.xafter(after_local)
    else:
        return None
    for candidate in occurrences:
        # A fall-back DST fold can resolve a local wall-clock time back before after_utc.
        if candidate.astimezone(UTC) > after_utc:
            return candidate.astimezone(UTC)
    return None
