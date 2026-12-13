import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.features.runs.entities import RunScope, ScheduleSpec
from app.features.runs.exceptions import InvalidRunError
from app.features.runs.schedules import ScheduleService


@pytest.mark.parametrize(
    ('start', 'timezone', 'expected'),
    [
        (
            datetime(2026, 12, 14, 9, tzinfo=UTC).replace(tzinfo=None),
            'Asia/Taipei',
            datetime(2026, 12, 14, 1, tzinfo=UTC),
        ),
        (
            datetime(2026, 12, 14, 1, tzinfo=UTC),
            'Asia/Taipei',
            datetime(2026, 12, 14, 1, tzinfo=UTC),
        ),
        (None, 'Asia/Taipei', datetime(2026, 12, 14, 1, tzinfo=UTC)),
    ],
)
async def test_schedule_start_and_due_have_zero_seconds(
    start: datetime | None,
    timezone: str,
    expected: datetime,
) -> None:
    clock = MagicMock()
    clock.now.return_value = datetime(2026, 12, 14, 0, 59, 37, tzinfo=UTC)
    service = ScheduleService(MagicMock(), MagicMock(), clock, MagicMock())
    spec = ScheduleSpec(
        start=start,
        rrule='FREQ=DAILY;COUNT=1' if start else 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0',
        timezone=timezone,
        prompt='remind me',
    )
    with patch('app.features.runs.schedules.ScheduleRepository') as repository:
        repository.return_value.save = AsyncMock()
        await service.save(
            RunScope(creator='agent:scout', executors=None, channel='tg', chat='42'),
            spec,
        )
        args = repository.return_value.save.call_args.args
        assert args[2] == expected
        assert args[1].start.second == args[1].start.microsecond == 0


@pytest.mark.parametrize(
    ('start', 'timezone', 'message'),
    [
        (datetime(2026, 1, 1, tzinfo=UTC), 'UTC', 'future'),
        (
            datetime(2026, 3, 8, 2, 30, tzinfo=UTC).replace(tzinfo=None),
            'America/New_York',
            'does not exist',
        ),
    ],
)
async def test_one_time_schedule_rejects_past_and_dst_gap(
    start: datetime,
    timezone: str,
    message: str,
) -> None:
    clock = MagicMock()
    clock.now.return_value = datetime(2026, 1, 2, tzinfo=UTC)
    service = ScheduleService(MagicMock(), MagicMock(), clock, MagicMock())
    with pytest.raises(InvalidRunError, match=message):
        await service.save(
            RunScope(creator='agent:scout', executors=None, channel='tg', chat='42'),
            ScheduleSpec(
                start=start,
                rrule='FREQ=DAILY;COUNT=1',
                timezone=timezone,
                prompt='go',
            ),
        )


async def test_one_time_schedule_completes_after_one_dispatch() -> None:
    from uuid import UUID

    from app.contracts.runs import ScheduledTurnContract
    from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord

    at = datetime(2026, 12, 14, 1, tzinfo=UTC)
    record = TriggerScheduleRecord(
        id=UUID(int=1),
        agent='scout',
        rrule='FREQ=DAILY;COUNT=1',
        time_zone='Asia/Taipei',
        dtstart_at=at,
        next_run_at=at,
        status='active',
        executor=None,
        kind='turn',
        prompt='remind me',
        origin_scope=None,
        run_count=0,
        max_runs=None,
    )
    clock = MagicMock()
    clock.now.return_value = at
    runner = MagicMock(spec=ScheduledTurnContract)
    runner.run = AsyncMock()
    service = ScheduleService(
        MagicMock(),
        MagicMock(),
        clock,
        MagicMock(),
        turns=lambda: runner,
    )
    with patch('app.features.runs.schedules.ScheduleRepository') as repository:
        repository.return_value.due = AsyncMock(return_value=[(record, 'tg', '42')])
        await service.dispatch()
        await asyncio.gather(*service._tasks)
    assert record.status == 'completed'
    assert record.next_run_at is None
    assert record.run_count == 1
    runner.run.assert_awaited_once_with('scout', 'tg', '42', 'remind me', None)
    await service.dispose()
