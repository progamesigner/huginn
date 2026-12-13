import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from app.features.messages.exceptions import (
    IdempotencyInProgressError,
    IdempotencyMismatchError,
)
from app.features.messages.push_store import PushStore
from app.features.messages.schemas import PushedMessage
from lib.database import DatabaseManager
from lib.guid import GUIDManager
from tests.helpers.clock import FakeClock

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures('_migrated')]


async def test_reservation_is_durable_and_scoped(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    clock = FakeClock()
    store = PushStore(lambda: database, GUIDManager(), clock)
    key = str(uuid4())
    receipt = PushedMessage(
        anchor_id=uuid4(),
        channel='assistant',
        chat='123',
        external_message_id='42',
    )
    try:
        assert await store.reserve(key, 'job', 'a' * 64) is None
        with pytest.raises(IdempotencyInProgressError):
            await store.reserve(key, 'job', 'a' * 64)
        with pytest.raises(IdempotencyMismatchError):
            await store.reserve(key, 'job', 'b' * 64)
        assert await store.reserve(key + '-other', 'job', 'b' * 64) is None
        await store.finish(key, 'job', receipt)
        replica = PushStore(lambda: database, GUIDManager(), clock)
        assert await replica.reserve(key, 'job', 'a' * 64) == receipt
        with pytest.raises(IdempotencyMismatchError):
            await replica.reserve(key, 'job', 'b' * 64)
        clock.advance(timedelta(hours=23, minutes=59))
        await store.sweep()
        assert await store.reserve(key, 'job', 'a' * 64) == receipt
        clock.advance(timedelta(minutes=2))
        await store.sweep()
        assert await store.reserve(key, 'job', 'b' * 64) is None
        assert await store.reserve(key + '-other', 'job', 'a' * 64) is None
        await store.forget(key, 'job')
        assert await store.reserve(key, 'job', 'a' * 64) is None
    finally:
        await store.forget(key, 'job')
        await store.forget(key + '-other', 'job')
        await database.dispose()


async def test_unique_index_allows_only_one_sender(
    database_url: str,
) -> None:
    database = DatabaseManager({None: database_url})
    store = PushStore(lambda: database, GUIDManager(), FakeClock())
    key = str(uuid4())
    try:
        results = await asyncio.gather(
            *(store.reserve(key, 'job', 'a' * 64) for _ in range(8)),
            return_exceptions=True,
        )
        assert results.count(None) == 1
        assert (
            sum(isinstance(result, IdempotencyInProgressError) for result in results)
            == 7
        )
    finally:
        await store.forget(key, 'job')
        await database.dispose()
