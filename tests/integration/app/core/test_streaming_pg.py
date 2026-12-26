from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.streaming import SIGNALS, schedule_signal
from app.features.identities.sources.sqlalchemy import UserRecord

pytestmark = pytest.mark.integration


def _user(handle: str) -> UserRecord:
    now = datetime.now(UTC)
    return UserRecord(
        id=uuid4(),
        handle=handle,
        display_name='Example',
        created_at=now,
        updated_at=now,
    )


@pytest.mark.usefixtures('_migrated')
async def test_signal_waits_for_visible_commit(database_url: str) -> None:
    engine = create_async_engine(database_url)
    user = _user(uuid4().hex)
    user_id = user.id
    try:
        async with AsyncSession(engine) as writer, AsyncSession(engine) as reader:
            with SIGNALS.subscribe('wake') as wake:
                async with writer.begin():
                    async with writer.begin_nested():
                        writer.add(user)
                        schedule_signal(writer, 'wake')
                    assert await reader.get(UserRecord, user_id) is None
                    assert not wake.is_set()
                assert wake.is_set()
                assert await reader.get(UserRecord, user_id) is not None
    finally:
        await engine.dispose()


async def test_failed_flush_preserves_outer_signal(session: AsyncSession) -> None:
    handle = uuid4().hex
    with SIGNALS.subscribe('outer') as outer, SIGNALS.subscribe('nested') as nested:
        async with session.begin():
            session.add(_user(handle))
            schedule_signal(session, 'outer')
            savepoint = await session.begin_nested()
            session.add(_user(handle))
            schedule_signal(session, 'nested')
            with pytest.raises(IntegrityError):
                await session.flush()
            await savepoint.rollback()
            assert not outer.is_set()
        assert outer.is_set()
        assert not nested.is_set()
