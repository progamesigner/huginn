from datetime import UTC, datetime

import pytest

from app.core.recurrence import (
    cron_to_rrule,
    next_occurrence,
    normalize_rrule,
    resolve_rrule,
)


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
