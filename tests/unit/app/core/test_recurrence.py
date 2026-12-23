import signal
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from random import Random
from zoneinfo import ZoneInfo

import pytest
from dateutil.rrule import rrulestr

from app.core.recurrence import (
    cron_to_rrule,
    next_occurrence,
    normalize_rrule,
    resolve_rrule,
)

_EVERY_MINUTE = 'FREQ=MINUTELY;BYSECOND=0'


@contextmanager
def _within(seconds: float) -> Generator[None]:
    """Interrupt a search that would otherwise block the test run too."""

    def stop(*_: object) -> None:
        raise TimeoutError(f'still searching after {seconds}s')

    previous = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize(
    ('cron', 'expected'),
    [
        ('* * * * *', 'FREQ=MINUTELY;BYSECOND=0'),
        ('*/15 * * * *', 'FREQ=HOURLY;BYMINUTE=0,15,30,45;BYSECOND=0'),
        ('0 * * * *', 'FREQ=HOURLY;BYMINUTE=0;BYSECOND=0'),
        (
            '0 */2 * * *',
            'FREQ=DAILY;BYHOUR=0,2,4,6,8,10,12,14,16,18,20,22;BYMINUTE=0;BYSECOND=0',
        ),
        ('0 9 * * *', 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0'),
        (
            '30 8 * * 1-5',
            'FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=30;BYSECOND=0',
        ),
        ('0 9 * * 0,7', 'FREQ=WEEKLY;BYDAY=SU;BYHOUR=9;BYMINUTE=0;BYSECOND=0'),
        ('0 9 1,15 * *', 'FREQ=MONTHLY;BYMONTHDAY=1,15;BYHOUR=9;BYMINUTE=0;BYSECOND=0'),
        (
            '0 9 1 JAN,JUL *',
            'FREQ=YEARLY;BYMONTH=1,7;BYMONTHDAY=1;BYHOUR=9;BYMINUTE=0;BYSECOND=0',
        ),
    ],
)
def test_cron_to_rrule_conversions(cron: str, expected: str) -> None:
    assert cron_to_rrule(cron) == expected


def test_cron_to_rrule_rejects_dom_and_dow_or_semantics() -> None:
    with pytest.raises(ValueError, match='OR semantics'):
        cron_to_rrule('0 9 15 * FRI')


def test_cron_to_rrule_rejects_malformed_expression() -> None:
    with pytest.raises(ValueError, match='five cron fields'):
        cron_to_rrule('0 9 * *')
    with pytest.raises(ValueError, match='Invalid cron expression'):
        cron_to_rrule('61 9 * * *')


def test_normalize_rrule_canonicalizes_and_guards() -> None:
    assert (
        normalize_rrule('rrule:freq=weekly;interval=2;byday=mo;byhour=9;byminute=0')
        == 'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO;BYHOUR=9;BYMINUTE=0'
    )
    with pytest.raises(ValueError, match='SECONDLY'):
        normalize_rrule('FREQ=SECONDLY;INTERVAL=10')
    with pytest.raises(ValueError, match='DTSTART'):
        normalize_rrule('DTSTART:20261209T090000Z\nRRULE:FREQ=DAILY')


def test_resolve_rrule_accepts_rrule_or_cron_exclusively() -> None:
    assert (
        resolve_rrule(cron='0 9 * * *') == 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0;BYSECOND=0'
    )
    assert (
        resolve_rrule(rrule='FREQ=WEEKLY;INTERVAL=2;BYDAY=MO')
        == 'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO'
    )
    with pytest.raises(ValueError, match='not both'):
        resolve_rrule(rrule='FREQ=DAILY', cron='0 9 * * *')
    with pytest.raises(ValueError, match='either rrule or cron'):
        resolve_rrule()


def test_cron_step_stays_wall_clock_aligned_regardless_of_dtstart() -> None:
    rule = cron_to_rrule('*/15 * * * *')
    dtstart = datetime(2026, 12, 9, 1, 7, tzinfo=UTC)
    following = next_occurrence(rule, 'UTC', dtstart, dtstart=dtstart)
    assert following == datetime(2026, 12, 9, 1, 15, tzinfo=UTC)


def test_next_occurrence_supports_biweekly_and_last_weekday_of_month() -> None:
    dtstart = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)  # Monday 09:00 Asia/Taipei
    biweekly = next_occurrence(
        'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO;BYHOUR=9;BYMINUTE=0;BYSECOND=0',
        'Asia/Taipei',
        dtstart,
        dtstart=dtstart,
    )
    assert biweekly == datetime(2026, 12, 21, 1, 0, tzinfo=UTC)

    # Jan 2027 ends on Sunday Jan 31, so last weekday is Friday Jan 29 17:00 Asia/Taipei (09:00 UTC)
    month_end = next_occurrence(
        'FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;BYHOUR=17;BYMINUTE=0;BYSECOND=0',
        'Asia/Taipei',
        datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
        dtstart=datetime(2027, 1, 1, 0, 0, tzinfo=UTC),
    )
    assert month_end == datetime(2027, 1, 29, 9, 0, tzinfo=UTC)


def test_next_occurrence_returns_none_when_count_exhausted() -> None:
    dtstart = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
    rule = 'FREQ=DAILY;COUNT=1;BYHOUR=9;BYMINUTE=0;BYSECOND=0'
    first = next_occurrence(rule, 'UTC', dtstart, dtstart=dtstart)
    assert first is not None
    assert first == datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
    assert next_occurrence(rule, 'UTC', first, dtstart=dtstart) is None


def test_next_occurrence_skips_dst_repeated_hour() -> None:
    first = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    following = next_occurrence(
        'FREQ=DAILY;BYHOUR=1;BYMINUTE=30;BYSECOND=0',
        'America/New_York',
        first,
    )
    assert following == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)


@pytest.mark.parametrize('interval', ['0', '-1'])
def test_an_interval_below_one_is_rejected(interval: str) -> None:
    with pytest.raises(ValueError, match='INTERVAL'):
        normalize_rrule(f'FREQ=DAILY;INTERVAL={interval}')


@pytest.mark.parametrize(
    'rule',
    [
        'FREQ=MINUTELY;BYHOUR=9;BYMONTH=2;BYMONTHDAY=30',
        'FREQ=MINUTELY;BYSETPOS=2',
        'FREQ=HOURLY;BYHOUR=25',
        'FREQ=DAILY;INTERVAL=7;BYDAY=MO',
        'FREQ=WEEKLY;BYDAY=MO;BYSETPOS=2',
        'FREQ=MONTHLY;BYDAY=FR;BYSETPOS=6',
        'FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30',
    ],
)
def test_a_rule_that_never_matches_ends_its_search(rule: str) -> None:
    tuesday = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
    with _within(1):
        assert next_occurrence(rule, 'UTC', tuesday, dtstart=tuesday) is None


@pytest.mark.parametrize('limit', ['', ';COUNT=9000000', ';UNTIL=20991231T000000Z'])
def test_an_old_schedule_is_as_quick_as_a_new_one(limit: str) -> None:
    after = datetime(2026, 12, 23, 8, 0, 30, tzinfo=UTC)
    with _within(1):
        following = next_occurrence(
            _EVERY_MINUTE + limit,
            'Asia/Taipei',
            after,
            dtstart=after - timedelta(days=3650),
        )
    assert following == datetime(2026, 12, 23, 8, 1, tzinfo=UTC)


def test_a_count_ends_where_it_did_when_every_occurrence_was_walked() -> None:
    dtstart = datetime(2026, 12, 1, 10, 3, tzinfo=UTC)
    rule = 'FREQ=MINUTELY;INTERVAL=7;BYDAY=TU,TH;COUNT=600'
    last = list(rrulestr(rule, dtstart=dtstart))[-1]
    before = last - timedelta(minutes=1)
    assert next_occurrence(rule, 'UTC', before, dtstart=dtstart) == last
    assert next_occurrence(rule, 'UTC', last, dtstart=dtstart) is None


def _random_rule(random: Random) -> str:
    parts = [
        f'FREQ={random.choice(["MINUTELY", "HOURLY", "DAILY", "WEEKLY", "MONTHLY"])}',
        f'INTERVAL={random.choice([1, 1, 2, 3, 5, 11, 45])}',
    ]
    for name, low, high in (
        ('BYSECOND', 0, 59),
        ('BYMINUTE', 0, 59),
        ('BYHOUR', 0, 23),
        ('BYMONTHDAY', 1, 28),
        ('BYMONTH', 1, 12),
    ):
        if random.random() < 0.3:
            values = random.sample(range(low, high + 1), random.randint(1, 6))
            parts.append(f'{name}={",".join(map(str, values))}')
    if random.random() < 0.3:
        parts.append(f'BYDAY={",".join(random.sample(["MO", "WE", "FR", "SU"], 2))}')
    if random.random() < 0.2:
        parts.append(f'BYSETPOS={random.choice([1, -1])}')
    if random.random() < 0.2:
        parts.append(f'COUNT={random.randint(1, 3000)}')
    return ';'.join(parts)


def test_random_rules_match_a_walk_from_their_start() -> None:
    random = Random(20261223)
    compared = 0
    while compared < 300:
        rule = _random_rule(random)
        zone = random.choice(['UTC', 'Asia/Taipei', 'America/New_York'])
        dtstart = datetime(2026, 9, 1, tzinfo=UTC) + timedelta(
            minutes=random.randrange(60 * 24 * 60),
        )
        after = dtstart + timedelta(seconds=random.randrange(60 * 24 * 3600))
        try:
            with _within(0.5):
                expected = next(
                    (
                        found.astimezone(UTC)
                        for found in rrulestr(
                            normalize_rrule(rule),
                            dtstart=dtstart.astimezone(ZoneInfo(zone)),
                        )
                        if found > after.astimezone(ZoneInfo(zone))
                        and found.astimezone(UTC) > after
                    ),
                    None,
                )
        except TimeoutError, ValueError:
            continue
        found = next_occurrence(rule, zone, after, dtstart=dtstart)
        assert found == expected, (rule, zone, dtstart, after)
        compared += 1
