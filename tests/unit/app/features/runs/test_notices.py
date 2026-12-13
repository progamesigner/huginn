from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from app.contracts.channels import ChannelNotifierContract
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
    service.notifier.notify = AsyncMock()
    service.artifacts = AsyncMock(return_value=())
    service.logger = MagicMock()

    await service._tell(run)

    ending = 'finished' if status == 'succeeded' else 'failed'
    service.notifier.notify.assert_awaited_once_with(
        'telegram',
        '42',
        f'Run digest {ending}:\n\n{output}',
    )


def test_summary_does_not_truncate_output() -> None:
    output = 'a' * 4000
    assert _summary({'summary': output}) == output
