import secrets

import pytest
from sqlalchemy import text

from lib.database import DatabaseManager, manager

pytestmark = pytest.mark.integration


async def test_a_query_without_an_answer_fails(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
) -> None:
    monkeypatch.setattr(manager, '_COMMAND_TIMEOUT', 0.2)
    database = DatabaseManager({None: database_url})

    try:
        async with database.session() as session:
            with pytest.raises(TimeoutError):
                await session.execute(text('SELECT pg_sleep(5)'))
    finally:
        await database.dispose()


@pytest.mark.parametrize('preparing', [False, True])
async def test_a_client_that_stops_inside_a_transaction_loses_its_lock(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
    preparing: bool,
) -> None:
    stopped = DatabaseManager({None: database_url})
    waiting = DatabaseManager({None: database_url})
    lock = f'SELECT pg_advisory_xact_lock({secrets.randbits(32)})'
    with monkeypatch.context() as patch:
        patch.setattr(manager, '_IDLE_IN_TRANSACTION_TIMEOUT', '200ms')
        patch.setattr(manager, '_TRANSACTION_TIMEOUT', '1s')
        await stopped.ping()

    try:
        async with stopped.listen('unused') as listener, waiting.transaction() as other:
            await listener.connection.execute(f'BEGIN; {lock}')
            if preparing:
                # NOTE: PostgreSQL counts a session as active until the statement runs
                await listener.connection.prepare('SELECT 1')
            await other.execute(text("SET LOCAL lock_timeout = '5s'"))
            await other.execute(text(lock))
            listener.connection.terminate()
    finally:
        await stopped.dispose()
        await waiting.dispose()


async def test_a_dead_listener_connection_leaves_the_pool(database_url: str) -> None:
    database = DatabaseManager({None: database_url})

    try:
        async with database.listen('unused') as listener:
            listener.connection.terminate()
        await database.ping()
    finally:
        await database.dispose()
