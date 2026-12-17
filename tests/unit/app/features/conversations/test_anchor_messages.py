from unittest.mock import AsyncMock

from sqlalchemy.dialects import postgresql

from app.features.conversations.repositories.anchors import AnchorRepository
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock


async def test_control_lookup_filters_in_sql_and_uses_injected_clock() -> None:
    session = AsyncMock()
    session.scalars.return_value = ['one', 'two']
    clock = FakeClock()
    repository = AnchorRepository(session, GUIDManager(), clock)
    repository.lookup = AsyncMock(side_effect=AssertionError('no per-row lookup'))
    assert await repository.messages('tg', '42', 'run_progress', {'run': 'id'}) == (
        'one',
        'two',
    )
    statement = session.scalars.call_args.args[0].compile(dialect=postgresql.dialect())
    assert 'WITH RECURSIVE' in str(statement)
    assert clock.now() in statement.params.values()
    assert {'run': 'id'} in statement.params.values()
    assert session.scalars.await_count == 1
