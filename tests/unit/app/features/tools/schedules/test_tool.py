from unittest.mock import AsyncMock, MagicMock

from app.features.agents.entities import TurnScope
from app.features.runs.contracts import ScheduleServiceContract
from app.features.tools.schedules.tool import (
    ScheduleParams,
    SchedulesTool,
    SchedulesToolConfig,
)


async def test_at_is_exclusive_with_rrule() -> None:
    service = MagicMock(spec=ScheduleServiceContract)
    service.save = AsyncMock()
    tool = SchedulesTool(
        service,
        SchedulesToolConfig(kind='schedules'),
        TurnScope(actor='u', agent='scout', channel='tg', chat='42'),
    )
    answer = await tool.run(
        ScheduleParams.model_validate(
            {
                'action': 'create',
                'at': '2026-12-14T09:00:00',
                'rrule': 'FREQ=DAILY',
                'timezone': 'Asia/Taipei',
                'prompt': 'go',
            },
        ),
    )
    assert 'exactly one' in answer
    service.save.assert_not_awaited()


async def test_at_can_create_and_update_a_one_time_schedule() -> None:
    from datetime import datetime
    from uuid import UUID

    service = MagicMock(spec=ScheduleServiceContract)
    saved = MagicMock()
    saved.model_dump_json.return_value = 'saved'
    service.save = AsyncMock(return_value=saved)
    tool = SchedulesTool(
        service,
        SchedulesToolConfig(kind='schedules'),
        TurnScope(actor='u', agent='scout', channel='tg', chat='42'),
    )
    for action, id in (('create', None), ('update', UUID(int=1))):
        params = ScheduleParams.model_validate(
            {
                'action': action,
                'id': id,
                'at': '2026-12-14T09:00:00',
                'timezone': 'Asia/Taipei',
                'prompt': 'go',
            },
        )
        assert await tool.run(params) == 'saved'
        spec = service.save.call_args.args[1]
        assert spec.start == datetime.fromisoformat('2026-12-14T09:00:00')
        assert spec.rrule == 'FREQ=DAILY;COUNT=1'
        assert service.save.call_args.kwargs['id'] == id
