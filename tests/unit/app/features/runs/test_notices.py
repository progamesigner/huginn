import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from app.contracts.channels import ChannelNotifierContract
from app.contracts.runs import RunOrigin, ScheduledTurnContract
from app.features.runs.entities import Run, RunStatus
from app.features.runs.services import RunService, _summary


@pytest.mark.parametrize('status', ['succeeded', 'failed'])
async def test_end_notice_starts_the_full_output_on_its_own_line(
    status: RunStatus,
) -> None:
    output = '答案' * 1200
    run = Run(
        id=UUID(int=1),
        kind='digest',
        executors=('local',),
        payload=None,
        timeout_s=60,
        status=status,
        max_attempts=1,
        not_before=datetime(2026, 1, 1, tzinfo=UTC),
        created_by='test',
        origin_channel='telegram',
        origin_chat='42',
        notify='finish',
        output={'text': output},
        error=output,
    )
    service = object.__new__(RunService)
    service.notifier = MagicMock(spec=ChannelNotifierContract)
    notes = MagicMock(spec=ChannelNotifierContract)
    notes.notify = AsyncMock()
    service.notifier = notes
    service.artifacts = AsyncMock(return_value=())
    service.logger = MagicMock()

    await service._tell(run)

    ending = f'finished:\n\n{output}' if status == 'succeeded' else f'failed: {output}'
    notes.notify.assert_awaited_once_with(
        'telegram',
        '42',
        f'Run digest {ending}',
    )


def test_summary_does_not_truncate_output() -> None:
    output = 'a' * 4000
    assert _summary({'summary': output}) == output


@pytest.mark.parametrize('accepted', [True, False])
async def test_background_result_wakes_agent_detached_or_falls_back(
    accepted: bool,
) -> None:
    origin = RunOrigin(agent='scout', actor='user', channel='telegram', chat='42')
    run = Run(
        id=UUID(int=1),
        kind='digest',
        executors=('local',),
        payload=None,
        timeout_s=60,
        status='succeeded',
        max_attempts=1,
        not_before=datetime(2026, 1, 1, tzinfo=UTC),
        created_by='agent:scout',
        origin_channel='telegram',
        origin_chat='42',
        origin_scope=origin,
        notify='finish',
        output='a' * 13000,
    )
    runner = MagicMock(spec=ScheduledTurnContract)
    runner.accepts.return_value = accepted
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def wake(*args: object) -> None:
        started.set()
        await blocked.wait()

    runner.run = AsyncMock(side_effect=wake)
    service = RunService(*(MagicMock() for _ in range(9)), turns=lambda: runner)
    notes = MagicMock(spec=ChannelNotifierContract)
    notes.notify = AsyncMock()
    service.notifier = notes
    service.artifacts = AsyncMock(return_value=())
    await asyncio.wait_for(service._tell(run), 1)
    if accepted:
        await asyncio.wait_for(started.wait(), 1)
        notes.notify.assert_not_awaited()
        args = runner.run.call_args.args
        assert args[:3] == ('scout', 'telegram', '42')
        assert str(run.id) in args[3]
        assert 'runs get' in args[3]
        assert 'a' * 12001 not in args[3]
        assert args[4].depth == 1
    else:
        notes.notify.assert_awaited_once()
        runner.run.assert_not_awaited()
    await service.dispose()
    assert not service._tasks


async def test_background_wake_stops_at_depth_limit() -> None:
    origin = RunOrigin(
        agent='scout', actor='user', channel='telegram', chat='42', depth=5
    )
    run = Run(
        id=UUID(int=1),
        kind='digest',
        executors=('local',),
        payload=None,
        timeout_s=60,
        status='succeeded',
        max_attempts=1,
        not_before=datetime(2026, 1, 1, tzinfo=UTC),
        created_by='agent:scout',
        origin_channel='telegram',
        origin_chat='42',
        origin_scope=origin,
        notify='finish',
    )
    runner = MagicMock(spec=ScheduledTurnContract)
    service = RunService(*(MagicMock() for _ in range(9)), turns=lambda: runner)
    notes = MagicMock(spec=ChannelNotifierContract)
    notes.notify = AsyncMock()
    service.notifier = notes
    service.artifacts = AsyncMock(return_value=())
    await service._tell(run)
    runner.run.assert_not_called()
    notes.notify.assert_awaited_once()
