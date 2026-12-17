from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.blobs.contracts import BlobReferenceSource
from app.features.blobs.repositories import BlobRepository
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock


@pytest.mark.parametrize('dry_run', [False, True])
async def test_blob_prune_locks_only_live_delete_candidates(dry_run: bool) -> None:
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = []
    reference = AsyncMock(spec=BlobReferenceSource)
    reference.referenced.return_value = frozenset()
    clock = FakeClock()
    assert (
        await BlobRepository(session, GUIDManager(), clock).prune(
            clock.now(),
            [reference],
            dry_run=dry_run,
        )
        == 0
    )
    sql = str(session.scalars.call_args.args[0].compile(dialect=dialect()))
    assert ('FOR UPDATE SKIP LOCKED' in sql) is not dry_run
    session.execute.assert_not_awaited()
