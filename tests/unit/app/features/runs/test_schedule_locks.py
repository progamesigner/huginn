from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.features.runs.entities import RunScope
from app.features.runs.repositories.schedules import ScheduleRepository
from app.features.runs.sources.sqlalchemy import TriggerScheduleRecord
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock


async def test_due_locks_chat_before_schedule_and_rechecks_eligibility() -> None:
    session = MagicMock(spec=AsyncSession)
    record = MagicMock(spec=TriggerScheduleRecord)
    record.id, record.chat_id = UUID(int=1), UUID(int=2)
    preview, locked = MagicMock(), MagicMock()
    preview.all.return_value = [(record, 'tg', '42')]
    locked.one_or_none.return_value = (record, 'tg', '42')
    trace = []
    results = iter((preview, locked))

    async def execute(statement: object) -> object:
        trace.append(
            'schedule'
            if getattr(statement, '_for_update_arg', None) is not None
            else 'candidate',
        )
        return next(results)

    async def parent(statement: object) -> UUID:
        trace.append('chat')
        return UUID(int=2)

    session.execute, session.scalar = (
        AsyncMock(side_effect=execute),
        AsyncMock(side_effect=parent),
    )
    due = await ScheduleRepository(session, GUIDManager()).due(FakeClock().now(), ())
    assert due == [(record, 'tg', '42')]
    assert trace == ['candidate', 'chat', 'schedule']


async def test_due_rolls_back_busy_parent_without_locking_schedule() -> None:
    session = MagicMock(spec=AsyncSession)
    record = MagicMock(spec=TriggerScheduleRecord)
    preview = MagicMock()
    preview.all.return_value = [(record, 'tg', '42')]
    session.execute = AsyncMock(return_value=preview)
    session.scalar = AsyncMock(return_value=None)
    assert (
        await ScheduleRepository(session, GUIDManager()).due(FakeClock().now(), ())
        == []
    )
    assert session.execute.await_count == 1
    assert session.execute.call_args.args[0]._for_update_arg is None
    session.begin_nested.return_value.__aenter__.return_value.rollback.assert_awaited_once()


async def test_delete_locks_parent_before_schedule_and_its_cascades() -> None:
    session = MagicMock(spec=AsyncSession)
    trace = []
    results = iter((UUID(int=2), UUID(int=1)))

    async def scalar(statement: object) -> UUID:
        trace.append('delete' if getattr(statement, 'is_delete', False) else 'lookup')
        return next(results)

    async def parent(*args: object) -> None:
        trace.append('chat')

    session.scalar = AsyncMock(side_effect=scalar)
    with patch(
        'app.features.runs.repositories.schedules.lock_chats',
        AsyncMock(side_effect=parent),
    ):
        await ScheduleRepository(session, GUIDManager()).delete(
            RunScope(creator='test', executors=None, channel='tg', chat='42'),
            UUID(int=1),
        )
    assert trace == ['lookup', 'chat', 'delete']
