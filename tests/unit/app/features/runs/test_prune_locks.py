from unittest.mock import AsyncMock

from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.runs.repositories.repository import RunRepository
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock


async def test_prune_reserves_delete_candidates_before_attempting_delete() -> None:
    session = AsyncMock(spec=AsyncSession)
    await RunRepository(session, GUIDManager())._prune(FakeClock().now())
    sql = str(session.execute.call_args.args[0].compile(dialect=dialect()))
    assert 'FOR UPDATE SKIP LOCKED' in sql
