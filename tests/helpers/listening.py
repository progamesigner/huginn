import asyncio

from sqlalchemy import text

from lib.database import DatabaseManager

_LISTENERS = text(
    'SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() '
    "AND query ILIKE 'LISTEN %' AND query ILIKE :channel",
)


async def listeners(database: DatabaseManager, channel: str) -> int:
    """How many sessions LISTEN on `channel` now."""
    async with database.session() as session:
        seen = await session.scalar(_LISTENERS, {'channel': f'%{channel}%'})
    return seen if isinstance(seen, int) else 0


async def listening(database: DatabaseManager, channel: str, count: int = 1) -> None:
    """Return once `count` sessions LISTEN on `channel`, so a NOTIFY reaches them."""
    for _ in range(200):
        if await listeners(database, channel) >= count:
            return
        await asyncio.sleep(0.05)
    raise TimeoutError(f'fewer than {count} sessions LISTEN on {channel}')
