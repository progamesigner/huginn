import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

from app.contracts.channels import ChannelNotifierContract, MessageOptions
from app.contracts.notices import Notice
from app.contracts.runs import RunOrigin, ScheduledTurnContract
from app.features.runs.entities import ADMIN, Run, RunStatus
from app.features.runs.services import RunService, _summary


async def test_runner_notification_uses_the_same_structured_notice_for_delivery() -> (
    None
):
    run = MagicMock(spec=Run)
    run.origin_channel, run.origin_chat = 'telegram', '42'
    service = object.__new__(RunService)
    service.running = AsyncMock(return_value=run)
    service._notice = AsyncMock(return_value=UUID(int=1))
    service.notifier = MagicMock(spec=ChannelNotifierContract)
    service.notifier.notify = AsyncMock()
    await service.notify('token', '**raw**')
    service._notice.assert_awaited_once_with(
        run,
        Notice(code='run_notification', params={'text': '**raw**'}),
    )
    service.notifier.notify.assert_awaited_once_with(
        'telegram',
        '42',
        '[System] **raw**',
        event_id=UUID(int=1),
    )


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

    ending = f'finished:\n\n{output}' if status == 'succeeded' else 'failed.'
    notes.notify.assert_awaited_once_with(
        'telegram',
        '42',
        f'[System] Run digest {ending}',
        options=MessageOptions(urgency='normal'),
        event_id=None,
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
        agent='scout',
        actor='user',
        channel='telegram',
        chat='42',
        depth=5,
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


@pytest.mark.parametrize('kind', ['turn', 'digest'])
async def test_progress_only_announces_a_still_current_slow_turn(kind: str) -> None:
    from app.features.runs.entities import Attempt, RunDetail

    now = datetime(2026, 1, 1, tzinfo=UTC)
    run = Run(
        id=UUID(int=1),
        kind=kind,
        executors=('local',),
        payload=None,
        timeout_s=60,
        status='running',
        attempt=1,
        max_attempts=2,
        not_before=now,
        created_by='agent:scout',
        origin_channel='telegram',
        origin_chat='42',
        origin_scope=RunOrigin(
            agent='scout',
            actor='user',
            channel='telegram',
            chat='42',
        ),
    )
    attempt = Attempt(
        id=UUID(int=2),
        run_id=run.id,
        number=1,
        runner='runner',
        executor='local',
        status='running',
        lease_until=now,
        deadline=now,
        started_at=now,
    )
    notes = MagicMock(spec=ChannelNotifierContract)
    notes.notify = AsyncMock(return_value=None)
    service = RunService(
        *(MagicMock() for _ in range(9)),
        announce_after=0,
        anchors=lambda: MagicMock(),
    )
    service.notifier = notes
    service.get = AsyncMock(return_value=RunDetail(run=run, attempts=(), unapplied=()))
    service._announce_later(run, attempt)
    assert not notes.notify.called
    await asyncio.gather(*service._tasks)
    if kind == 'turn':
        assert (
            notes.notify.call_args.args[2]
            == '[System] Still working on local. Reply to steer.'
        )
        service.get.assert_awaited_once_with(
            ADMIN,
            run.id,
        )
    else:
        notes.notify.assert_not_awaited()
    for changed in ({'status': 'succeeded'}, {'attempt': 2}):
        notes.notify.reset_mock()
        service.get.return_value = RunDetail(
            run=run.model_copy(update=changed),
            attempts=(),
            unapplied=(),
        )
        service._announce_later(run, attempt)
        await asyncio.gather(*service._tasks)
        notes.notify.assert_not_awaited()


async def test_ending_queues_one_revision_per_persisted_notice() -> None:
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager

    run = Run(
        id=UUID(int=1),
        kind='turn',
        executors=('local',),
        payload=None,
        timeout_s=60,
        status='succeeded',
        max_attempts=1,
        not_before=datetime(2026, 1, 1, tzinfo=UTC),
        created_by='test',
        origin_channel='telegram',
        origin_chat='42',
        conversation_id=UUID(int=2),
        runtime='runner',
    )
    session = MagicMock()

    @asynccontextmanager
    async def transaction() -> AsyncGenerator[MagicMock]:
        yield session

    database = MagicMock()
    database.transaction = transaction
    service = RunService(database, *(MagicMock() for _ in range(8)))
    service.notifier = AsyncMock(spec=ChannelNotifierContract)
    service._show = AsyncMock()
    events = MagicMock()
    events.run_notices = AsyncMock(
        return_value=(MagicMock(id=UUID(int=3)), MagicMock(id=UUID(int=4))),
    )
    outbox = MagicMock()
    outbox.revise = AsyncMock()
    with (
        patch('app.features.runs.services.EventRepository', return_value=events),
        patch('app.features.runs.services.OutboxService', return_value=outbox),
    ):
        await service._queue_controls(session, run)
        await service._close(run, 'succeeded')
    events.run_notices.assert_awaited_once_with(run.id)
    assert outbox.revise.await_count == 2
    for identifier in (UUID(int=3), UUID(int=4)):
        outbox.revise.assert_any_await(
            session,
            identifier,
            options=MessageOptions(),
            actions_only=True,
        )
    service.notifier.set_actions.assert_not_awaited()


@pytest.mark.parametrize('raises', [False, True])
async def test_unsuccessful_wake_posts_raw_notice(raises: bool) -> None:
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
        output='result',
    )
    runner = AsyncMock(spec=ScheduledTurnContract)
    runner.run.return_value = False
    if raises:
        runner.run.side_effect = RuntimeError('failed')
    service = RunService(*(MagicMock() for _ in range(9)))
    notes = AsyncMock(spec=ChannelNotifierContract)
    service.notifier = notes
    await service._wake(runner, run)
    notes.notify.assert_awaited_once_with(
        'telegram',
        '42',
        '[System] Run digest finished:\n\nresult',
        options=MessageOptions(urgency='normal'),
        event_id=None,
    )


@pytest.mark.parametrize('artifact_error', ['listing', 'sending'])
@pytest.mark.parametrize('wake', [False, True])
async def test_artifact_failure_cannot_skip_finish_notice(
    artifact_error: str,
    wake: bool,
) -> None:
    from app.contracts.channels import ReplyArtifact

    origin = (
        RunOrigin(agent='scout', actor='user', channel='telegram', chat='42')
        if wake
        else None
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
        output='result',
    )
    runner = MagicMock(spec=ScheduledTurnContract)
    runner.run = AsyncMock(return_value=True)
    runner.accepts.return_value = True
    service = RunService(*(MagicMock() for _ in range(9)), turns=lambda: runner)
    notes = AsyncMock(spec=ChannelNotifierContract)
    service.notifier = notes
    artifact = ReplyArtifact(
        blob=str(UUID(int=2)),
        kind='document',
        mime='text/plain',
        size=1,
        data=b'x',
    )
    service.artifacts = AsyncMock(return_value=(artifact, artifact))
    service._hand = AsyncMock(side_effect=[RuntimeError('failed'), None])
    if artifact_error == 'listing':
        service.artifacts.side_effect = RuntimeError('failed')
    await service._tell(run)
    if service._tasks:
        await asyncio.gather(*service._tasks)
    if wake:
        runner.run.assert_awaited_once()
    else:
        notes.notify.assert_awaited_once_with(
            'telegram',
            '42',
            '[System] Run digest finished:\n\nresult',
            options=MessageOptions(urgency='normal'),
            event_id=None,
        )
    if artifact_error == 'sending':
        assert service._hand.await_count == 2
