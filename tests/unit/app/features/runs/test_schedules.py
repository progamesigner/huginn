import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.contracts.runs import RunOrigin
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


async def test_a_stored_rule_that_is_now_refused_does_not_stop_the_others() -> None:
    from uuid import UUID

    from app.contracts.runs import ScheduledTurnContract
    from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord

    at = datetime(2026, 12, 14, 1, tzinfo=UTC)
    refused, valid = (
        TriggerScheduleRecord(
            id=UUID(int=number),
            agent='scout',
            rrule=rrule,
            time_zone='UTC',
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
        for number, rrule in enumerate(
            ('FREQ=DAILY;INTERVAL=-1', 'FREQ=DAILY;BYHOUR=1;BYMINUTE=0'),
            start=1,
        )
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
        repository.return_value.due = AsyncMock(
            return_value=[(refused, 'tg', '42'), (valid, 'tg', '43')],
        )
        await service.dispatch()
        await asyncio.gather(*service._tasks)
    assert (refused.status, refused.next_run_at) == ('completed', None)
    assert (valid.status, valid.next_run_at) == ('active', at + timedelta(days=1))
    assert runner.run.await_count == 2
    await service.dispose()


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
    runner.run.assert_awaited_once_with(
        'scout',
        'tg',
        '42',
        'remind me',
        RunOrigin(
            agent='scout',
            actor='schedule',
            channel='tg',
            chat='42',
            trigger_schedule_id=record.id,
        ),
    )
    await service.dispose()


async def test_dispatch_locks_all_target_conversations_before_inserting_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import UUID

    from app.features.runs import schedules
    from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord

    at = datetime(2026, 12, 14, 1, tzinfo=UTC)
    records = [
        TriggerScheduleRecord(
            id=UUID(int=n),
            chat_id=UUID(int=n),
            agent='scout',
            rrule='FREQ=DAILY;COUNT=1',
            time_zone='UTC',
            dtstart_at=at,
            next_run_at=at,
            status='active',
            executor='host/codex/main',
            kind='turn',
            prompt='hello',
            timeout_s=60,
            max_attempts=1,
            run_count=0,
        )
        for n in [2, 1]
    ]
    clock = MagicMock()
    clock.now.return_value = at
    instance = ScheduleService(MagicMock(), MagicMock(), clock, MagicMock())
    trace = []

    async def bind(*args: object, **kwargs: object) -> None:
        trace.append(('bind', args[2]))

    async def create(*args: object, **kwargs: object) -> tuple[object, bool]:
        trace.append(('create', None))
        return MagicMock(), False

    binder = AsyncMock(side_effect=bind)
    monkeypatch.setattr(schedules, 'bind_conversation', binder, raising=False)

    async def chats(session: object, chat_ids: set[UUID]) -> None:
        trace.append(('chats', sorted(chat_ids)))

    monkeypatch.setattr(
        schedules,
        'lock_chats',
        AsyncMock(side_effect=chats),
        raising=False,
    )
    with (
        patch.object(schedules, 'ScheduleRepository') as repository,
        patch.object(schedules, 'RunRepository') as runs,
    ):
        repository.return_value.due = AsyncMock(
            return_value=[(r, 'tg', str(r.id)) for r in records],
        )
        runs.return_value.create = AsyncMock(side_effect=create)
        await instance.dispatch()
    assert trace == [
        ('chats', [UUID(int=1), UUID(int=2)]),
        ('bind', UUID(int=1)),
        ('bind', UUID(int=2)),
        ('create', None),
        ('create', None),
    ]


async def test_executor_compaction_finishes_outside_connections_before_dispatch_transaction() -> (
    None
):
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager

    active = []
    trace = []

    @asynccontextmanager
    async def connection() -> AsyncGenerator[object]:
        active.append(True)
        try:
            yield object()
        finally:
            active.pop()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[object]:
        trace.append('dispatch')
        assert trace == ['compact', 'dispatch']
        async with connection() as session:
            yield session

    async def prepare(
        channel: str,
        chat: str,
        agent: str,
        thread_key: str,
    ) -> None:
        assert (channel, chat, agent, thread_key) == ('tg', '42', 'scout', '')
        assert active == []
        trace.append('compact')

    database = MagicMock()
    database.session = connection
    database.transaction = transaction
    compactor = MagicMock()
    compactor.prepare = AsyncMock(side_effect=prepare)
    service = ScheduleService(
        database,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        compaction=lambda: compactor,
    )
    with patch('app.features.runs.schedules.ScheduleRepository') as repository:
        repository.return_value.compaction_targets = AsyncMock(
            return_value=[('tg', '42', 'scout', '')],
        )
        repository.return_value.due = AsyncMock(return_value=[])
        await service.dispatch()
    assert trace == ['compact', 'dispatch']


async def test_expired_executor_schedule_advances_without_compaction() -> None:
    from datetime import timedelta
    from uuid import UUID

    from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord

    now = datetime(2026, 12, 14, 1, tzinfo=UTC)
    old = now - timedelta(minutes=6)
    record = TriggerScheduleRecord(
        id=UUID(int=1),
        chat_id=UUID(int=2),
        agent='scout',
        rrule='FREQ=DAILY;COUNT=1',
        time_zone='UTC',
        dtstart_at=old,
        next_run_at=old,
        status='active',
        executor='host/codex/main',
        kind='turn',
        prompt='expired',
        run_count=0,
        max_runs=None,
    )
    clock, compactor = MagicMock(), MagicMock()
    clock.now.return_value = now
    compactor.prepare = AsyncMock()
    service = ScheduleService(
        MagicMock(),
        MagicMock(),
        clock,
        MagicMock(),
        compaction=lambda: compactor,
    )
    with (
        patch('app.features.runs.schedules.ScheduleRepository') as repository,
        patch('app.features.runs.schedules.RunRepository') as runs,
    ):
        repository.return_value.compaction_targets = AsyncMock(return_value=[])
        repository.return_value.due = AsyncMock(return_value=[(record, 'tg', '42')])
        runs.return_value.create = AsyncMock()
        await service.dispatch()
        runs.return_value.create.assert_not_awaited()
    compactor.prepare.assert_not_awaited()
    assert record.status == 'completed'
    assert record.next_run_at is None
    assert record.run_count == 0
